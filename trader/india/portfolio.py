"""Atomic, file-locked virtual INR portfolio and immutable trade ledger."""

import copy
import fcntl
import json
import math
import os
import tempfile
from pathlib import Path

from trader.india.calendar_nse import ensure_utc, ist_date_str, ist_iso, utc_now
from trader.india.costs import apply_slippage, estimate_trade_charges, normalize_cost_model


class PortfolioError(Exception):
    """Raised when portfolio validation, accounting, or persistence fails."""


def atomic_write_json(path, data):
    """Atomically write JSON to path using temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=target.name + ".",
            suffix=".tmp",
            dir=str(target.parent),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, str(target))
        temp_name = None
    except (OSError, TypeError, ValueError) as exc:
        raise PortfolioError("Failed to atomically write %s: %s" % (target, exc)) from exc
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def read_json_safe(path, default=None):
    """Read JSON from path; raise PortfolioError if corrupted."""
    target = Path(path)
    if not target.exists():
        return copy.deepcopy(default)
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PortfolioError("Corrupted JSON at %s: %s" % (target, exc)) from exc


def with_file_lock(path, fn):
    """Serialize read-modify-write operations on `path` using fcntl.flock."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def default_portfolio(initial_capital=50000.0):
    cap = round(float(initial_capital), 2)
    return {
        "currency": "INR",
        "exchange": "NSE",
        "paper": True,
        "live_enabled": False,
        "initial_capital": cap,
        "cash": cap,
        "gross_realized_pnl": 0.0,
        "realized_pnl": 0.0,
        "total_slippage_inr": 0.0,
        "total_charges_inr": 0.0,
        "net_realized_pnl": 0.0,
        "positions": [],
        "dp_charged_keys": [],
        "daily_risk": {},
        "trade_history": [],
    }


def _normalize_lots(pos, sym, qty_int, avg_price):
    raw_lots = pos.get("lots")
    opened_day = str(pos.get("opened_at") or "")[:10]
    if not isinstance(raw_lots, list) or not raw_lots:
        return [
            {
                "trade_id": pos.get("trade_id") or ("%s-LOT-1" % sym),
                "date_ist": opened_day,
                "qty": qty_int,
                "orig_qty": qty_int,
                "price": round(avg_price, 4),
                "signal_price": round(avg_price, 4),
                "buy_charges_inr": 0.0,
                "intraday_reclassified_qty": 0,
                "intraday_buy_charges_applied": 0.0,
            }
        ]
    out = []
    for lot in raw_lots:
        if not isinstance(lot, dict):
            continue
        lq = int(round(float(lot.get("qty", 0))))
        if lq <= 0:
            continue
        lp = float(lot.get("price", avg_price))
        sp = float(lot.get("signal_price", lp))
        oq = int(round(float(lot.get("orig_qty", lq))))
        out.append({
            "trade_id": str(lot.get("trade_id") or ""),
            "date_ist": str(lot.get("date_ist") or opened_day),
            "qty": lq,
            "orig_qty": max(oq, lq),
            "price": round(lp, 4),
            "signal_price": round(sp, 4),
            "buy_charges_inr": round(float(lot.get("buy_charges_inr", 0.0)), 2),
            "intraday_reclassified_qty": int(round(float(lot.get("intraday_reclassified_qty", 0)))),
            "intraday_buy_charges_applied": round(float(lot.get("intraday_buy_charges_applied", 0.0)), 2),
        })
    return out


