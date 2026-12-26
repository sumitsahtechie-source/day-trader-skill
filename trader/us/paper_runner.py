"""Unified US equities (NYSE/NASDAQ) 1-hour paper-trading runner (USD, simulated only).

Safety guarantees:
- Permanently enforces paper=True, live_enabled=False, allow_options=False,
  allow_margin=False, allow_short=False, manual_approval_required=True.
- Never places real broker orders; executes exclusively via trader.common.paper_engine.execute.
- Completely separated from India NSE (INR) cash, risk caps, calendar, and ledgers.
"""

import copy
import datetime
import gzip
import hashlib
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from trader.common.paper_engine import PaperExecutionError, execute as paper_execute
from trader.india.analyst import compute_atr_wilder, compute_ema, compute_rsi_wilder
from trader.india.calendar_nse import UTC, ensure_utc, utc_now
from trader.india.notifier import (
    NotificationError,
    broadcast_notice,
    email_settings,
    send_email_message,
    send_telegram_message,
    telegram_settings,
)
from trader.india.portfolio import (
    PortfolioError,
    atomic_write_json,
    read_json_safe,
    with_file_lock,
)

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
US_YAHOO_EXCHANGES = {"NYQ", "NMS", "NGM", "NCM", "ASE", "PCX", "BTS", "PNK", "ARCA", "NASDAQ", "NYSE", "AMEX"}
DEFAULT_US_WATCHLIST = ("AAPL", "MSFT", "NVDA", "SPY")

US_OPEN = datetime.time(9, 30)
US_CLOSE = datetime.time(16, 0)
US_EARLY_CLOSE = datetime.time(13, 0)

# Completed 1h US candle starts (09:30..14:30 -> close 10:30..15:30 ET; 15:30-16:00 is 30m).
US_CANDLE_STARTS = (
    datetime.time(9, 30),
    datetime.time(10, 30),
    datetime.time(11, 30),
    datetime.time(12, 30),
    datetime.time(13, 30),
    datetime.time(14, 30),
)
US_SCAN_TIMES = (
    datetime.time(10, 30),
    datetime.time(11, 30),
    datetime.time(12, 30),
    datetime.time(13, 30),
    datetime.time(14, 30),
    datetime.time(15, 30),
)

NYSE_HOLIDAYS = {
    "2026-01-01": "New Year's Day",
    "2026-01-19": "Martin Luther King, Jr. Day",
    "2026-02-16": "Washington's Birthday",
    "2026-04-03": "Good Friday",
    "2026-05-25": "Memorial Day",
    "2026-06-19": "Juneteenth National Independence Day",
    "2026-07-03": "Independence Day (observed)",
    "2026-09-07": "Labor Day",
    "2026-11-26": "Thanksgiving Day",
    "2026-12-25": "Christmas Day",
    "2027-01-01": "New Year's Day",
    "2027-01-18": "Martin Luther King, Jr. Day",
    "2027-02-15": "Washington's Birthday",
    "2027-03-26": "Good Friday",
    "2027-05-31": "Memorial Day",
    "2027-06-18": "Juneteenth National Independence Day (observed)",
    "2027-07-05": "Independence Day (observed)",
    "2027-09-06": "Labor Day",
    "2027-11-25": "Thanksgiving Day",
    "2027-12-24": "Christmas Day (observed)",
}
NYSE_EARLY_CLOSE = {
    "2026-11-27": "day after Thanksgiving",
    "2026-12-24": "Christmas Eve",
    "2027-11-26": "day after Thanksgiving",
}

DEFAULT_US_CONFIG = {
    "market": "us",
    "exchange": "NYSE/NASDAQ",
    "exchanges": ["NYSE", "NASDAQ"],
    "segment": "US_EQUITY",
    "currency": "USD",
    "broker": "alpaca",
    "mode": "paper",
    "paper": True,
    "live_enabled": False,
    "allow_options": False,
    "allow_margin": False,
    "allow_short": False,
    "manual_approval_required": True,
    "virtual_capital": 53.74,
    "timeframe": "1h",
    "max_loss_per_trade_usd": 0.50,
    "max_daily_loss_usd": 1.07,
    "max_trades_per_day": 2,
    "max_orders_per_day": 4,
    "min_reward_risk": 2.0,
    "cash_buffer_pct": 20.0,
    "max_position_pct": 50.0,
    "max_order_usd": 25.0,
    "min_order_usd": 5.0,
    "fractional": False,
    "no_entries_before": "09:45",
    "no_entries_after": "15:30",
    "flat_by": "15:55",
    "max_candle_age_minutes": 90,
    "min_candles": 20,
    "scan_grace_seconds": 20,
    "watchlist": list(DEFAULT_US_WATCHLIST),
    "extra_holidays": {},
    "notifications": {
        "telegram_enabled": True,
        "email_enabled": True,
    },
}


class USConfigError(Exception):
    pass


class USApprovalError(Exception):
    pass


class USPaths(object):
    """Filesystem paths for isolated US paper-trading runtime state."""

    def __init__(self, base_dir=None):
        env_dir = os.environ.get("US_DATA_DIR", "").strip()
        if base_dir is not None:
            root = Path(base_dir)
        elif env_dir:
            root = Path(env_dir)
        else:
            root = Path(__file__).resolve().parent
        self.base_dir = root
        self.state_dir = root / "state"
        self.config_path = root / "config.json"
        self.portfolio_path = root / "portfolio.json"
        self.ledger_path = root / "simulated_orders.json"
        self.scans_path = self.state_dir / "scans.json"
        self.signals_path = self.state_dir / "signals.json"
        self.decisions_path = self.state_dir / "decisions.json"
        self.risk_path = self.state_dir / "risk.json"
        self.log_path = self.state_dir / "us.log"

    def ensure_state_dir(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)


# --- US Eastern time helpers (no zoneinfo required) ---

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset_hours(utc_dt):
    u = ensure_utc(utc_dt).replace(tzinfo=None)
    y = u.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))
    return -4 if start <= u < end else -5


def eastern_tz(utc_dt):
    return datetime.timezone(datetime.timedelta(hours=eastern_offset_hours(utc_dt)), name="ET")


def to_eastern(utc_dt):
    u = ensure_utc(utc_dt)
    off = eastern_offset_hours(u)
    tz = datetime.timezone(datetime.timedelta(hours=off), name="EDT" if off == -4 else "EST")
    return u.astimezone(tz)


def et_iso(utc_dt):
    return to_eastern(utc_dt).replace(microsecond=0).isoformat()


def et_date_str(utc_dt):
    return to_eastern(utc_dt).date().isoformat()


