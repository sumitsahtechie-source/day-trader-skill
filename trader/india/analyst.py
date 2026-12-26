"""1-hour NSE equity signal analyzer (BUY / SELL / NO TRADE).

Evaluates completed 1-hour candles only, computes transparent technical metrics,
sizes positions to <= INR 250 planned risk, and runs India risk validation.
NO TRADE is always a first-class valid output; trades are never forced.
"""

import datetime
import math

from trader.india.calendar_nse import (
    ensure_utc,
    ist_date_str,
    ist_iso,
    to_ist,
    utc_now,
)
from trader.india.portfolio import portfolio_summary
from trader.india.risk import compute_position_size, validate_trade


def _round_tick(price, tick=0.05, mode="nearest"):
    """Round an INR equity price to NSE 0.05 tick size."""
    val = float(price) / tick
    if mode == "down":
        units = math.floor(val + 1e-9)
    elif mode == "up":
        units = math.ceil(val - 1e-9)
    else:
        units = math.floor(val + 0.5 + 1e-9)
    return round(units * tick, 2)


def compute_ema(values, period):
    """Return list of EMA values aligned with `values`."""
    if not values:
        return []
    k = 2.0 / (float(period) + 1.0)
    out = [float(values[0])]
    for price in values[1:]:
        out.append(float(price) * k + out[-1] * (1.0 - k))
    return out


def compute_rsi_wilder(closes, period=14):
    """Wilder's RSI(14); returns None if fewer than period + 1 closes."""
    if len(closes) < period + 1:
        return None
    gains = []
    losses = []
    for idx in range(1, len(closes)):
        diff = float(closes[idx]) - float(closes[idx - 1])
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)
    for idx in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[idx]) / float(period)
        avg_loss = (avg_loss * (period - 1) + losses[idx]) / float(period)

    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def compute_atr_wilder(candles, period=14):
    """Wilder's ATR(14) over completed candles; returns None if insufficient data."""
    if len(candles) < period + 1:
        return None
    trs = []
    for idx in range(1, len(candles)):
        cur = candles[idx]
        prev_close = float(candles[idx - 1]["close"])
        high = float(cur["high"])
        low = float(cur["low"])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
    atr = sum(trs[:period]) / float(period)
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / float(period)
    return round(atr, 4)


def _base_signal(
    symbol,
    *,
    action="NO TRADE",
    entry=None,
    stop_loss=None,
    target=None,
    quantity=0,
    planned_risk_inr=0.0,
    risk_reward_ratio=None,
    candle_timestamp=None,
    reason="",
    data_freshness=None,
    risk_status="N/A",
    risk_reasons=None,
    indicators=None,
    candle_count=0
):
    return {
        "symbol": str(symbol).upper(),
        "exchange": "NSE",
        "currency": "INR",
        "action": action,
        "entry": entry,
        "stop_loss": stop_loss,
        "target": target,
        "quantity": int(quantity),
        "planned_risk_inr": round(float(planned_risk_inr), 2),
        "risk_reward_ratio": risk_reward_ratio,
        "timeframe": "1h",
        "candle_timestamp": candle_timestamp,
        "candle_count": int(candle_count),
        "reason": reason,
        "data_freshness": data_freshness or {"status": "MISSING"},
        "risk_status": risk_status,
        "risk_reasons": list(risk_reasons or []),
        "indicators": indicators or {},
        "paper": True,
        "live_enabled": False,
    }