def normalize_portfolio(doc, initial_capital=50000.0):
    """Validate and normalize portfolio schema without dropping existing history."""
    if doc is None:
        return default_portfolio(initial_capital)
    if not isinstance(doc, dict):
        raise PortfolioError("Portfolio must be a JSON object")

    cap = float(doc.get("initial_capital", initial_capital))
    cash = doc.get("cash")
    if isinstance(cash, bool) or not isinstance(cash, (int, float)) or not math.isfinite(float(cash)):
        raise PortfolioError("Portfolio 'cash' must be a finite number")

    positions = doc.get("positions")
    if positions is None:
        positions = []
    if not isinstance(positions, list):
        raise PortfolioError("Portfolio 'positions' must be a list")

    norm_positions = []
    for pos in positions:
        if not isinstance(pos, dict):
            raise PortfolioError("Each portfolio position must be an object")
        sym = str(pos.get("symbol") or pos.get("ticker") or "").strip().upper()
        qty = pos.get("qty", pos.get("shares", 0))
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or not math.isfinite(float(qty)):
            raise PortfolioError("Invalid quantity in position %s" % sym)
        qty_int = int(round(float(qty)))
        if abs(float(qty) - qty_int) > 1e-6 or qty_int < 0:
            raise PortfolioError("NSE equity position qty must be a non-negative integer for %s" % sym)
        if qty_int == 0:
            continue
        avg_price = float(pos.get("avg_entry_price", pos.get("avg_price", 0.0)))
        if not math.isfinite(avg_price) or avg_price <= 0:
            raise PortfolioError("Invalid avg_entry_price for %s" % sym)
        lots = _normalize_lots(pos, sym, qty_int, avg_price)
        norm_positions.append({
            "symbol": sym,
            "exchange": str(pos.get("exchange") or "NSE").upper(),
            "qty": qty_int,
            "avg_entry_price": round(avg_price, 4),
            "total_cost": round(qty_int * avg_price, 2),
            "stop_loss": pos.get("stop_loss"),
            "target": pos.get("target"),
            "opened_at": pos.get("opened_at"),
            "lots": lots,
            "paper": True,
        })

    history = doc.get("trade_history")
    if history is None:
        history = []
    if not isinstance(history, list):
        raise PortfolioError("Portfolio 'trade_history' must be a list")

    daily_risk = doc.get("daily_risk")
    if daily_risk is None:
        daily_risk = {}
    if not isinstance(daily_risk, dict):
        raise PortfolioError("Portfolio 'daily_risk' must be an object")

    dp_keys = doc.get("dp_charged_keys")
    if not isinstance(dp_keys, list):
        dp_keys = []

    realized = float(doc.get("realized_pnl", 0.0))
    total_slippage = float(doc.get("total_slippage_inr", 0.0))
    gross_realized = float(doc.get("gross_realized_pnl", realized + total_slippage))
    total_charges = float(doc.get("total_charges_inr", 0.0))
    net_realized = float(doc.get("net_realized_pnl", realized - total_charges))
    return {
        "currency": "INR",
        "exchange": "NSE",
        "paper": True,
        "live_enabled": False,
        "initial_capital": round(cap, 2),
        "cash": round(float(cash), 2),
        "gross_realized_pnl": round(gross_realized, 2),
        "realized_pnl": round(realized, 2),
        "total_slippage_inr": round(total_slippage, 2),
        "total_charges_inr": round(total_charges, 2),
        "net_realized_pnl": round(net_realized, 2),
        "positions": norm_positions,
        "dp_charged_keys": [str(k) for k in dp_keys],
        "daily_risk": {str(k): round(float(v), 2) for k, v in daily_risk.items()},
        "trade_history": list(history),
    }


def load_portfolio(path, initial_capital=50000.0):
    """Load and normalize portfolio.json (creating default in-memory if missing)."""
    raw = read_json_safe(path, default=None)
    return normalize_portfolio(raw, initial_capital=initial_capital)


def get_position(portfolio, symbol):
    sym = str(symbol).strip().upper()
    for pos in portfolio.get("positions", []):
        if str(pos.get("symbol", "")).upper() == sym:
            return pos
    return None