def parse_us_now(text=None):
    """Parse ISO string to UTC; naive strings are treated as US Eastern (New York)."""
    if not text:
        return utc_now()
    cleaned = str(text).strip().replace("Z", "+00:00")
    dt = datetime.datetime.fromisoformat(cleaned)
    if dt.tzinfo is not None:
        return dt.astimezone(UTC)
    for off in (-4, -5):
        tz = datetime.timezone(datetime.timedelta(hours=off))
        cand_utc = dt.replace(tzinfo=tz).astimezone(UTC)
        if eastern_offset_hours(cand_utc) == off:
            return cand_utc
    return (dt + datetime.timedelta(hours=5)).replace(tzinfo=UTC)


def is_us_trading_day(d, extra_holidays=None):
    if isinstance(d, datetime.datetime):
        d = to_eastern(d).date()
    if d.weekday() >= 5:
        return False, "weekend (%s)" % d.strftime("%A")
    key = d.isoformat()
    holidays = dict(NYSE_HOLIDAYS)
    if extra_holidays:
        for k, v in extra_holidays.items():
            holidays[str(k)] = str(v)
    if key in holidays:
        return False, "NYSE holiday: %s" % holidays[key]
    return True, "NYSE trading day"


def us_close_time_for_date(d):
    return US_EARLY_CLOSE if d.isoformat() in NYSE_EARLY_CLOSE else US_CLOSE


def is_us_market_open(now_utc=None, extra_holidays=None):
    et_dt = to_eastern(ensure_utc(now_utc))
    ok, why = is_us_trading_day(et_dt.date(), extra_holidays=extra_holidays)
    if not ok:
        return False, "NYSE closed (%s)" % why
    t = et_dt.time().replace(second=0, microsecond=0)
    close_t = us_close_time_for_date(et_dt.date())
    if t < US_OPEN:
        return False, "NYSE pre-open (%s ET; opens 09:30 ET)" % et_dt.strftime("%H:%M")
    if et_dt.time() >= close_t:
        return False, "NYSE post-close (%s ET; closed %s ET)" % (et_dt.strftime("%H:%M"), close_t.strftime("%H:%M"))
    return True, "NYSE open (%s ET)" % et_dt.strftime("%H:%M")


def is_valid_us_1h_start(candle_start_utc, extra_holidays=None):
    et_dt = to_eastern(ensure_utc(candle_start_utc))
    ok, _ = is_us_trading_day(et_dt.date(), extra_holidays=extra_holidays)
    if not ok:
        return False
    close_t = us_close_time_for_date(et_dt.date())
    # Must start on US_CANDLE_STARTS and finish a full 60m before close
    end_dt = et_dt + datetime.timedelta(seconds=3600)
    return (
        et_dt.time().replace(microsecond=0) in US_CANDLE_STARTS
        and end_dt.date() == et_dt.date()
        and end_dt.time() <= close_t
    )


def current_due_us_scan_slot(now_utc=None, extra_holidays=None, grace_seconds=0):
    et_dt = to_eastern(ensure_utc(now_utc))
    open_now, _ = is_us_market_open(ensure_utc(now_utc), extra_holidays=extra_holidays)
    if not open_now:
        return None
    close_t = us_close_time_for_date(et_dt.date())
    due = None
    for t in US_SCAN_TIMES:
        if t > close_t:
            continue
        base = datetime.datetime.combine(et_dt.date(), t).replace(tzinfo=et_dt.tzinfo)
        trigger = base + datetime.timedelta(seconds=float(grace_seconds or 0))
        if trigger <= et_dt:
            due = base
    return due


def assert_us_paper_only(cfg):
    if not isinstance(cfg, dict):
        raise USConfigError("US configuration must be a JSON object")
    if str(cfg.get("market", "")).strip().lower() != "us":
        raise USConfigError("US engine requires market='us'")
    if str(cfg.get("currency", "")).strip().upper() != "USD":
        raise USConfigError("US engine requires currency='USD'")
    if cfg.get("paper") is not True:
        raise USConfigError("LIVE TRADING DISABLED: config 'paper' must be true")
    if cfg.get("live_enabled") is not False:
        raise USConfigError("LIVE TRADING DISABLED: config 'live_enabled' must be false")
    if cfg.get("allow_margin") is not False:
        raise USConfigError("Margin permanently disabled (allow_margin must be false)")
    if cfg.get("allow_options") is not False:
        raise USConfigError("Options permanently disabled (allow_options must be false)")
    if cfg.get("allow_short") is not False:
        raise USConfigError("Short selling permanently disabled (allow_short must be false)")
    if cfg.get("manual_approval_required") is not True:
        raise USConfigError("Manual approval is mandatory (manual_approval_required must be true)")


def load_us_config(path=None, overrides=None):
    cfg = copy.deepcopy(DEFAULT_US_CONFIG)
    if path is not None and Path(path).exists():
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            cfg.update(raw)
    if overrides:
        cfg.update(overrides)
    cfg["watchlist"] = [str(s).strip().upper() for s in (cfg.get("watchlist") or DEFAULT_US_WATCHLIST) if str(s).strip()]
    assert_us_paper_only(cfg)
    return cfg


def default_us_portfolio(initial_capital=53.74):
    cap = round(float(initial_capital), 2)
    return {
        "currency": "USD",
        "exchange": "NYSE/NASDAQ",
        "paper": True,
        "live_enabled": False,
        "initial_capital": cap,
        "cash": cap,
        "realized_pnl": 0.0,
        "positions": [],
        "daily_risk": {},
        "trade_history": [],
    }


def normalize_us_portfolio(doc, initial_capital=53.74):
    if doc is None:
        return default_us_portfolio(initial_capital)
    pf = copy.deepcopy(doc)
    cash = float(pf.get("cash", initial_capital))
    pf.setdefault("currency", "USD")
    pf.setdefault("exchange", "NYSE/NASDAQ")
    pf["paper"] = True
    pf["live_enabled"] = False
    pf.setdefault("initial_capital", round(cash, 2))
    pf["cash"] = round(cash, 2)
    pf["realized_pnl"] = round(float(pf.get("realized_pnl", 0.0)), 2)
    pf.setdefault("positions", [])
    pf.setdefault("daily_risk", {})
    pf.setdefault("trade_history", [])
    return pf


def load_us_portfolio(path, *, initial_capital=53.74, store=None):
    if store is not None:
        doc = store.load_portfolio("us")
        return normalize_us_portfolio(doc, initial_capital=initial_capital)
    raw = read_json_safe(path, default=None)
    return normalize_us_portfolio(raw, initial_capital=initial_capital)


