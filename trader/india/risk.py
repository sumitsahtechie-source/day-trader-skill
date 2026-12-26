"""Independent India NSE cash-equity pre-trade risk engine (IST, INR, paper-only).

This module is completely independent from the US/NYSE risk engine and never
bypasses US restrictions. Passing risk checks verifies rule compliance only;
it never guarantees that a trade is safe or profitable.
"""

import datetime
import math

from trader.india.calendar_nse import (
    CALENDAR_YEARS,
    NSE_CLOSE,
    NSE_OPEN,
    calendar_known,
    ensure_utc,
    is_trading_day,
    ist_date_str,
    ist_iso,
    parse_hhmm,
    to_ist,
    utc_now,
)
from trader.india.config import DEFAULT_CONFIG, assert_paper_only
from trader.india.costs import estimate_trade_charges
from trader.india.portfolio import get_position

RISK_DISCLAIMER = (
    "Rule validation only: PASS does NOT mean the trade is safe, liquid, or profitable."
)


class IndiaRiskError(Exception):
    """Raised when India risk inputs or configuration are invalid."""


def _finite_pos(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def max_risk_per_trade_inr(cfg):
    """Enforce the stricter of configured rupee risk and percentage of virtual capital."""
    cap = float(cfg.get("virtual_capital", 50000.0))
    pct = float(cfg.get("risk_per_trade_pct", 0.5))
    inr_cap = float(cfg.get("risk_per_trade_inr", 250.0))
    return round(min(inr_cap, cap * pct / 100.0), 2)


def compute_position_size(entry, stop_loss, cash_available, total_equity, cfg):
    """Compute whole-share NSE equity quantity bounded by max INR 250 risk, cash, and position cap."""
    e = _finite_pos(entry)
    s = _finite_pos(stop_loss)
    if e is None or s is None or s >= e:
        return {
            "qty": 0,
            "risk_per_share": 0.0,
            "planned_risk_inr": 0.0,
            "order_value_inr": 0.0,
            "bound_by": "invalid_stop",
        }
    risk_ps = round(e - s, 4)
    if risk_ps <= 0:
        return {
            "qty": 0,
            "risk_per_share": 0.0,
            "planned_risk_inr": 0.0,
            "order_value_inr": 0.0,
            "bound_by": "zero_risk",
        }

    max_risk = max_risk_per_trade_inr(cfg)
    risk_qty = int(math.floor((max_risk + 1e-9) / risk_ps))

    buf_pct = float(cfg.get("cash_buffer_pct", 5.0))
    reserve = round(float(cfg.get("virtual_capital", 50000.0)) * buf_pct / 100.0, 2)
    usable_cash = max(float(cash_available) - reserve, 0.0)
    cash_qty = int(math.floor((usable_cash + 1e-9) / e))

    max_pos_pct = float(cfg.get("max_position_pct", 50.0))
    pos_cap_inr = max(float(total_equity) * max_pos_pct / 100.0, 0.0)
    pos_qty = int(math.floor((pos_cap_inr + 1e-9) / e))

    limits = [
        ("max_risk_inr", risk_qty),
        ("available_cash", cash_qty),
        ("max_position_pct", pos_qty),
    ]
    qty = max(0, min(val for _, val in limits))
    bound_by = next(name for name, val in limits if val == qty)

    return {
        "qty": qty,
        "risk_per_share": round(risk_ps, 4),
        "planned_risk_inr": round(qty * risk_ps, 2),
        "order_value_inr": round(qty * e, 2),
        "bound_by": bound_by,
        "max_risk_limit_inr": max_risk,
    }


def validate_trade(
    proposal,
    cfg,
    portfolio,
    *,
    decisions_state=None,
    now_utc=None,
    candle_count=None
):
    """Validate one proposed NSE cash-equity paper order/signal against all India risk rules.

    Returns a structured verdict dict:
    {
        "verdict": "PASS" | "BLOCK",
        "reasons": [...],
        "warnings": [...],
        "symbol": ...,
        "side": ...,
        "exchange": "NSE",
        "planned_risk_inr": ...,
        "risk_reward_ratio": ...,
        "order_value_inr": ...,
        "checked_at_ist": ...,
        "date_ist": ...,
        "paper": True,
        "safety_note": RISK_DISCLAIMER,
    }
    """
    merged_cfg = dict(DEFAULT_CONFIG)
    merged_cfg.update(cfg or {})
    assert_paper_only(merged_cfg)

    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    ist_dt = to_ist(now)
    today_ist = ist_dt.date().isoformat()
    reasons = []
    warnings = []

    if not isinstance(proposal, dict):
        return _block_result("UNKNOWN", "", now, ["Invalid proposal object"], warnings)

    sym = str(proposal.get("symbol", "")).strip().upper()
    side = str(proposal.get("side") or proposal.get("action") or "").strip().upper()
    exchange = str(proposal.get("exchange") or "NSE").strip().upper()
    segment = str(proposal.get("segment") or "CASH_EQUITY").strip().upper()

    # 1, 2, 3. IST timezone, trading day (weekends/holidays), and NSE hours (09:15-15:30 IST)
    if not calendar_known(ist_dt.date()):
        warnings.append(
            "NSE holiday calendar covers %s only; verify %s via extra_holidays"
            % ("-".join(str(y) for y in CALENDAR_YEARS), ist_dt.date().isoformat())
        )
    extra_holidays = merged_cfg.get("extra_holidays")
    trading_ok, day_reason = is_trading_day(ist_dt.date(), extra_holidays=extra_holidays)
    if not trading_ok:
        reasons.append("market_closed: %s (%s IST)" % (day_reason, ist_dt.strftime("%Y-%m-%d %H:%M")))
    else:
        t = ist_dt.time().replace(second=0, microsecond=0)
        if t < NSE_OPEN or ist_dt.time() >= NSE_CLOSE:
            reasons.append(
                "market_hours: outside NSE equity hours 09:15-15:30 IST (current %s IST)"
                % ist_dt.strftime("%H:%M")
            )
        else:
            before = parse_hhmm(merged_cfg.get("no_entries_before", "09:15"), "no_entries_before")
            after = parse_hhmm(merged_cfg.get("no_entries_after", "15:15"), "no_entries_after")
            if side == "BUY":
                if before is not None and t < before:
                    reasons.append("entry_window: before no_entries_before %s IST" % before.strftime("%H:%M"))
                if after is not None and t > after:
                    reasons.append("entry_window: after no_entries_after %s IST" % after.strftime("%H:%M"))

    # 4. Watchlist, exchange, and cash-equity validation
    if exchange != "NSE":
        reasons.append("exchange: only NSE cash equity is permitted, got %r" % exchange)
    if segment not in ("CASH_EQUITY", "CNC", "EQUITY"):
        reasons.append("segment: only cash equity is permitted (no F&O/margin), got %r" % segment)
    if str(proposal.get("product") or "CNC").strip().upper() in ("MIS", "NRML", "FNO", "MARGIN"):
        reasons.append("product: margin/leverage/F&O products are permanently disabled")

    watchlist = {str(w).strip().upper() for w in (merged_cfg.get("watchlist") or [])}
    if not sym:
        reasons.append("symbol: missing symbol")
    elif sym not in watchlist:
        reasons.append("watchlist: %s is not in approved NSE watchlist %s" % (sym, sorted(watchlist)))

    if side not in ("BUY", "SELL"):
        reasons.append("side: must be BUY or SELL, got %r" % side)

    # 9 & 10. Market data freshness & sufficiency checks
    freshness = proposal.get("data_freshness")
    max_age = float(merged_cfg.get("max_candle_age_minutes", 90))
    if not isinstance(freshness, dict):
        reasons.append("market_data: missing data_freshness metadata")
    else:
        status = str(freshness.get("status", "")).upper()
        age = freshness.get("age_minutes")
        if status != "FRESH":
            reasons.append("market_data: %s data (%s)" % (status or "INVALID", freshness.get("reason") or "not fresh"))
        elif isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(float(age)):
            reasons.append("market_data: missing candle age_minutes")
        elif float(age) < -1.0 or float(age) > max_age:
            reasons.append("market_data: stale candle (%.1f min old, max %.1f min)" % (float(age), max_age))

    candle_ts = proposal.get("candle_timestamp")
    if not candle_ts:
        reasons.append("market_data: missing completed 1h candle_timestamp")
    else:
        candle_day = str(candle_ts)[:10]
        if trading_ok and candle_day != today_ist:
            reasons.append(
                "market_data: candle_timestamp %s is not from today's IST session (%s)"
                % (candle_day, today_ist)
            )
        try:
            candle_dt = ensure_utc(datetime.datetime.fromisoformat(str(candle_ts).strip().replace("Z", "+00:00")))
            dynamic_age = (now - candle_dt).total_seconds() / 60.0
            if dynamic_age < -1.0:
                reasons.append("market_data: candle_timestamp %s is in the future" % candle_ts)
            elif dynamic_age > max_age:
                reasons.append(
                    "market_data: candle_timestamp %s is stale at validation time (%.1f min old, max %.1f min)"
                    % (candle_ts, dynamic_age, max_age)
                )
        except ValueError:
            reasons.append("market_data: invalid candle_timestamp %r" % candle_ts)

    min_candles = int(merged_cfg.get("min_candles", 20))
    c_count = candle_count if candle_count is not None else proposal.get("candle_count")
    if c_count is None or isinstance(c_count, bool) or int(c_count) < min_candles:
        reasons.append(
            "insufficient_data: need at least %d completed 1h candles, got %r" % (min_candles, c_count)
        )

    # 5. Entry price, stop-loss, target, and quantity validation
    entry = _finite_pos(proposal.get("entry"))
    stop = _finite_pos(proposal.get("stop_loss"))
    target = _finite_pos(proposal.get("target"))
    raw_qty = proposal.get("quantity", proposal.get("qty"))

    if isinstance(raw_qty, bool):
        qty = 0
        reasons.append("quantity: boolean quantity is invalid")
    else:
        try:
            q_num = float(raw_qty)
            if not math.isfinite(q_num) or q_num <= 0 or abs(q_num - round(q_num)) > 1e-9:
                qty = 0
                reasons.append("quantity: NSE equity quantity must be a positive whole integer, got %r" % raw_qty)
            else:
                qty = int(round(q_num))
        except (TypeError, ValueError, OverflowError):
            qty = 0
            reasons.append("quantity: invalid quantity %r" % raw_qty)

    if entry is None:
        reasons.append("entry: entry price must be positive and finite")

    planned_risk_inr = 0.0
    rr_ratio = None
    order_value_inr = round(qty * entry, 2) if (qty > 0 and entry is not None) else 0.0

    # Portfolio values
    cash = float((portfolio or {}).get("cash", 0.0))
    open_pos = get_position(portfolio or {}, sym)
    held_qty = open_pos["qty"] if open_pos else 0
    total_exposure = sum(
        float(p.get("qty", 0)) * float(p.get("avg_entry_price", 0.0))
        for p in (portfolio or {}).get("positions", [])
    )
    total_equity = cash + total_exposure

    if side == "BUY":
        if stop is None:
            reasons.append("stop_loss: BUY entry requires a valid positive stop_loss")
        if target is None:
            reasons.append("target: BUY entry requires a valid positive target")

        if entry is not None and stop is not None:
            if stop >= entry:
                reasons.append("stop_loss: stop %.2f must be strictly below entry %.2f for BUY" % (stop, entry))
            else:
                risk_ps = entry - stop
                if risk_ps / entry < 0.0005:
                    reasons.append("stop_loss: stop %.2f is too tight (< 0.05%% from entry %.2f)" % (stop, entry))
                else:
                    planned_risk_inr = round(qty * risk_ps, 2)
                    max_risk = max_risk_per_trade_inr(merged_cfg)
                    if planned_risk_inr > max_risk + 0.01:
                        reasons.append(
                            "max_risk: planned risk INR %.2f exceeds max INR %.2f per trade"
                            % (planned_risk_inr, max_risk)
                        )

                    if target is not None:
                        if target <= entry:
                            reasons.append("target: target %.2f must be strictly above entry %.2f for BUY" % (target, entry))
                        else:
                            rr_ratio = round((target - entry) / risk_ps, 2)
                            min_rr = float(merged_cfg.get("min_reward_risk", 1.5))
                            if rr_ratio < min_rr - 1e-9:
                                reasons.append(
                                    "risk_reward: %.2f is below minimum %.2f" % (rr_ratio, min_rr)
                                )

        # 7. Cash, margin, existing position, and concentration validation
        est_buy_chg = estimate_trade_charges(
            "BUY", order_value_inr, merged_cfg.get("cost_model"), trade_mode="DELIVERY", apply_dp=False
        )["total_charges_inr"]
        total_cash_needed = round(order_value_inr + est_buy_chg, 2)
        if total_cash_needed > cash + 1e-6:
            reasons.append(
                "cash: order value INR %.2f (+est charges INR %.2f = INR %.2f) exceeds available cash INR %.2f (margin disabled)"
                % (order_value_inr, est_buy_chg, total_cash_needed, cash)
            )
        else:
            buf_pct = float(merged_cfg.get("cash_buffer_pct", 5.0))
            reserve = round(float(merged_cfg.get("virtual_capital", 50000.0)) * buf_pct / 100.0, 2)
            if cash - total_cash_needed < reserve - 0.01:
                reasons.append(
                    "cash_buffer: remaining cash INR %.2f would fall below %.1f%% buffer (INR %.2f)"
                    % (max(cash - total_cash_needed, 0.0), buf_pct, reserve)
                )

        if held_qty > 0:
            reasons.append(
                "existing_position: already holding %d shares of %s (pyramiding disabled)" % (held_qty, sym)
            )

        max_pos_pct = float(merged_cfg.get("max_position_pct", 50.0))
        if total_equity > 0 and order_value_inr > (total_equity * max_pos_pct / 100.0) + 0.01:
            reasons.append(
                "position_cap: order value INR %.2f exceeds %.1f%% of account equity (INR %.2f)"
                % (order_value_inr, max_pos_pct, total_equity)
            )

        # 8. Duplicate trade & daily risk limits
        daily_used = float(((portfolio or {}).get("daily_risk") or {}).get(today_ist, 0.0))
        daily_cap = float(merged_cfg.get("max_daily_risk_inr", 500.0))
        if daily_used + planned_risk_inr > daily_cap + 0.01:
            reasons.append(
                "daily_risk: INR %.2f used + INR %.2f planned = INR %.2f exceeds daily cap INR %.2f"
                % (daily_used, planned_risk_inr, daily_used + planned_risk_inr, daily_cap)
            )

        history = (portfolio or {}).get("trade_history") or []
        buys_today = [t for t in history if t.get("date_ist") == today_ist and t.get("side") == "BUY"]
        max_trades = int(merged_cfg.get("max_trades_per_day", 2))
        if len(buys_today) >= max_trades:
            reasons.append("daily_trades: %d BUY trades already executed today (limit %d)" % (len(buys_today), max_trades))

    elif side == "SELL":
        # Exit-only check: short selling is permanently disabled
        if held_qty <= 0:
            reasons.append("short_selling_disabled: cannot SELL %s with 0 held shares" % sym)
        elif qty > held_qty:
            reasons.append(
                "short_selling_disabled: cannot SELL %d %s when holding %d shares" % (qty, sym, held_qty)
            )

    history = (portfolio or {}).get("trade_history") or []
    orders_today = [t for t in history if t.get("date_ist") == today_ist]
    max_orders = int(merged_cfg.get("max_orders_per_day", 6))
    if max_orders > 0 and len(orders_today) >= max_orders:
        reasons.append("daily_orders: %d orders already executed today (limit %d)" % (len(orders_today), max_orders))

    # Duplicate check across portfolio trade history and today's approved decisions
    history = (portfolio or {}).get("trade_history") or []
    for rec in history:
        if rec.get("date_ist") == today_ist and rec.get("symbol") == sym and rec.get("side") == side:
            reasons.append("duplicate: %s %s already simulated today (%s)" % (side, sym, today_ist))
            break
        if candle_ts and rec.get("symbol") == sym and rec.get("side") == side and rec.get("candle_timestamp") == candle_ts:
            reasons.append("duplicate: %s %s already simulated for candle %s" % (side, sym, candle_ts))
            break

    if decisions_state:
        for dec in decisions_state.get("decisions", []):
            if (
                dec.get("status") == "APPROVED_SIMULATED"
                and dec.get("date_ist") == today_ist
                and dec.get("symbol") == sym
                and dec.get("side") == side
            ):
                if not any(r.startswith("duplicate:") for r in reasons):
                    reasons.append("duplicate: %s %s already approved today" % (side, sym))
                break

    verdict = "BLOCK" if reasons else "PASS"
    return {
        "verdict": verdict,
        "reasons": reasons,
        "warnings": warnings,
        "symbol": sym,
        "side": side,
        "exchange": exchange,
        "segment": "CASH_EQUITY",
        "quantity": qty,
        "entry": entry,
        "stop_loss": stop,
        "target": target,
        "planned_risk_inr": planned_risk_inr,
        "order_value_inr": order_value_inr,
        "risk_reward_ratio": rr_ratio,
        "candle_timestamp": candle_ts,
        "checked_at_ist": ist_iso(now),
        "date_ist": today_ist,
        "paper": True,
        "live_enabled": False,
        "safety_note": RISK_DISCLAIMER,
    }


def _block_result(sym, side, now, reasons, warnings):
    return {
        "verdict": "BLOCK",
        "reasons": list(reasons),
        "warnings": list(warnings),
        "symbol": sym,
        "side": side,
        "exchange": "NSE",
        "segment": "CASH_EQUITY",
        "quantity": 0,
        "entry": None,
        "stop_loss": None,
        "target": None,
        "planned_risk_inr": 0.0,
        "order_value_inr": 0.0,
        "risk_reward_ratio": None,
        "candle_timestamp": None,
        "checked_at_ist": ist_iso(now),
        "date_ist": ist_date_str(now),
        "paper": True,
        "live_enabled": False,
        "safety_note": RISK_DISCLAIMER,
    }