def apply_paper_trade(
    portfolio_path,
    *,
    approval_id,
    symbol,
    side,
    qty,
    price,
    stop_loss=None,
    target=None,
    planned_risk_inr=0.0,
    candle_timestamp=None,
    now_utc=None,
    initial_capital=50000.0,
    cost_model=None
):
    """Atomically apply one approved PAPER trade to portfolio.json and immutable trade_history."""
    sym = str(symbol).strip().upper()
    side_norm = str(side).strip().upper()
    if side_norm not in ("BUY", "SELL"):
        raise PortfolioError("Invalid side %r; expected BUY or SELL" % side)
    if isinstance(qty, bool) or not isinstance(qty, (int, float)):
        raise PortfolioError("Quantity must be numeric")
    qty_int = int(round(float(qty)))
    if abs(float(qty) - qty_int) > 1e-9 or qty_int <= 0:
        raise PortfolioError("NSE equity quantity must be a positive whole integer, got %r" % qty)
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(float(price)) or float(price) <= 0:
        raise PortfolioError("Execution price must be positive and finite, got %r" % price)

    cm = normalize_cost_model(cost_model)
    base_px = round(float(price), 4)
    px = apply_slippage(base_px, side_norm, cm["slippage_bps"]) if cm["enabled"] else base_px
    slippage_inr = round(abs(px - base_px) * qty_int, 2)
    risk_val = round(float(planned_risk_inr or 0.0), 2)
    ts_utc = ensure_utc(now_utc) if now_utc is not None else utc_now()
    ts_ist = ist_iso(ts_utc)
    day_ist = ist_date_str(ts_utc)

    def _update():
        pf = load_portfolio(portfolio_path, initial_capital=initial_capital)

        # Protect against re-applying the same approval_id to portfolio
        if any(rec.get("approval_id") == approval_id for rec in pf["trade_history"]):
            raise PortfolioError("Approval ID %s already applied to portfolio history" % approval_id)

        gross_value = round(qty_int * px, 2)
        pos = get_position(pf, sym)
        trade_id = "PAPER-%s-%04d" % (day_ist.replace("-", ""), len(pf["trade_history"]) + 1)

        gross_pnl_trade = 0.0
        realized_for_trade = 0.0
        charges_inr = 0.0
        charges_breakdown = None

        if side_norm == "BUY":
            # Provisionally charge delivery rates on open BUY; reconciled if sold same-day
            charges = estimate_trade_charges("BUY", gross_value, cm, trade_mode="DELIVERY", apply_dp=False)
            charges_inr = charges["total_charges_inr"]
            charges_breakdown = dict(charges)
            charges_breakdown["trade_classification"] = "PROVISIONAL_DELIVERY"
            charges_breakdown["slippage_inr"] = slippage_inr

            total_outflow = round(gross_value + charges_inr, 2)
            if pf["cash"] + 1e-6 < total_outflow:
                raise PortfolioError(
                    "Insufficient cash: BUY %d %s @ %.2f (+charges INR %.2f) requires INR %.2f, available INR %.2f"
                    % (qty_int, sym, px, charges_inr, total_outflow, pf["cash"])
                )
            pf["cash"] = round(pf["cash"] - total_outflow, 2)
            pf["total_slippage_inr"] = round(pf.get("total_slippage_inr", 0.0) + slippage_inr, 2)

            new_lot = {
                "trade_id": trade_id,
                "date_ist": day_ist,
                "qty": qty_int,
                "orig_qty": qty_int,
                "price": px,
                "signal_price": base_px,
                "buy_charges_inr": charges_inr,
                "intraday_reclassified_qty": 0,
                "intraday_buy_charges_applied": 0.0,
            }
            if pos is None:
                pf["positions"].append({
                    "symbol": sym,
                    "exchange": "NSE",
                    "qty": qty_int,
                    "avg_entry_price": px,
                    "total_cost": gross_value,
                    "stop_loss": stop_loss,
                    "target": target,
                    "opened_at": ts_ist,
                    "lots": [new_lot],
                    "paper": True,
                })
            else:
                new_qty = pos["qty"] + qty_int
                new_cost = round(pos["total_cost"] + gross_value, 2)
                pos["qty"] = new_qty
                pos["total_cost"] = new_cost
                pos["avg_entry_price"] = round(new_cost / float(new_qty), 4)
                pos.setdefault("lots", []).append(new_lot)
                if stop_loss is not None:
                    pos["stop_loss"] = stop_loss
                if target is not None:
                    pos["target"] = target

            if risk_val > 0:
                pf["daily_risk"][day_ist] = round(pf["daily_risk"].get(day_ist, 0.0) + risk_val, 2)

        else:  # SELL (close/reduce existing long only, FIFO lot relief)
            if pos is None or pos["qty"] < qty_int:
                held = pos["qty"] if pos else 0
                raise PortfolioError(
                    "Cannot SELL %d %s (held %d); short selling is permanently disabled"
                    % (qty_int, sym, held)
                )

            left = qty_int
            intraday_qty = 0
            delivery_qty = 0
            buy_reclass_adj = 0.0
            fill_pnl_sum = 0.0
            signal_pnl_sum = 0.0

            for lot in pos.get("lots", []):
                if left <= 0:
                    break
                avail = int(lot.get("qty", 0))
                if avail <= 0:
                    continue
                take = min(left, avail)
                lot_px = float(lot.get("price", pos["avg_entry_price"]))
                lot_sig_px = float(lot.get("signal_price", lot_px))
                fill_pnl_sum += (px - lot_px) * take
                signal_pnl_sum += (base_px - lot_sig_px) * take
                lot["qty"] = avail - take
                left -= take

                if str(lot.get("date_ist") or "") == day_ist:
                    intraday_qty += take
                    if cm["enabled"] and isinstance(cm.get("intraday"), dict):
                        # Reclassify `take` shares from provisional delivery BUY to INTRADAY BUY
                        orig_q = max(int(lot.get("orig_qty", avail)), 1)
                        prov_portion = round(float(lot.get("buy_charges_inr", 0.0)) * (take / float(orig_q)), 2)

                        cum_intra_q = int(lot.get("intraday_reclassified_qty", 0)) + take
                        cum_intra_turnover = round(cum_intra_q * lot_px, 2)
                        cum_intra_chg = estimate_trade_charges(
                            "BUY", cum_intra_turnover, cm, trade_mode="INTRADAY", apply_dp=False
                        )["total_charges_inr"]
                        prev_applied = float(lot.get("intraday_buy_charges_applied", 0.0))
                        inc_intra_chg = round(cum_intra_chg - prev_applied, 2)

                        lot["intraday_reclassified_qty"] = cum_intra_q
                        lot["intraday_buy_charges_applied"] = round(cum_intra_chg, 2)
                        buy_reclass_adj = round(buy_reclass_adj + (inc_intra_chg - prov_portion), 2)
                else:
                    delivery_qty += take

            pos["lots"] = [l for l in pos.get("lots", []) if int(l.get("qty", 0)) > 0]
            remaining = pos["qty"] - qty_int
            if remaining == 0:
                pf["positions"] = [p for p in pf["positions"] if p["symbol"] != sym]
            else:
                pos["qty"] = remaining
                rem_cost = sum(int(l["qty"]) * float(l["price"]) for l in pos["lots"])
                pos["total_cost"] = round(rem_cost, 2)
                pos["avg_entry_price"] = round(rem_cost / float(remaining), 4)

            realized_for_trade = round(fill_pnl_sum, 2)
            gross_pnl_trade = round(signal_pnl_sum, 2)

            sell_intra_chg = None
            sell_deliv_chg = None
            dp_key = "%s:%s" % (sym, day_ist)
            dp_applied_now = False

            if intraday_qty > 0:
                sell_intra_chg = estimate_trade_charges(
                    "SELL", round(intraday_qty * px, 2), cm, trade_mode="INTRADAY", apply_dp=False
                )
            if delivery_qty > 0:
                need_dp = dp_key not in pf.get("dp_charged_keys", [])
                sell_deliv_chg = estimate_trade_charges(
                    "SELL", round(delivery_qty * px, 2), cm, trade_mode="DELIVERY", apply_dp=need_dp
                )
                if sell_deliv_chg["dp_charge_inr"] > 0:
                    pf.setdefault("dp_charged_keys", []).append(dp_key)
                    dp_applied_now = True

            sell_order_charges = round(
                (sell_intra_chg["total_charges_inr"] if sell_intra_chg else 0.0)
                + (sell_deliv_chg["total_charges_inr"] if sell_deliv_chg else 0.0),
                2,
            )
            charges_inr = round(sell_order_charges + buy_reclass_adj, 2)

            if intraday_qty > 0 and delivery_qty > 0:
                classification = "MIXED"
            elif intraday_qty > 0:
                classification = "INTRADAY"
            else:
                classification = "DELIVERY"

            if cm["enabled"]:
                charges_breakdown = {
                    "enabled": True,
                    "trade_classification": classification,
                    "intraday_qty": intraday_qty,
                    "delivery_qty": delivery_qty,
                    "brokerage_inr": round(
                        (sell_intra_chg["brokerage_inr"] if sell_intra_chg else 0.0)
                        + (sell_deliv_chg["brokerage_inr"] if sell_deliv_chg else 0.0),
                        2,
                    ),
                    "stt_inr": round(
                        (sell_intra_chg["stt_inr"] if sell_intra_chg else 0.0)
                        + (sell_deliv_chg["stt_inr"] if sell_deliv_chg else 0.0),
                        2,
                    ),
                    "exchange_tx_inr": round(
                        (sell_intra_chg["exchange_tx_inr"] if sell_intra_chg else 0.0)
                        + (sell_deliv_chg["exchange_tx_inr"] if sell_deliv_chg else 0.0),
                        2,
                    ),
                    "sebi_inr": round(
                        (sell_intra_chg["sebi_inr"] if sell_intra_chg else 0.0)
                        + (sell_deliv_chg["sebi_inr"] if sell_deliv_chg else 0.0),
                        2,
                    ),
                    "stamp_duty_inr": 0.0,
                    "gst_inr": round(
                        (sell_intra_chg["gst_inr"] if sell_intra_chg else 0.0)
                        + (sell_deliv_chg["gst_inr"] if sell_deliv_chg else 0.0),
                        2,
                    ),
                    "dp_charge_inr": round(sell_deliv_chg["dp_charge_inr"] if sell_deliv_chg else 0.0, 2),
                    "dp_charged_today_for_scrip": dp_applied_now,
                    "sell_charges_inr": sell_order_charges,
                    "buy_reclassification_adjustment_inr": buy_reclass_adj,
                    "total_charges_inr": charges_inr,
                    "slippage_inr": slippage_inr,
                }
            else:
                charges_breakdown = {
                    "enabled": False,
                    "trade_classification": classification,
                    "slippage_inr": slippage_inr,
                    "total_charges_inr": 0.0,
                }

            pf["gross_realized_pnl"] = round(pf.get("gross_realized_pnl", 0.0) + gross_pnl_trade, 2)
            pf["realized_pnl"] = round(pf["realized_pnl"] + realized_for_trade, 2)
            pf["total_slippage_inr"] = round(pf.get("total_slippage_inr", 0.0) + slippage_inr, 2)
            pf["cash"] = round(pf["cash"] + gross_value - charges_inr, 2)

        pf["total_charges_inr"] = round(pf.get("total_charges_inr", 0.0) + charges_inr, 2)
        pf["net_realized_pnl"] = round(pf["realized_pnl"] - pf["total_charges_inr"], 2)

        trade_record = {
            "trade_id": trade_id,
            "approval_id": approval_id,
            "symbol": sym,
            "exchange": "NSE",
            "side": side_norm,
            "qty": qty_int,
            "signal_price": base_px,
            "price": px,
            "gross_value": gross_value,
            "slippage_inr": slippage_inr,
            "charges_inr": charges_inr,
            "charges_breakdown": charges_breakdown,
            "costs_modeled": bool(cm["enabled"]),
            "gross_realized_pnl": gross_pnl_trade,
            "realized_pnl": realized_for_trade,
            "net_realized_pnl_delta": round(realized_for_trade - charges_inr, 2),
            "stop_loss": stop_loss,
            "target": target,
            "planned_risk_inr": risk_val,
            "candle_timestamp": candle_timestamp,
            "timestamp_ist": ts_ist,
            "date_ist": day_ist,
            "status": "PAPER / SIMULATED",
            "paper": True,
            "live": False,
        }
        # Append-only immutable history
        pf["trade_history"].append(trade_record)
        atomic_write_json(portfolio_path, pf)
        return pf, trade_record

    return with_file_lock(portfolio_path, _update)