def us_portfolio_summary(pf, *, latest_prices=None, today_et=None, max_daily_loss_usd=1.07):
    norm = normalize_us_portfolio(pf)
    prices = {str(k).upper(): float(v) for k, v in (latest_prices or {}).items()}
    day = today_et or et_date_str(utc_now())
    exposure = 0.0
    unrealized = 0.0
    pos_rows = []
    for p in norm.get("positions", []):
        sym = str(p.get("symbol") or p.get("ticker") or "").upper()
        qty = int(round(float(p.get("qty", p.get("shares", 0)))))
        if qty <= 0:
            continue
        avg = float(p.get("avg_entry_price", p.get("avg_price", 0.0)))
        mark = prices.get(sym, avg)
        val = round(mark * qty, 2)
        unrl = round((mark - avg) * qty, 2)
        exposure += val
        unrealized += unrl
        pos_rows.append({
            "symbol": sym,
            "qty": qty,
            "avg_entry_price": avg,
            "mark_price": mark,
            "market_value": val,
            "unrealized_pnl": unrl,
            "stop_loss": p.get("stop_loss"),
            "target": p.get("target"),
        })
    daily_used = float(norm.get("daily_risk", {}).get(day, 0.0))
    return {
        "currency": "USD",
        "exchange": "NYSE/NASDAQ",
        "paper": True,
        "live_enabled": False,
        "date_et": day,
        "initial_capital": norm["initial_capital"],
        "cash": norm["cash"],
        "current_exposure": round(exposure, 2),
        "total_equity": round(norm["cash"] + exposure, 2),
        "realized_pnl": norm["realized_pnl"],
        "unrealized_pnl": round(unrealized, 2),
        "daily_risk_used_usd": round(daily_used, 2),
        "daily_risk_limit_usd": round(float(max_daily_loss_usd), 2),
        "daily_risk_remaining_usd": round(max(float(max_daily_loss_usd) - daily_used, 0.0), 2),
        "open_positions_count": len(pos_rows),
        "trade_count": len(norm.get("trade_history", [])),
        "positions": pos_rows,
    }


def _finite_pos(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) and num > 0 else None


def parse_yahoo_us_hourly(payload, symbol, now_utc, provider_name="yahoo_us", extra_holidays=None):
    now = ensure_utc(now_utc)
    sym = str(symbol).strip().upper()
    try:
        doc = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError) as exc:
        return {"symbol": sym, "ok": False, "provider": provider_name, "error": "Invalid JSON: %s" % exc, "candles": []}

    results = ((doc or {}).get("chart") or {}).get("result") or []
    if not results:
        return {"symbol": sym, "ok": False, "provider": provider_name, "error": "No chart result for %s" % sym, "candles": []}
    res = results[0]
    meta = res.get("meta") or {}
    exch = str(meta.get("exchangeName") or "").upper()
    ccy = str(meta.get("currency") or "").upper()
    if exch and exch not in US_YAHOO_EXCHANGES:
        return {"symbol": sym, "ok": False, "provider": provider_name, "error": "Exchange mismatch: %r" % exch, "candles": []}
    if ccy != "USD":
        return {"symbol": sym, "ok": False, "provider": provider_name, "error": "Currency mismatch: %r" % ccy, "candles": []}

    ts_list = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    opens, highs, lows, closes, vols = (
        quote.get("open") or [],
        quote.get("high") or [],
        quote.get("low") or [],
        quote.get("close") or [],
        quote.get("volume") or [],
    )
    candles = []
    seen = set()
    for idx, ts in enumerate(ts_list):
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        start_utc = datetime.datetime.fromtimestamp(int(ts), tz=UTC)
        if not is_valid_us_1h_start(start_utc, extra_holidays=extra_holidays):
            continue
        close_utc = start_utc + datetime.timedelta(seconds=3600)
        if close_utc > now:
            continue
        o = _finite_pos(opens[idx] if idx < len(opens) else None)
        h = _finite_pos(highs[idx] if idx < len(highs) else None)
        l = _finite_pos(lows[idx] if idx < len(lows) else None)
        c = _finite_pos(closes[idx] if idx < len(closes) else None)
        v = vols[idx] if idx < len(vols) and isinstance(vols[idx], (int, float)) and vols[idx] >= 0 else 0
        if None in (o, h, l, c) or h < l or h < max(o, c) or l > min(o, c):
            continue
        key = int(start_utc.timestamp())
        if key in seen:
            continue
        seen.add(key)
        candles.append({
            "start_utc": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "close_utc": close_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "start_et": et_iso(start_utc),
            "close_et": et_iso(close_utc),
            "open": round(o, 4),
            "high": round(h, 4),
            "low": round(l, 4),
            "close": round(c, 4),
            "volume": int(v),
        })
    candles.sort(key=lambda b: b["start_utc"])
    if not candles:
        return {"symbol": sym, "ok": False, "provider": provider_name, "error": "No completed valid 1h US candles", "candles": []}
    return {
        "symbol": sym,
        "exchange": "NYSE/NASDAQ",
        "currency": "USD",
        "provider": provider_name,
        "ok": True,
        "error": None,
        "fetched_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "market_price": _finite_pos(meta.get("regularMarketPrice")),
        "candles": candles,
    }


class YahooUSProvider(object):
    name = "yahoo_us"

    def __init__(self, timeout=15, pause=0.3, backoff=3.0, max_retries=2, sleep_fn=None, urlopen_fn=None):
        self.timeout = timeout
        self.pause = pause
        self.backoff = backoff
        self.max_retries = max(0, int(max_retries))
        self.sleep_fn = sleep_fn or time.sleep
        self.urlopen_fn = urlopen_fn or urllib.request.urlopen

    def fetch_hourly_candles(self, symbol, lookback_days=30, now_utc=None, extra_holidays=None):
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        sym = str(symbol).strip().upper()
        yahoo_sym = sym.replace(".", "-")
        path = "/v8/finance/chart/%s?range=1mo&interval=1h" % yahoo_sym
        last_err = "no response"
        for attempt in range(self.max_retries + 1):
            saw_transient = False
            for host in YAHOO_HOSTS:
                req = urllib.request.Request(host + path, headers={"User-Agent": UA, "Accept": "*/*"})
                try:
                    with self.urlopen_fn(req, timeout=self.timeout) as resp:
                        body = resp.read().decode("utf-8", "replace")
                    return parse_yahoo_us_hourly(body, sym, now_utc=now, provider_name=self.name, extra_holidays=extra_holidays)
                except urllib.error.HTTPError as exc:
                    last_err = "HTTP %d" % exc.code
                    if exc.code == 429 or exc.code >= 500:
                        saw_transient = True
                    continue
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
        return {"symbol": sym, "ok": False, "provider": self.name, "error": "Yahoo US unavailable (%s)" % last_err, "candles": []}


