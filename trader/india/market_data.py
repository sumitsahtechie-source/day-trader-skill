"""India NSE market data provider interface and adapters (Yahoo Finance & Offline).

This module never fabricates prices or candles. Missing data, network outages,
corrupt payloads, and uncompleted candles are explicitly flagged or excluded.
"""

import datetime
import gzip
import json
import math
import os
import time
import urllib.error
import urllib.request

from trader.india.calendar_nse import (
    UTC,
    ensure_utc,
    is_candle_completed,
    is_valid_1h_candle_start,
    ist_iso,
    utc_now,
)

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
NSE_YAHOO_EXCHANGES = ("NSI", "NSE")
INTERVAL_SECONDS = 3600


class MarketDataError(Exception):
    """Raised when market data cannot be retrieved or validated."""


def _finite_pos(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def _finite_nonneg(val):
    if isinstance(val, bool) or val is None:
        return 0.0
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(num) or num < 0:
        return 0.0
    return num


def make_candle(start_utc, open_p, high_p, low_p, close_p, volume=0.0):
    """Build a normalized completed 1-hour candle dict."""
    start = ensure_utc(start_utc)
    close_dt = start + datetime.timedelta(seconds=INTERVAL_SECONDS)
    return {
        "start_utc": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "close_utc": close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "start_ist": ist_iso(start),
        "close_ist": ist_iso(close_dt),
        "open": round(float(open_p), 4),
        "high": round(float(high_p), 4),
        "low": round(float(low_p), 4),
        "close": round(float(close_p), 4),
        "volume": float(volume),
    }


def make_candle_series(
    symbol,
    *,
    ok,
    provider,
    fetched_utc,
    candles=None,
    market_price=None,
    market_time_utc=None,
    filtered_incomplete=0,
    filtered_invalid=0,
    error=None,
    exchange="NSE",
    currency="INR",
    yahoo_symbol=None
):
    """Standardized return payload from any MarketDataProvider."""
    return {
        "symbol": str(symbol).upper(),
        "exchange": exchange,
        "currency": currency,
        "timeframe": "1h",
        "yahoo_symbol": yahoo_symbol or (str(symbol).upper() + ".NS"),
        "provider": provider,
        "ok": bool(ok),
        "error": error,
        "fetched_utc": ensure_utc(fetched_utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fetched_ist": ist_iso(ensure_utc(fetched_utc)),
        "market_price": market_price,
        "market_time_utc": (
            ensure_utc(market_time_utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if market_time_utc is not None
            else None
        ),
        "candles": list(candles or []),
        "filtered_incomplete_count": int(filtered_incomplete),
        "filtered_invalid_count": int(filtered_invalid),
    }


class MarketDataProvider(object):
    """Abstract provider interface for NSE 1-hour candle data."""

    name = "abstract"

    def fetch_hourly_candles(self, symbol, lookback_days=30, now_utc=None, extra_holidays=None):
        """Fetch completed 1-hour NSE candles for `symbol` up to `now_utc`.

        Implementations must:
        - Return a dict via `make_candle_series`.
        - Never fabricate missing or future candles.
        - Exclude any candle whose 60-minute period has not completed by `now_utc`.
        """
        raise NotImplementedError


def parse_yahoo_v8_hourly(payload, symbol, now_utc, provider_name="yahoo_nse", extra_holidays=None):
    """Parse Yahoo Finance v8 chart JSON into completed 1-hour NSE candles."""
    now = ensure_utc(now_utc)
    sym = str(symbol).strip().upper()
    try:
        doc = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError) as exc:
        return make_candle_series(
            sym, ok=False, provider=provider_name, fetched_utc=now,
            error="Invalid JSON payload from provider: %s" % exc
        )

    if not isinstance(doc, dict) or not isinstance(doc.get("chart"), dict):
        return make_candle_series(
            sym, ok=False, provider=provider_name, fetched_utc=now,
            error="Unexpected Yahoo chart response shape"
        )

    chart = doc["chart"]
    err = chart.get("error")
    results = chart.get("result") or []
    if not results:
        desc = (err or {}).get("description") or (err or {}).get("code") or "No chart result"
        return make_candle_series(
            sym, ok=False, provider=provider_name, fetched_utc=now,
            error="Provider returned no data for %s: %s" % (sym, desc)
        )

    res = results[0]
    meta = res.get("meta") or {}
    exch = str(meta.get("exchangeName") or "").upper()
    if exch not in NSE_YAHOO_EXCHANGES:
        return make_candle_series(
            sym, ok=False, provider=provider_name, fetched_utc=now,
            error="Exchange mismatch for %s: expected NSE (NSI), got %r" % (sym, exch or None)
        )
    ccy = str(meta.get("currency") or "").upper()
    if ccy != "INR":
        return make_candle_series(
            sym, ok=False, provider=provider_name, fetched_utc=now,
            error="Currency mismatch for %s: expected INR, got %r" % (sym, ccy or None)
        )

    timestamps = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []

    candles = []
    filtered_incomplete = 0
    filtered_invalid = 0
    seen_starts = set()

    for idx, ts in enumerate(timestamps):
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            filtered_invalid += 1
            continue
        start_utc = datetime.datetime.fromtimestamp(int(ts), tz=UTC)

        # Must lie on NSE 1-hour grid (09:15..14:15 IST); skips 15:15 15m bar and 15:30 close tick
        if not is_valid_1h_candle_start(start_utc, extra_holidays=extra_holidays):
            filtered_incomplete += 1
            continue

        # Must be a COMPLETED 1-hour candle (start + 3600s <= now_utc)
        if not is_candle_completed(start_utc, now, interval_seconds=INTERVAL_SECONDS):
            filtered_incomplete += 1
            continue

        o = _finite_pos(opens[idx] if idx < len(opens) else None)
        h = _finite_pos(highs[idx] if idx < len(highs) else None)
        l = _finite_pos(lows[idx] if idx < len(lows) else None)
        c = _finite_pos(closes[idx] if idx < len(closes) else None)
        v = _finite_nonneg(volumes[idx] if idx < len(volumes) else 0)

        if None in (o, h, l, c) or h < l or h < max(o, c) or l > min(o, c):
            filtered_invalid += 1
            continue

        key = int(start_utc.timestamp())
        if key in seen_starts:
            continue
        seen_starts.add(key)
        candles.append(make_candle(start_utc, o, h, l, c, v))

    candles.sort(key=lambda bar: bar["start_utc"])

    market_price = _finite_pos(meta.get("regularMarketPrice"))
    mkt_ts = meta.get("regularMarketTime")
    market_time_utc = (
        datetime.datetime.fromtimestamp(int(mkt_ts), tz=UTC)
        if isinstance(mkt_ts, (int, float)) and not isinstance(mkt_ts, bool) and mkt_ts > 0
        else None
    )

    if not candles:
        return make_candle_series(
            sym, ok=False, provider=provider_name, fetched_utc=now,
            market_price=market_price, market_time_utc=market_time_utc,
            filtered_incomplete=filtered_incomplete, filtered_invalid=filtered_invalid,
            error="No completed valid 1-hour NSE candles returned for %s" % sym,
            yahoo_symbol=meta.get("symbol") or (sym + ".NS"),
        )

    return make_candle_series(
        sym, ok=True, provider=provider_name, fetched_utc=now,
        candles=candles, market_price=market_price, market_time_utc=market_time_utc,
        filtered_incomplete=filtered_incomplete, filtered_invalid=filtered_invalid,
        yahoo_symbol=meta.get("symbol") or (sym + ".NS"),
    )


class YahooIndiaProvider(MarketDataProvider):
    """Unofficial Yahoo Finance v8 adapter for NSE cash equities (<SYMBOL>.NS)."""

    name = "yahoo_nse"

    def __init__(self, timeout=15, pause=0.3, backoff=3.0, max_retries=2, sleep_fn=None, urlopen_fn=None):
        self.timeout = timeout
        self.pause = pause
        self.backoff = backoff
        self.max_retries = max(0, int(max_retries))
        self.sleep_fn = sleep_fn or time.sleep
        self.urlopen_fn = urlopen_fn or urllib.request.urlopen

    def _http_get(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
        with self.urlopen_fn(req, timeout=self.timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    def _yahoo_get(self, path):
        last_err = "no response"
        for attempt in range(self.max_retries + 1):
            saw_transient = False
            for host in YAHOO_HOSTS:
                try:
                    return self._http_get(host + path)
                except urllib.error.HTTPError as exc:
                    last_err = "HTTP %d" % exc.code
                    try:
                        body = exc.read().decode("utf-8", "replace") if 400 <= exc.code < 500 and exc.code != 429 else ""
                    except Exception:
                        body = ""
                    finally:
                        try:
                            exc.close()
                        except Exception:
                            pass
                    if exc.code == 429 or exc.code >= 500:
                        saw_transient = True
                        continue
                    if exc.code == 403:
                        continue
                    if body.strip().startswith("{"):
                        return body
                    raise MarketDataError("Yahoo Finance returned %s for %s" % (last_err, path.split("?")[0]))
                except (urllib.error.URLError, OSError) as exc:
                    last_err = str(getattr(exc, "reason", exc))
                    saw_transient = True
                    continue
            if attempt < self.max_retries and saw_transient:
                delay = min(float(self.backoff) * (2 ** attempt), 30.0)
                if delay > 0:
                    self.sleep_fn(delay)
                continue
            break
        raise MarketDataError("Yahoo Finance unavailable (%s) for %s" % (last_err, path.split("?")[0]))

    def fetch_hourly_candles(self, symbol, lookback_days=30, now_utc=None, extra_holidays=None):
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        sym = str(symbol).strip().upper()
        rng = "1mo" if lookback_days >= 15 else ("5d" if lookback_days >= 3 else "2d")
        yahoo_sym = "%s.NS" % sym
        path = "/v8/finance/chart/%s?range=%s&interval=1h" % (yahoo_sym, rng)
        try:
            payload = self._yahoo_get(path)
        except MarketDataError as exc:
            return make_candle_series(
                sym, ok=False, provider=self.name, fetched_utc=now,
                yahoo_symbol=yahoo_sym, error=str(exc)
            )
        return parse_yahoo_v8_hourly(
            payload, sym, now_utc=now, provider_name=self.name, extra_holidays=extra_holidays
        )


class OfflineIndiaProvider(MarketDataProvider):
    """Deterministic offline provider reading saved Yahoo v8 or candle JSON files."""

    name = "offline_nse"

    def __init__(self, source_path):
        self.source_path = str(source_path)

    def _read_symbol_payload(self, sym):
        p = self.source_path
        if os.path.isdir(p):
            candidates = [
                os.path.join(p, "%s.NS.json" % sym),
                os.path.join(p, "%s.NS.json.gz" % sym),
                os.path.join(p, "%s.json" % sym),
                os.path.join(p, "%s.json.gz" % sym),
                os.path.join(p, "yahoo-%s.json" % sym),
            ]
            for cand in candidates:
                if os.path.exists(cand):
                    return self._load_file(cand)
            raise MarketDataError("No offline data file found for %s in %s" % (sym, p))
        if os.path.isfile(p):
            data = self._load_file(p)
            if isinstance(data, dict) and "chart" in data:
                return data
            if isinstance(data, dict) and sym in data:
                return data[sym]
            if isinstance(data, dict) and (sym + ".NS") in data:
                return data[sym + ".NS"]
            raise MarketDataError("Symbol %s not found in offline bundle %s" % (sym, p))
        raise MarketDataError("Offline data path does not exist: %s" % p)

    def _load_file(self, filepath):
        if filepath.endswith(".gz"):
            with gzip.open(filepath, "rt", encoding="utf-8") as fh:
                return json.load(fh)
        with open(filepath, encoding="utf-8") as fh:
            return json.load(fh)

    def fetch_hourly_candles(self, symbol, lookback_days=30, now_utc=None, extra_holidays=None):
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        sym = str(symbol).strip().upper()
        try:
            payload = self._read_symbol_payload(sym)
        except (MarketDataError, OSError, ValueError) as exc:
            return make_candle_series(
                sym, ok=False, provider=self.name, fetched_utc=now, error=str(exc)
            )
        return parse_yahoo_v8_hourly(
            payload, sym, now_utc=now, provider_name=self.name, extra_holidays=extra_holidays
        )