def portfolio_summary(portfolio, latest_prices=None, today_ist=None, max_daily_risk_inr=500.0):
    """Compute live unrealized P&L, exposure, equity, and daily risk utilization."""
    prices = {str(k).upper(): float(v) for k, v in (latest_prices or {}).items() if v is not None and v > 0}
    day = today_ist or ist_date_str(utc_now())

    enriched_positions = []
    exposure = 0.0
    unrealized_total = 0.0
    for pos in portfolio.get("positions", []):
        sym = pos["symbol"]
        qty = pos["qty"]
        avg_px = pos["avg_entry_price"]
        mark = prices.get(sym, avg_px)
        mkt_val = round(qty * mark, 2)
        unrl = round((mark - avg_px) * qty, 2)
        exposure = round(exposure + mkt_val, 2)
        unrealized_total = round(unrealized_total + unrl, 2)
        row = dict(pos)
        row["mark_price"] = round(mark, 4)
        row["market_value"] = mkt_val
        row["unrealized_pnl"] = unrl
        enriched_positions.append(row)

    cash = round(float(portfolio.get("cash", 0.0)), 2)
    realized = round(float(portfolio.get("realized_pnl", 0.0)), 2)
    total_slippage = round(float(portfolio.get("total_slippage_inr", 0.0)), 2)
    gross_realized = round(float(portfolio.get("gross_realized_pnl", realized + total_slippage)), 2)
    total_charges = round(float(portfolio.get("total_charges_inr", 0.0)), 2)
    net_realized = round(realized - total_charges, 2)
    initial = round(float(portfolio.get("initial_capital", 50000.0)), 2)
    equity = round(cash + exposure, 2)
    daily_used = round(float((portfolio.get("daily_risk") or {}).get(day, 0.0)), 2)
    daily_limit = round(float(max_daily_risk_inr), 2)
    history = portfolio.get("trade_history", [])
    costs_modeled = any(bool(t.get("costs_modeled")) for t in history)

    return {
        "currency": "INR",
        "exchange": "NSE",
        "paper": True,
        "date_ist": day,
        "initial_capital": initial,
        "cash": cash,
        "current_exposure": exposure,
        "total_equity": equity,
        "gross_realized_pnl": gross_realized,
        "realized_pnl": realized,
        "total_slippage_inr": total_slippage,
        "total_charges_inr": total_charges,
        "net_realized_pnl": net_realized,
        "unrealized_pnl": unrealized_total,
        "net_pnl": round(net_realized + unrealized_total, 2),
        "costs_modeled": costs_modeled,
        "daily_risk_used_inr": daily_used,
        "daily_risk_limit_inr": daily_limit,
        "daily_risk_remaining_inr": round(max(daily_limit - daily_used, 0.0), 2),
        "open_positions_count": len(enriched_positions),
        "positions": enriched_positions,
        "trade_count": len(history),
    }