class OfflineUSProvider(object):
    name = "offline_us"

    def __init__(self, source_dir):
        self.source_dir = str(source_dir)

    def fetch_hourly_candles(self, symbol, lookback_days=30, now_utc=None, extra_holidays=None):
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        sym = str(symbol).strip().upper()
        for name in ("%s.json" % sym, "%s.json.gz" % sym):
            fp = os.path.join(self.source_dir, name)
            if os.path.exists(fp):
                with (gzip.open(fp, "rt", encoding="utf-8") if fp.endswith(".gz") else open(fp, encoding="utf-8")) as fh:
                    return parse_yahoo_us_hourly(json.load(fh), sym, now_utc=now, provider_name=self.name, extra_holidays=extra_holidays)
        return {"symbol": sym, "ok": False, "provider": self.name, "error": "No offline fixture for %s" % sym, "candles": []}


def compute_us_position_size(entry, stop_loss, cash_available, total_equity, cfg):
    e = _finite_pos(entry)
    s = _finite_pos(stop_loss)
    if e is None or s is None or s >= e:
        return {"qty": 0, "risk_per_share": 0.0, "planned_risk_usd": 0.0, "order_value_usd": 0.0}
    rps = round(e - s, 4)
    max_loss = float(cfg.get("max_loss_per_trade_usd", 0.50))
    risk_qty = int(math.floor((max_loss + 1e-9) / rps))
    buf_pct = float(cfg.get("cash_buffer_pct", 20.0))
    usable_cash = max(float(cash_available) - (float(cfg.get("virtual_capital", 53.74)) * buf_pct / 100.0), 0.0)
    cash_qty = int(math.floor((usable_cash + 1e-9) / e))
    pos_cap = max(float(total_equity) * float(cfg.get("max_position_pct", 50.0)) / 100.0, 0.0)
    max_order = float(cfg.get("max_order_usd", 25.0))
    cap_qty = int(math.floor((min(pos_cap, max_order) + 1e-9) / e))
    qty = max(0, min(risk_qty, cash_qty, cap_qty))
    return {
        "qty": qty,
        "risk_per_share": rps,
        "planned_risk_usd": round(qty * rps, 2),
        "order_value_usd": round(qty * e, 2),
    }


def validate_us_trade(proposal, cfg, portfolio, *, decisions_state=None, now_utc=None, candle_count=None):
    merged = dict(DEFAULT_US_CONFIG)
    merged.update(cfg or {})
    assert_us_paper_only(merged)
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    et_dt = to_eastern(now)
    today_et = et_dt.date().isoformat()
    reasons = []

    sym = str(proposal.get("symbol", "")).strip().upper()
    side = str(proposal.get("side") or "").strip().upper()
    if str(proposal.get("currency", "USD")).upper() != "USD":
        reasons.append("currency: must be USD")
    if sym not in {w.upper() for w in merged.get("watchlist", [])}:
        reasons.append("watchlist: %s not allowed" % sym)
    if side not in ("BUY", "SELL"):
        reasons.append("side: must be BUY or SELL")

    trading_ok, day_why = is_us_trading_day(et_dt.date(), extra_holidays=merged.get("extra_holidays"))
    open_ok, open_why = is_us_market_open(now, extra_holidays=merged.get("extra_holidays"))
    if not trading_ok or not open_ok:
        reasons.append("market_hours: %s" % (open_why if trading_ok else day_why))

    freshness = proposal.get("data_freshness") or {}
    max_age = float(merged.get("max_candle_age_minutes", 90))
    if str(freshness.get("status", "")).upper() != "FRESH":
        reasons.append("market_data: %s" % (freshness.get("reason") or "not fresh"))
    candle_ts = proposal.get("candle_timestamp")
    if not candle_ts:
        reasons.append("market_data: missing candle_timestamp")
    else:
        try:
            cdt = ensure_utc(datetime.datetime.fromisoformat(str(candle_ts).replace("Z", "+00:00")))
            age = (now - cdt).total_seconds() / 60.0
            if age < -1.0 or age > max_age:
                reasons.append("market_data: stale candle (%.1f min)" % age)
        except ValueError:
            reasons.append("market_data: invalid candle_timestamp")

    c_cnt = candle_count if candle_count is not None else proposal.get("candle_count", 0)
    if int(c_cnt or 0) < int(merged.get("min_candles", 20)):
        reasons.append("insufficient_data: got %r bars" % c_cnt)

    entry = _finite_pos(proposal.get("entry"))
    stop = _finite_pos(proposal.get("stop_loss"))
    target = _finite_pos(proposal.get("target"))
    qty = int(proposal.get("quantity") or 0)
    if entry is None or qty <= 0:
        reasons.append("order: invalid entry or qty")

    cash = float((portfolio or {}).get("cash", 0.0))
    positions = (portfolio or {}).get("positions") or []
    held = sum(int(p.get("qty", p.get("shares", 0))) for p in positions if str(p.get("symbol", p.get("ticker", ""))).upper() == sym)
    exposure = sum(float(p.get("qty", p.get("shares", 0))) * float(p.get("avg_entry_price", p.get("avg_price", 0.0))) for p in positions)
    total_eq = cash + exposure
    planned_risk = 0.0
    rr = None
    order_val = round(qty * (entry or 0.0), 2)

    if side == "BUY":
        if stop is None or target is None or entry is None or stop >= entry or target <= entry:
            reasons.append("geometry: invalid BUY entry/stop/target")
        else:
            rps = entry - stop
            planned_risk = round(qty * rps, 2)
            rr = round((target - entry) / rps, 2)
            if planned_risk > float(merged["max_loss_per_trade_usd"]) + 0.01:
                reasons.append("max_loss: $%.2f > $%.2f" % (planned_risk, merged["max_loss_per_trade_usd"]))
            if rr < float(merged["min_reward_risk"]) - 1e-9:
                reasons.append("risk_reward: %.2f < %.2f" % (rr, merged["min_reward_risk"]))
        if order_val < float(merged.get("min_order_usd", 5.0)):
            reasons.append("min_order: $%.2f < $%.2f" % (order_val, merged["min_order_usd"]))
        if order_val > float(merged.get("max_order_usd", 25.0)) + 0.01:
            reasons.append("max_order: $%.2f > $%.2f" % (order_val, merged["max_order_usd"]))
        buf = round(float(merged.get("virtual_capital", 53.74)) * float(merged.get("cash_buffer_pct", 20.0)) / 100.0, 2)
        if order_val > cash - buf + 1e-6:
            reasons.append("cash: order $%.2f exceeds usable cash (cash $%.2f, buffer $%.2f)" % (order_val, cash, buf))
        if held > 0:
            reasons.append("existing_position: already hold %d %s" % (held, sym))
        daily_used = float(((portfolio or {}).get("daily_risk") or {}).get(today_et, 0.0))
        if daily_used + planned_risk > float(merged.get("max_daily_loss_usd", 1.07)) + 0.01:
            reasons.append("daily_loss: $%.2f + $%.2f > $%.2f" % (daily_used, planned_risk, merged["max_daily_loss_usd"]))
    else:
        if held <= 0 or qty > held:
            reasons.append("short_selling_disabled: cannot sell %d %s (held %d)" % (qty, sym, held))

    for rec in (portfolio or {}).get("trade_history") or []:
        if rec.get("date_et") == today_et and rec.get("symbol") == sym and rec.get("side") == side:
            reasons.append("duplicate: %s %s already simulated today" % (side, sym))
            break
    if decisions_state:
        for d in decisions_state.get("decisions", []):
            if d.get("status") == "APPROVED_SIMULATED" and d.get("date_et") == today_et and d.get("symbol") == sym and d.get("side") == side:
                reasons.append("duplicate: %s %s already approved today" % (side, sym))
                break

    return {
        "verdict": "BLOCK" if reasons else "PASS",
        "reasons": reasons,
        "symbol": sym,
        "side": side,
        "currency": "USD",
        "quantity": qty,
        "entry": entry,
        "stop_loss": stop,
        "target": target,
        "planned_risk_usd": planned_risk,
        "order_value_usd": order_val,
        "risk_reward_ratio": rr,
        "date_et": today_et,
        "paper": True,
        "live_enabled": False,
    }