def analyze_symbol(
    series,
    cfg,
    portfolio,
    *,
    decisions_state=None,
    now_utc=None
):
    """Evaluate completed 1-hour candles for one NSE symbol and return a full signal dict."""
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    today_ist = ist_date_str(now)
    sym = str(series.get("symbol", "")).upper()
    candles = series.get("candles") or []
    min_candles = int(cfg.get("min_candles", 20))
    max_age_min = float(cfg.get("max_candle_age_minutes", 90))

    if not series.get("ok") or not candles:
        return _base_signal(
            sym,
            action="NO TRADE",
            reason=series.get("error") or "Market data unavailable for %s" % sym,
            data_freshness={
                "status": "MISSING",
                "reason": series.get("error") or "No completed candles",
                "fetched_utc": series.get("fetched_utc"),
                "age_minutes": None,
            },
            risk_status="BLOCK",
            risk_reasons=["market_data: missing or provider outage"],
            candle_count=0,
        )

    latest = candles[-1]
    close_utc = datetime.datetime.fromisoformat(latest["close_utc"].replace("Z", "+00:00"))
    age_minutes = round((now - close_utc).total_seconds() / 60.0, 2)
    candle_ts_ist = latest["close_ist"]
    candle_day_ist = candle_ts_ist[:10]

    is_today = candle_day_ist == today_ist
    is_fresh_age = -1.0 <= age_minutes <= max_age_min
    if is_today and is_fresh_age:
        freshness = {
            "status": "FRESH",
            "candle_start_ist": latest["start_ist"],
            "candle_close_ist": candle_ts_ist,
            "age_minutes": age_minutes,
            "fetched_utc": series.get("fetched_utc"),
            "provider": series.get("provider"),
        }
    else:
        why_stale = (
            "waiting for today's completed 1h candle (latest closed %s)" % candle_ts_ist
            if not is_today
            else "latest 1h candle closed %.1f min ago (max %.1f min)" % (age_minutes, max_age_min)
        )
        freshness = {
            "status": "STALE",
            "reason": why_stale,
            "candle_start_ist": latest["start_ist"],
            "candle_close_ist": candle_ts_ist,
            "age_minutes": age_minutes,
            "fetched_utc": series.get("fetched_utc"),
            "provider": series.get("provider"),
        }

    if len(candles) < min_candles:
        return _base_signal(
            sym,
            action="NO TRADE",
            candle_timestamp=candle_ts_ist,
            reason="Insufficient completed 1h candles (%d < %d required)" % (len(candles), min_candles),
            data_freshness=freshness,
            risk_status="BLOCK",
            risk_reasons=["insufficient_data: need %d completed 1h candles, got %d" % (min_candles, len(candles))],
            candle_count=len(candles),
        )

    if freshness["status"] != "FRESH":
        return _base_signal(
            sym,
            action="NO TRADE",
            candle_timestamp=candle_ts_ist,
            reason="Stale or pre-first-candle data: %s" % freshness["reason"],
            data_freshness=freshness,
            risk_status="BLOCK",
            risk_reasons=["market_data: %s" % freshness["reason"]],
            candle_count=len(candles),
        )

    closes = [float(c["close"]) for c in candles]
    ema9_list = compute_ema(closes, 9)
    ema21_list = compute_ema(closes, 21)
    ema9 = round(ema9_list[-1], 2)
    ema21 = round(ema21_list[-1], 2)
    ema9_prev = ema9_list[-2]
    rsi14 = compute_rsi_wilder(closes, 14)
    atr14 = compute_atr_wilder(candles, 14)
    last_close = float(latest["close"])
    last_open = float(latest["open"])
    indicators = {
        "close": round(last_close, 2),
        "ema9": ema9,
        "ema21": ema21,
        "rsi14": rsi14,
        "atr14": round(atr14, 2) if atr14 is not None else None,
    }

    if rsi14 is None or atr14 is None or atr14 <= 0:
        return _base_signal(
            sym,
            action="NO TRADE",
            candle_timestamp=candle_ts_ist,
            reason="Indicators unavailable (insufficient range/volatility)",
            data_freshness=freshness,
            risk_status="N/A",
            indicators=indicators,
            candle_count=len(candles),
        )

    # Check if we hold an existing open position
    open_pos = None
    for pos in (portfolio or {}).get("positions", []):
        if str(pos.get("symbol", "")).upper() == sym:
            open_pos = pos
            break

    if open_pos is not None and open_pos.get("qty", 0) > 0:
        held_qty = int(open_pos["qty"])
        pos_stop = open_pos.get("stop_loss")
        pos_target = open_pos.get("target")
        exit_reason = None
        if pos_stop is not None and last_close <= float(pos_stop):
            exit_reason = "Stop-loss hit on 1h close (%.2f <= %.2f)" % (last_close, float(pos_stop))
        elif pos_target is not None and last_close >= float(pos_target):
            exit_reason = "Target hit on 1h close (%.2f >= %.2f)" % (last_close, float(pos_target))
        elif last_close < ema21 and ema9 < ema21 and last_close < last_open:
            exit_reason = (
                "Bearish 1h reversal on open position (close %.2f < EMA21 %.2f, EMA9 %.2f < EMA21)"
                % (last_close, ema21, ema9)
            )

        if not exit_reason:
            return _base_signal(
                sym,
                action="NO TRADE",
                candle_timestamp=candle_ts_ist,
                reason="Open long (%d shares @ %.2f): hold; close %.2f, EMA9 %.2f, EMA21 %.2f, RSI14 %.1f"
                % (held_qty, open_pos["avg_entry_price"], last_close, ema9, ema21, rsi14),
                data_freshness=freshness,
                risk_status="N/A",
                indicators=indicators,
                candle_count=len(candles),
            )

        entry_px = _round_tick(last_close, mode="nearest")
        proposal = {
            "symbol": sym,
            "exchange": "NSE",
            "segment": "CASH_EQUITY",
            "side": "SELL",
            "quantity": held_qty,
            "entry": entry_px,
            "stop_loss": pos_stop,
            "target": pos_target,
            "candle_timestamp": candle_ts_ist,
            "candle_count": len(candles),
            "data_freshness": freshness,
        }
        verdict = validate_trade(
            proposal, cfg, portfolio, decisions_state=decisions_state, now_utc=now, candle_count=len(candles)
        )
        return _base_signal(
            sym,
            action="SELL",
            entry=entry_px,
            stop_loss=pos_stop,
            target=pos_target,
            quantity=held_qty,
            planned_risk_inr=0.0,
            risk_reward_ratio=None,
            candle_timestamp=candle_ts_ist,
            reason=exit_reason,
            data_freshness=freshness,
            risk_status=verdict["verdict"],
            risk_reasons=verdict["reasons"],
            indicators=indicators,
            candle_count=len(candles),
        )

    # No open position -> evaluate long BUY setup (short selling disabled)
    prev_3_high = max(float(c["high"]) for c in candles[-4:-1])
    prev_swing_low = min(float(c["low"]) for c in candles[-6:-1])
    prev_close = float(candles[-2]["close"])

    trend_bullish = last_close > ema21 and ema9 > ema21
    momentum_ok = 45.0 <= rsi14 <= 70.0
    bullish_candle = last_close > last_open
    breakout_or_pullback = (last_close > prev_3_high) or (prev_close <= ema9_prev and last_close > ema9)

    if not (trend_bullish and momentum_ok and bullish_candle and breakout_or_pullback):
        if last_close < ema21 and ema9 < ema21:
            note = "Bearish 1h trend (close %.2f < EMA21 %.2f); no open position and shorting disabled" % (
                last_close, ema21
            )
        else:
            note = "No 1h BUY setup (close %.2f, EMA9 %.2f, EMA21 %.2f, RSI14 %.1f)" % (
                last_close, ema9, ema21, rsi14
            )
        return _base_signal(
            sym,
            action="NO TRADE",
            candle_timestamp=candle_ts_ist,
            reason=note,
            data_freshness=freshness,
            risk_status="N/A",
            indicators=indicators,
            candle_count=len(candles),
        )

    entry_px = _round_tick(last_close, mode="nearest")
    raw_stop = min(prev_swing_low, entry_px - 1.5 * atr14)
    # Clamp minimum stop distance to 0.3% so tiny noise does not oversize qty
    stop_px = _round_tick(min(raw_stop, entry_px * 0.997), mode="down")
    if stop_px <= 0 or stop_px >= entry_px:
        return _base_signal(
            sym,
            action="NO TRADE",
            candle_timestamp=candle_ts_ist,
            reason="Invalid stop-loss geometry at entry %.2f" % entry_px,
            data_freshness=freshness,
            risk_status="N/A",
            indicators=indicators,
            candle_count=len(candles),
        )

    risk_ps = entry_px - stop_px
    if risk_ps / entry_px > 0.05:
        return _base_signal(
            sym,
            action="NO TRADE",
            candle_timestamp=candle_ts_ist,
            reason="Volatility stop too wide (%.2f%% > 5%%); skipping trade" % (100.0 * risk_ps / entry_px),
            data_freshness=freshness,
            risk_status="N/A",
            indicators=indicators,
            candle_count=len(candles),
        )

    min_rr = float(cfg.get("min_reward_risk", 1.5))
    target_rr = max(2.0, min_rr)
    target_px = _round_tick(entry_px + target_rr * risk_ps, mode="up")
    actual_rr = round((target_px - entry_px) / risk_ps, 2)

    pf_summary = portfolio_summary(
        portfolio, latest_prices={sym: entry_px}, today_ist=today_ist,
        max_daily_risk_inr=float(cfg.get("max_daily_risk_inr", 500.0)),
    )
    sizing = compute_position_size(
        entry_px, stop_px, pf_summary["cash"], pf_summary["total_equity"], cfg
    )
    qty = sizing["qty"]
    if qty <= 0:
        return _base_signal(
            sym,
            action="NO TRADE",
            entry=entry_px,
            stop_loss=stop_px,
            target=target_px,
            quantity=0,
            planned_risk_inr=0.0,
            risk_reward_ratio=actual_rr,
            candle_timestamp=candle_ts_ist,
            reason="Position size is 0 (bound by %s; risk/share INR %.2f)" % (sizing["bound_by"], risk_ps),
            data_freshness=freshness,
            risk_status="BLOCK",
            risk_reasons=["sizing: 0 whole shares fit within risk/cash limits"],
            indicators=indicators,
            candle_count=len(candles),
        )

    proposal = {
        "symbol": sym,
        "exchange": "NSE",
        "segment": "CASH_EQUITY",
        "side": "BUY",
        "quantity": qty,
        "entry": entry_px,
        "stop_loss": stop_px,
        "target": target_px,
        "candle_timestamp": candle_ts_ist,
        "candle_count": len(candles),
        "data_freshness": freshness,
    }
    verdict = validate_trade(
        proposal, cfg, portfolio, decisions_state=decisions_state, now_utc=now, candle_count=len(candles)
    )
    setup_desc = "1h breakout above 3-bar high %.2f" % prev_3_high if last_close > prev_3_high else "1h EMA9 pullback bounce"
    reason = "%s; close %.2f > EMA9 %.2f > EMA21 %.2f, RSI14 %.1f, ATR14 %.2f" % (
        setup_desc, last_close, ema9, ema21, rsi14, atr14
    )
    return _base_signal(
        sym,
        action="BUY",
        entry=entry_px,
        stop_loss=stop_px,
        target=target_px,
        quantity=qty,
        planned_risk_inr=sizing["planned_risk_inr"],
        risk_reward_ratio=actual_rr,
        candle_timestamp=candle_ts_ist,
        reason=reason,
        data_freshness=freshness,
        risk_status=verdict["verdict"],
        risk_reasons=verdict["reasons"],
        indicators=indicators,
        candle_count=len(candles),
    )