def analyze_us_symbol(series, cfg, portfolio, *, decisions_state=None, now_utc=None):
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    today_et = et_date_str(now)
    sym = str(series.get("symbol", "")).upper()
    candles = series.get("candles") or []
    min_candles = int(cfg.get("min_candles", 20))
    max_age = float(cfg.get("max_candle_age_minutes", 90))

    if not series.get("ok") or not candles:
        return {
            "symbol": sym, "market": "us", "currency": "USD", "action": "NO TRADE",
            "entry": None, "stop_loss": None, "target": None, "quantity": 0,
            "planned_risk_usd": 0.0, "risk_reward_ratio": None, "timeframe": "1h",
            "candle_timestamp": None, "candle_count": 0, "reason": series.get("error") or "Missing data",
            "data_freshness": {"status": "MISSING", "age_minutes": None}, "risk_status": "BLOCK", "risk_reasons": ["missing data"],
            "paper": True, "live_enabled": False, "date_et": today_et,
        }

    latest = candles[-1]
    close_utc = datetime.datetime.fromisoformat(latest["close_utc"].replace("Z", "+00:00"))
    age_min = round((now - close_utc).total_seconds() / 60.0, 2)
    cts = latest["close_et"]
    is_fresh = cts[:10] == today_et and -1.0 <= age_min <= max_age
    freshness = {"status": "FRESH" if is_fresh else "STALE", "candle_close_et": cts, "age_minutes": age_min}

    if len(candles) < min_candles or not is_fresh:
        return {
            "symbol": sym, "market": "us", "currency": "USD", "action": "NO TRADE",
            "entry": None, "stop_loss": None, "target": None, "quantity": 0,
            "planned_risk_usd": 0.0, "risk_reward_ratio": None, "timeframe": "1h",
            "candle_timestamp": cts, "candle_count": len(candles),
            "reason": "Insufficient or stale US 1h bars", "data_freshness": freshness,
            "risk_status": "BLOCK", "risk_reasons": ["stale or insufficient bars"],
            "paper": True, "live_enabled": False, "date_et": today_et,
        }

    closes = [float(c["close"]) for c in candles]
    ema9 = round(compute_ema(closes, 9)[-1], 2)
    ema21 = round(compute_ema(closes, 21)[-1], 2)
    rsi14 = compute_rsi_wilder(closes, 14)
    atr14 = compute_atr_wilder(candles, 14)
    last_close = float(latest["close"])

    if rsi14 is None or atr14 is None or atr14 <= 0:
        return {
            "symbol": sym, "market": "us", "currency": "USD", "action": "NO TRADE",
            "entry": None, "stop_loss": None, "target": None, "quantity": 0,
            "planned_risk_usd": 0.0, "risk_reward_ratio": None, "timeframe": "1h",
            "candle_timestamp": cts, "candle_count": len(candles),
            "reason": "Indicators unavailable", "data_freshness": freshness,
            "risk_status": "N/A", "risk_reasons": [], "paper": True, "live_enabled": False, "date_et": today_et,
        }

    # Exit-only check if holding an open US long position (no shorting)
    open_pos = next(
        (p for p in (portfolio or {}).get("positions", []) if str(p.get("symbol", p.get("ticker", ""))).upper() == sym),
        None,
    )
    if open_pos is not None and int(round(float(open_pos.get("qty", open_pos.get("shares", 0))))) > 0:
        held_qty = int(round(float(open_pos.get("qty", open_pos.get("shares", 0)))))
        pos_stop = open_pos.get("stop_loss")
        pos_tgt = open_pos.get("target")
        exit_why = None
        if pos_stop is not None and last_close <= float(pos_stop):
            exit_why = "US stop-loss hit on 1h close (%.2f <= %.2f)" % (last_close, float(pos_stop))
        elif pos_tgt is not None and last_close >= float(pos_tgt):
            exit_why = "US target hit on 1h close (%.2f >= %.2f)" % (last_close, float(pos_tgt))
        if exit_why:
            entry_px = round(last_close, 2)
            prop = {
                "symbol": sym, "currency": "USD", "side": "SELL", "quantity": held_qty,
                "entry": entry_px, "stop_loss": pos_stop, "target": pos_tgt,
                "candle_timestamp": cts, "candle_count": len(candles), "data_freshness": freshness,
            }
            verdict = validate_us_trade(prop, cfg, portfolio, decisions_state=decisions_state, now_utc=now, candle_count=len(candles))
            return {
                "symbol": sym, "market": "us", "currency": "USD", "action": "SELL",
                "entry": entry_px, "stop_loss": pos_stop, "target": pos_tgt, "quantity": held_qty,
                "planned_risk_usd": 0.0, "risk_reward_ratio": None,
                "timeframe": "1h", "candle_timestamp": cts, "candle_count": len(candles),
                "reason": exit_why, "data_freshness": freshness,
                "risk_status": verdict["verdict"], "risk_reasons": verdict["reasons"],
                "paper": True, "live_enabled": False, "date_et": today_et,
            }

    prev3_high = max(float(c["high"]) for c in candles[-4:-1])
    prev3_low = min(float(c["low"]) for c in candles[-4:-1])
    if last_close > prev3_high and last_close > ema9 > ema21 and 50.0 <= rsi14 <= 75.0:
        entry = round(last_close, 2)
        stop = round(min(prev3_low, entry - atr14), 2)
        target = round(entry + max(float(cfg.get("min_reward_risk", 2.0)), 2.0) * (entry - stop), 2)
        cash = float((portfolio or {}).get("cash", 0.0))
        sz = compute_us_position_size(entry, stop, cash, cash, cfg)
        if sz["qty"] > 0:
            prop = {
                "symbol": sym, "currency": "USD", "side": "BUY", "quantity": sz["qty"],
                "entry": entry, "stop_loss": stop, "target": target,
                "candle_timestamp": cts, "candle_count": len(candles), "data_freshness": freshness,
            }
            verdict = validate_us_trade(prop, cfg, portfolio, decisions_state=decisions_state, now_utc=now, candle_count=len(candles))
            return {
                "symbol": sym, "market": "us", "currency": "USD", "action": "BUY",
                "entry": entry, "stop_loss": stop, "target": target, "quantity": sz["qty"],
                "planned_risk_usd": sz["planned_risk_usd"], "risk_reward_ratio": verdict["risk_reward_ratio"],
                "timeframe": "1h", "candle_timestamp": cts, "candle_count": len(candles),
                "reason": "US 1h breakout above 3-bar high %.2f (EMA9 %.2f > EMA21 %.2f, RSI14 %.1f)" % (prev3_high, ema9, ema21, rsi14),
                "data_freshness": freshness, "risk_status": verdict["verdict"], "risk_reasons": verdict["reasons"],
                "paper": True, "live_enabled": False, "date_et": today_et,
            }

    return {
        "symbol": sym, "market": "us", "currency": "USD", "action": "NO TRADE",
        "entry": None, "stop_loss": None, "target": None, "quantity": 0,
        "planned_risk_usd": 0.0, "risk_reward_ratio": None, "timeframe": "1h",
        "candle_timestamp": cts, "candle_count": len(candles),
        "reason": "No US 1h BUY setup (close %.2f, EMA9 %.2f, EMA21 %.2f, RSI14 %.1f)" % (last_close, ema9, ema21, rsi14),
        "data_freshness": freshness, "risk_status": "N/A", "risk_reasons": [],
        "paper": True, "live_enabled": False, "date_et": today_et,
    }


def scan_us_once(
    paths,
    provider=None,
    *,
    cfg=None,
    now_utc=None,
    slot_label=None,
    manual=False,
    allow_closed=False,
    notify=False,
    store=None,
    notify_urlopen_fn=None,
    smtp_cls=None
):
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    loaded_cfg = cfg if cfg is not None else load_us_config(paths.config_path)
    assert_us_paper_only(loaded_cfg)
    et_dt = to_eastern(now)
    today_et = et_dt.date().isoformat()
    extra_holidays = loaded_cfg.get("extra_holidays")

    trading_ok, day_why = is_us_trading_day(et_dt.date(), extra_holidays=extra_holidays)
    market_open, market_why = is_us_market_open(now, extra_holidays=extra_holidays)
    if (not trading_ok or not market_open) and not allow_closed:
        return {
            "scan_id": "US-SKIP-%s" % et_dt.strftime("%Y%m%d-%H%M%S"),
            "market": "us", "date_et": today_et, "timestamp_et": et_iso(now),
            "slot_et": slot_label, "manual": bool(manual),
            "status": "SKIPPED_CLOSED" if not trading_ok else "SKIPPED_SESSION_CLOSED",
            "reason": day_why if not trading_ok else market_why,
            "signals": [], "tickets_created": [], "errors": [],
        }

    if slot_label and not manual:
        if store is not None and store.has_scan_slot("us", slot_label):
            return {
                "scan_id": "US-DUP-%s" % slot_label, "market": "us", "date_et": today_et,
                "status": "DUPLICATE_SLOT_SKIPPED", "signals": [], "tickets_created": [], "errors": [],
            }
        if store is None:
            existing_sc = read_json_safe(paths.scans_path, default={"processed_slots": []}) or {}
            if slot_label in (existing_sc.get("processed_slots") or []):
                return {
                    "scan_id": "US-DUP-%s" % slot_label, "market": "us", "date_et": today_et,
                    "status": "DUPLICATE_SLOT_SKIPPED", "signals": [], "tickets_created": [], "errors": [],
                }

    if store is None:
        paths.ensure_state_dir()
    pf = load_us_portfolio(paths.portfolio_path, initial_capital=loaded_cfg["virtual_capital"], store=store)
    decs = {"decisions": store.load_decisions("us")} if store is not None else (read_json_safe(paths.decisions_path, default={"decisions": []}) or {"decisions": []})
    sig_state = (
        {"signals": store.load_signals("us"), "tickets": store.load_tickets("us"), "emitted_keys": []}
        if store is not None
        else (read_json_safe(paths.signals_path, default={"signals": [], "tickets": [], "emitted_keys": []}) or {"signals": [], "tickets": [], "emitted_keys": []})
    )
    emitted = set(sig_state.get("emitted_keys") or [])
    for s in sig_state.get("signals") or []:
        if s.get("action") in ("BUY", "SELL"):
            emitted.add("%s|%s|%s" % (s.get("symbol"), s.get("action"), s.get("candle_timestamp")))

    prov = provider or YahooUSProvider()
    signals, new_tickets, errors, latest_prices = [], [], [], {}
    for sym in loaded_cfg["watchlist"]:
        series = prov.fetch_hourly_candles(sym, now_utc=now, extra_holidays=extra_holidays)
        if not series.get("ok"):
            errors.append({"symbol": sym, "error": series.get("error")})
        elif series.get("candles"):
            latest_prices[sym] = float(series["candles"][-1]["close"])
        sig = analyze_us_symbol(series, loaded_cfg, pf, decisions_state=decs, now_utc=now)
        sig["scan_timestamp_et"] = et_iso(now)
        sig["slot_et"] = slot_label
        signals.append(sig)
        if sig["action"] in ("BUY", "SELL") and sig["risk_status"] == "PASS":
            dkey = "%s|%s|%s" % (sig["symbol"], sig["action"], sig["candle_timestamp"])
            if dkey not in emitted:
                raw_id = "%s|%s|%s" % (sig["symbol"], sig["action"], sig["candle_timestamp"])
                aid = "US-%s-%s-%s-%s" % (
                    today_et.replace("-", ""), sig["symbol"], sig["action"],
                    hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12].upper(),
                )
                ticket = {
                    "approval_id": aid, "market": "us", "exchange": "NYSE/NASDAQ", "currency": "USD",
                    "side": sig["action"], "symbol": sig["symbol"], "quantity": sig["quantity"],
                    "entry": sig["entry"], "stop_loss": sig["stop_loss"], "target": sig["target"],
                    "order_value_usd": round(sig["quantity"] * sig["entry"], 2),
                    "planned_risk_usd": sig["planned_risk_usd"], "risk_reward_ratio": sig["risk_reward_ratio"],
                    "candle_timestamp": sig["candle_timestamp"], "candle_count": sig["candle_count"],
                    "data_freshness": sig["data_freshness"], "reason": sig["reason"],
                    "date_et": today_et, "created_at_et": et_iso(now), "status": "PENDING_APPROVAL",
                    "paper": True, "live_enabled": False,
                }
                new_tickets.append(ticket)
                emitted.add(dkey)
                sig["approval_id"] = aid
                sig["ticket_status"] = "PENDING_APPROVAL"

    scan_record = {
        "scan_id": "US-SCAN-%s" % et_dt.strftime("%Y%m%d-%H%M%S"),
        "market": "us", "date_et": today_et, "timestamp_et": et_iso(now),
        "slot_et": slot_label, "manual": bool(manual),
        "status": "OK" if not errors else ("PARTIAL_OUTAGE" if len(errors) < len(loaded_cfg["watchlist"]) else "PROVIDER_OUTAGE"),
        "provider": getattr(prov, "name", "unknown"),
        "signals": signals, "tickets_created": [t["approval_id"] for t in new_tickets],
        "errors": errors, "paper": True,
    }

    if store is not None:
        store.save_scan_bundle("us", scan_record, signals, new_tickets, slot_key=slot_label)
        if latest_prices:
            prev_p = store.get_runtime_state("us:latest_prices", default={}) or {}
            prev_p.update(latest_prices)
            store.set_runtime_state("us:latest_prices", prev_p)
    else:
        sc = read_json_safe(paths.scans_path, default={"scans": [], "processed_slots": [], "latest_prices": {}})
        sc["scans"].append(scan_record)
        if slot_label and slot_label not in sc["processed_slots"]:
            sc["processed_slots"].append(slot_label)
        sc["latest_prices"].update(latest_prices)
        atomic_write_json(paths.scans_path, sc)

        sig_state["signals"].extend(signals)
        sig_state["tickets"].extend(new_tickets)
        sig_state["emitted_keys"] = sorted(emitted)
        atomic_write_json(paths.signals_path, sig_state)

    if notify and scan_record["status"] == "PROVIDER_OUTAGE":
        o_key = "%s|%s" % (today_et, slot_label or scan_record["scan_id"])
        claimed = False
        if store is not None:
            doc = store.get_runtime_state("us:notice_outage_alerts", default={"keys": []}) or {"keys": []}
            keys = list(doc.get("keys") or [])
            if o_key not in keys:
                keys.append(o_key)
                store.set_runtime_state("us:notice_outage_alerts", {"keys": keys[-200:]})
                claimed = True
        else:
            nf = paths.state_dir / "notices.json"
            doc = read_json_safe(nf, default={}) or {}
            keys = list(doc.get("outage_alerts") or [])
            if o_key not in keys:
                keys.append(o_key)
                doc["outage_alerts"] = keys[-200:]
                atomic_write_json(nf, doc)
                claimed = True
        if claimed:
            err_lines = "\n".join("- %s: %s" % (e.get("symbol"), e.get("error")) for e in errors)
            broadcast_notice(
                "[US OUTAGE] US Market Data Provider Unavailable (%s)" % today_et,
                "Scan %s failed for all US symbols.\n%s" % (scan_record["scan_id"], err_lines),
                loaded_cfg, urlopen_fn=notify_urlopen_fn, smtp_cls=smtp_cls,
            )

    if notify and new_tickets:
        tg_on, tg_token, tg_chat, _ = telegram_settings(loaded_cfg)
        em_on, em_cfg = email_settings(loaded_cfg)
        for t in new_tickets:
            txt = "\n".join([
                "[US PAPER TRADE ALERT] NYSE/NASDAQ (USD | SIMULATED ONLY)",
                "Action      : %s %d %s @ USD %.2f" % (t["side"], t["quantity"], t["symbol"], t["entry"]),
                "Stop / Tgt  : USD %.2f / USD %.2f | R:R = %.2f" % (t["stop_loss"], t["target"], t["risk_reward_ratio"] or 0.0),
                "Max Loss    : USD %.2f | Order Value: USD %.2f" % (t["planned_risk_usd"], t["order_value_usd"]),
                "Reason      : %s" % t["reason"],
                "Approval ID : %s" % t["approval_id"],
            ])
            if tg_on:
                try:
                    resp = send_telegram_message(
                        tg_token, tg_chat, txt,
                        reply_markup={"inline_keyboard": [[
                            {"text": "APPROVE YES", "callback_data": "APPROVE:%s" % t["approval_id"]},
                            {"text": "REJECT NO", "callback_data": "REJECT:%s" % t["approval_id"]},
                        ]]},
                        urlopen_fn=notify_urlopen_fn,
                    )
                    if store is not None:
                        store.mark_ticket_notified(t["approval_id"], channel="telegram", message_id=(resp.get("result") or {}).get("message_id"))
                except NotificationError:
                    pass
            if em_on:
                try:
                    send_email_message(em_cfg, "[US PAPER ALERT] %s %s" % (t["side"], t["symbol"]), txt, smtp_cls=smtp_cls, urlopen_fn=notify_urlopen_fn)
                    if store is not None:
                        store.mark_ticket_notified(t["approval_id"], channel="email")
                except NotificationError:
                    pass

    return scan_record


def execute_us_decision(ticket, decision, paths, *, cfg=None, now_utc=None, store=None, reply_text=""):
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    loaded_cfg = cfg if cfg is not None else load_us_config(paths.config_path)
    assert_us_paper_only(loaded_cfg)
    aid = ticket["approval_id"]
    dec = str(decision).strip().upper()
    if dec not in ("YES", "NO"):
        raise USApprovalError("Decision must be YES or NO")

    if dec == "NO":
        rec = {
            "approval_id": aid, "symbol": ticket["symbol"], "side": ticket["side"],
            "status": "REJECTED", "date_et": et_date_str(now), "decided_at_et": et_iso(now),
            "reply": reply_text or "NO", "paper": True, "live": False,
        }
        if store is not None:
            try:
                store.record_rejection("us", aid, rec, note="User rejected", decided_at_ist=et_iso(now))
            except Exception as exc:
                raise USApprovalError(str(exc)) from exc
        else:
            d_doc = read_json_safe(paths.decisions_path, default={"decisions": []})
            if any(d.get("approval_id") == aid for d in d_doc["decisions"]):
                raise USApprovalError("Approval ID %s already decided" % aid)
            d_doc["decisions"].append(rec)
            atomic_write_json(paths.decisions_path, d_doc)
            sig_doc = read_json_safe(paths.signals_path, default={"signals": [], "tickets": [], "emitted_keys": []})
            for t in sig_doc.get("tickets", []):
                if t.get("approval_id") == aid:
                    t["status"] = "REJECTED"
                    t["decision_note"] = "User rejected"
                    t["decided_at_et"] = et_iso(now)
            atomic_write_json(paths.signals_path, sig_doc)
        return {"outcome": "REJECTED", "decision": rec}

    decs = {"decisions": store.load_decisions("us")} if store is not None else (read_json_safe(paths.decisions_path, default={"decisions": []}) or {"decisions": []})
    if any(d.get("approval_id") == aid for d in decs["decisions"]):
        raise USApprovalError("Approval ID %s already decided" % aid)

    pf = load_us_portfolio(paths.portfolio_path, initial_capital=loaded_cfg["virtual_capital"], store=store)
    verdict = validate_us_trade(ticket, loaded_cfg, pf, decisions_state=decs, now_utc=now, candle_count=ticket.get("candle_count", 20))
    if verdict["verdict"] != "PASS":
        raise USApprovalError("US Risk blocked approval: %s" % "; ".join(verdict["reasons"]))

    # Always validate via common paper_engine (use isolated temp dir when store is active so container FS stays clean)
    paper_order = {"approval_id": aid, "symbol": ticket["symbol"], "side": ticket["side"].lower(), "qty": int(ticket["quantity"])}
    if store is not None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_cfg = Path(tmp_dir) / "config.json"
            tmp_ledger = Path(tmp_dir) / "simulated_orders.json"
            atomic_write_json(tmp_cfg, loaded_cfg)
            try:
                ledger_rec = paper_execute(tmp_cfg, tmp_ledger, paper_order, risk_passed_today=True, explicit_yes=True, allow_once=True)
            except PaperExecutionError as exc:
                raise USApprovalError("Paper engine rejected US order: %s" % exc) from exc
    else:
        cfg_path = paths.config_path
        if not Path(cfg_path).exists():
            paths.ensure_state_dir()
            atomic_write_json(cfg_path, loaded_cfg)
        try:
            ledger_rec = paper_execute(cfg_path, paths.ledger_path, paper_order, risk_passed_today=True, explicit_yes=True, allow_once=True)
        except PaperExecutionError as exc:
            raise USApprovalError("Paper engine rejected US order: %s" % exc) from exc

    sym = ticket["symbol"].upper()
    qty = int(ticket["quantity"])
    px = float(ticket["entry"])
    gross = round(qty * px, 2)
    today_et = et_date_str(now)
    pf_new = copy.deepcopy(pf)
    if ticket["side"].upper() == "BUY":
        if pf_new["cash"] < gross - 1e-6:
            raise USApprovalError("Insufficient USD cash")
        pf_new["cash"] = round(pf_new["cash"] - gross, 2)
        pf_new["positions"].append({
            "symbol": sym, "exchange": "NYSE/NASDAQ", "qty": qty, "avg_entry_price": px,
            "stop_loss": ticket.get("stop_loss"), "target": ticket.get("target"), "opened_at": et_iso(now), "paper": True,
        })
        risk_val = float(ticket.get("planned_risk_usd", 0.0))
        if risk_val > 0:
            pf_new["daily_risk"][today_et] = round(pf_new["daily_risk"].get(today_et, 0.0) + risk_val, 2)
    else:
        # Exit-only SELL (no shorting)
        pos = next((p for p in pf_new["positions"] if str(p.get("symbol", p.get("ticker", ""))).upper() == sym), None)
        held = int(round(float(pos.get("qty", pos.get("shares", 0))))) if pos else 0
        if pos is None or held < qty:
            raise USApprovalError("Cannot SELL %d %s (held %d); short selling permanently disabled" % (qty, sym, held))
        avg_px = float(pos.get("avg_entry_price", pos.get("avg_price", px)))
        pnl_delta = round((px - avg_px) * qty, 2)
        pf_new["cash"] = round(pf_new["cash"] + gross, 2)
        pf_new["realized_pnl"] = round(float(pf_new.get("realized_pnl", 0.0)) + pnl_delta, 2)
        rem = held - qty
        if rem <= 0:
            pf_new["positions"] = [p for p in pf_new["positions"] if str(p.get("symbol", p.get("ticker", ""))).upper() != sym]
        else:
            pos["qty"] = rem

    trade_id = "US-PAPER-%s-%04d" % (today_et.replace("-", ""), len(pf_new["trade_history"]) + 1)
    trade_rec = {
        "trade_id": trade_id, "approval_id": aid, "market": "us", "currency": "USD",
        "symbol": sym, "side": ticket["side"].upper(), "qty": qty, "price": px,
        "gross_value": gross, "date_et": today_et, "timestamp_et": et_iso(now),
        "status": "PAPER / SIMULATED", "paper": True, "live": False,
    }
    pf_new["trade_history"].append(trade_rec)
    dec_rec = {
        "approval_id": aid, "symbol": sym, "side": ticket["side"].upper(), "quantity": qty, "entry": px,
        "date_et": today_et, "decided_at_et": et_iso(now), "status": "APPROVED_SIMULATED",
        "trade_id": trade_id, "reply": reply_text or "YES", "paper": True, "live": False,
    }

    if store is not None:
        store.record_execution("us", ledger_rec, trade_rec, pf_new, dec_rec)
    else:
        atomic_write_json(paths.portfolio_path, pf_new)
        d_doc = read_json_safe(paths.decisions_path, default={"decisions": []})
        d_doc["decisions"].append(dec_rec)
        atomic_write_json(paths.decisions_path, d_doc)
        sig_doc = read_json_safe(paths.signals_path, default={"signals": [], "tickets": [], "emitted_keys": []})
        for t in sig_doc.get("tickets", []):
            if t.get("approval_id") == aid:
                t["status"] = "APPROVED"
                t["decision_note"] = trade_id
                t["decided_at_et"] = et_iso(now)
        atomic_write_json(paths.signals_path, sig_doc)
    return {"outcome": "APPROVED_SIMULATED", "decision": dec_rec, "ledger_record": ledger_rec, "trade_record": trade_rec, "portfolio": pf_new}
