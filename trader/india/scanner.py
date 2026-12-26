"""Automated hourly NSE scanner, state persistence, and crash-safe scheduler."""

import datetime
import json
import os
import signal
import time
from pathlib import Path

from trader.india.ai_reviewer import review_signal
from trader.india.analyst import analyze_symbol
from trader.india.approval import create_ticket, prompt_for_tickets
from trader.india.notifier import broadcast_notice, dispatch_ticket_notifications, format_open_positions_update
from trader.india.telegram_bot import _load_tg_state, is_scanner_paused, poll_once as tg_poll_once
from trader.india.calendar_nse import (
    NSE_CLOSE,
    NSE_OPEN,
    current_due_scan_slot,
    ensure_utc,
    is_market_open,
    is_trading_day,
    ist_date_str,
    ist_iso,
    next_market_open_ist,
    next_scan_time_ist,
    to_ist,
    utc_now,
)
from trader.india.config import IndiaPaths, assert_paper_only, load_config
from trader.india.market_data import YahooIndiaProvider
from trader.india.portfolio import (
    atomic_write_json,
    load_portfolio,
    portfolio_summary,
    read_json_safe,
    with_file_lock,
)
from trader.india.risk import validate_trade


class ScannerError(Exception):
    """Raised when scanner startup, state, or shutdown fails."""


def _append_log(paths, level, message, now_utc=None):
    paths.ensure_state_dir()
    ts = ist_iso(ensure_utc(now_utc) if now_utc is not None else utc_now())
    line = "%s [%s] %s\n" % (ts, level.upper(), message)
    try:
        with open(paths.log_path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _load_scans_state(paths):
    doc = read_json_safe(paths.scans_path, default={"scans": [], "processed_slots": [], "latest_prices": {}})
    if not isinstance(doc, dict):
        return {"scans": [], "processed_slots": [], "latest_prices": {}}
    doc.setdefault("scans", [])
    doc.setdefault("processed_slots", [])
    doc.setdefault("latest_prices", {})
    return doc


def _load_signals_state(paths):
    doc = read_json_safe(
        paths.signals_path,
        default={"signals": [], "tickets": [], "emitted_keys": []},
    )
    if not isinstance(doc, dict):
        return {"signals": [], "tickets": [], "emitted_keys": []}
    doc.setdefault("signals", [])
    doc.setdefault("tickets", [])
    doc.setdefault("emitted_keys", [])
    return doc


def _load_decisions_state(paths):
    doc = read_json_safe(paths.decisions_path, default={"decisions": []})
    if not isinstance(doc, dict):
        return {"decisions": []}
    doc.setdefault("decisions", [])
    return doc


def _signal_dedupe_key(sig):
    return "%s|%s|%s" % (sig.get("symbol", ""), sig.get("action", ""), sig.get("candle_timestamp", ""))


def scan_once(
    paths,
    provider=None,
    *,
    cfg=None,
    now_utc=None,
    slot_label=None,
    manual=False,
    allow_closed=False,
    notify=False,
    ai_urlopen_fn=None,
    notify_urlopen_fn=None,
    smtp_cls=None
):
    """Execute one complete watchlist scan across RELIANCE, TCS, INFY, HDFCBANK.

    - Evaluates completed 1-hour candles only.
    - Never scans on weekends or NSE holidays unless `allow_closed=True` (for manual inspection).
    - Deduplicates scheduled hourly slots and duplicate signals.
    - Persists scan log, signals, risk verdicts, and pending approval tickets.
    """
    paths.ensure_state_dir()
    loaded_cfg = cfg if cfg is not None else load_config(paths.config_path)
    assert_paper_only(loaded_cfg)

    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    ist_dt = to_ist(now)
    today_ist = ist_dt.date().isoformat()
    extra_holidays = loaded_cfg.get("extra_holidays")
    prov = provider or YahooIndiaProvider()

    trading_ok, day_why = is_trading_day(ist_dt.date(), extra_holidays=extra_holidays)
    market_open, market_why = is_market_open(now, extra_holidays=extra_holidays)

    if not trading_ok and not allow_closed:
        scan_record = {
            "scan_id": "SCAN-%s" % ist_dt.strftime("%Y%m%d-%H%M%S"),
            "date_ist": today_ist,
            "timestamp_ist": ist_iso(now),
            "slot_ist": slot_label,
            "manual": bool(manual),
            "status": "SKIPPED_CLOSED",
            "reason": day_why,
            "signals": [],
            "tickets_created": [],
            "errors": [],
        }
        def _save_skip():
            st = _load_scans_state(paths)
            st["scans"].append(scan_record)
            atomic_write_json(paths.scans_path, st)
        with_file_lock(paths.scans_path, _save_skip)
        _append_log(paths, "INFO", "Scan skipped (%s): %s" % (today_ist, day_why), now_utc=now)
        return scan_record

    if not market_open and not allow_closed:
        scan_record = {
            "scan_id": "SCAN-%s" % ist_dt.strftime("%Y%m%d-%H%M%S"),
            "date_ist": today_ist,
            "timestamp_ist": ist_iso(now),
            "slot_ist": slot_label,
            "manual": bool(manual),
            "status": "SKIPPED_SESSION_CLOSED",
            "reason": market_why,
            "signals": [],
            "tickets_created": [],
            "errors": [],
        }
        def _save_closed():
            st = _load_scans_state(paths)
            st["scans"].append(scan_record)
            atomic_write_json(paths.scans_path, st)
        with_file_lock(paths.scans_path, _save_closed)
        _append_log(paths, "INFO", "Scan skipped (outside NSE hours): %s" % market_why, now_utc=now)
        return scan_record

    # Duplicate slot guard for scheduled scans
    if slot_label and not manual:
        scans_state = _load_scans_state(paths)
        if slot_label in scans_state["processed_slots"]:
            return {
                "scan_id": "SKIP-DUP-%s" % slot_label.replace(" ", "_").replace(":", ""),
                "date_ist": today_ist,
                "timestamp_ist": ist_iso(now),
                "slot_ist": slot_label,
                "manual": False,
                "status": "DUPLICATE_SLOT_SKIPPED",
                "reason": "Hourly slot %s already scanned" % slot_label,
                "signals": [],
                "tickets_created": [],
                "errors": [],
            }

    portfolio = load_portfolio(paths.portfolio_path, initial_capital=loaded_cfg["virtual_capital"])
    decisions_state = _load_decisions_state(paths)
    signals_state = _load_signals_state(paths)
    emitted_keys = set(signals_state.get("emitted_keys", []))

    watchlist = loaded_cfg["watchlist"]
    signals = []
    risk_results = []
    new_tickets = []
    errors = []
    latest_prices = {}

    pause_secs = float(getattr(prov, "pause", 0.0) or 0.0)
    for idx, sym in enumerate(watchlist):
        if idx > 0 and pause_secs > 0:
            sleep_fn = getattr(prov, "sleep_fn", time.sleep)
            sleep_fn(pause_secs)
        series = prov.fetch_hourly_candles(
            sym, lookback_days=30, now_utc=now, extra_holidays=extra_holidays
        )
        if not series.get("ok"):
            errors.append({"symbol": sym, "error": series.get("error") or "Provider failure"})
        else:
            candles = series.get("candles") or []
            if series.get("market_price"):
                latest_prices[sym] = float(series["market_price"])
            elif candles:
                latest_prices[sym] = float(candles[-1]["close"])

        sig = analyze_symbol(
            series, loaded_cfg, portfolio, decisions_state=decisions_state, now_utc=now
        )
        sig["scan_timestamp_ist"] = ist_iso(now)
        sig["date_ist"] = today_ist
        sig["slot_ist"] = slot_label
        signals.append(sig)

        if sig["action"] in ("BUY", "SELL"):
            proposal = {
                "symbol": sig["symbol"],
                "exchange": "NSE",
                "segment": "CASH_EQUITY",
                "side": sig["action"],
                "quantity": sig["quantity"],
                "entry": sig["entry"],
                "stop_loss": sig["stop_loss"],
                "target": sig["target"],
                "candle_timestamp": sig["candle_timestamp"],
                "candle_count": sig["candle_count"],
                "data_freshness": sig["data_freshness"],
            }
            verdict = validate_trade(
                proposal, loaded_cfg, portfolio,
                decisions_state=decisions_state,
                now_utc=now,
                candle_count=sig["candle_count"],
            )
            risk_results.append(verdict)
            sig["risk_status"] = verdict["verdict"]
            sig["risk_reasons"] = verdict["reasons"]

            if verdict["verdict"] == "PASS":
                dedupe_key = _signal_dedupe_key(sig)
                if dedupe_key not in emitted_keys:
                    ticket = create_ticket(sig, now_utc=now)
                    # Optional read-only AI advisory review (never mutates ticket price/qty/risk)
                    ticket["ai_review"] = review_signal(sig, loaded_cfg, urlopen_fn=ai_urlopen_fn)
                    # Ensure not already in tickets list
                    if not any(t.get("approval_id") == ticket["approval_id"] for t in signals_state["tickets"]):
                        new_tickets.append(ticket)
                        emitted_keys.add(dedupe_key)
                    sig["ticket_status"] = "PENDING_APPROVAL"
                    sig["approval_id"] = ticket["approval_id"]
                else:
                    sig["ticket_status"] = "DUPLICATE_SIGNAL_SKIPPED"
        else:
            sig["ticket_status"] = "NONE"

    scan_status = "OK" if not errors else ("PARTIAL_OUTAGE" if len(errors) < len(watchlist) else "PROVIDER_OUTAGE")
    scan_record = {
        "scan_id": "SCAN-%s" % ist_dt.strftime("%Y%m%d-%H%M%S"),
        "date_ist": today_ist,
        "timestamp_ist": ist_iso(now),
        "slot_ist": slot_label,
        "manual": bool(manual),
        "market_open": market_open,
        "status": scan_status,
        "provider": getattr(prov, "name", "unknown"),
        "symbols_scanned": list(watchlist),
        "signals": signals,
        "tickets_created": [t["approval_id"] for t in new_tickets],
        "errors": errors,
        "paper": True,
    }

    # Persist scans.json, signals.json, risk.json atomically under locks
    def _save_scan():
        st = _load_scans_state(paths)
        st["scans"].append(scan_record)
        if slot_label and slot_label not in st["processed_slots"]:
            st["processed_slots"].append(slot_label)
        st["latest_prices"].update(latest_prices)
        atomic_write_json(paths.scans_path, st)

    with_file_lock(paths.scans_path, _save_scan)

    def _save_signals():
        st = _load_signals_state(paths)
        for s in signals:
            st["signals"].append(s)
        for t in new_tickets:
            st["tickets"].append(t)
        st["emitted_keys"] = sorted(emitted_keys)
        atomic_write_json(paths.signals_path, st)

    with_file_lock(paths.signals_path, _save_signals)

    atomic_write_json(paths.risk_path, {
        "date_ist": today_ist,
        "checked_at_ist": ist_iso(now),
        "paper": True,
        "results": risk_results,
    })

    _append_log(
        paths,
        "INFO" if not errors else "WARN",
        "Scan %s (%s): %d symbols, %d new ticket(s), %d provider error(s)"
        % (scan_record["scan_id"], scan_status, len(watchlist), len(new_tickets), len(errors)),
        now_utc=now,
    )

    if notify:
        log_cb = lambda lvl, msg: _append_log(paths, lvl, msg, now_utc=now)
        for ticket in new_tickets:
            dispatch_ticket_notifications(
                ticket, paths, loaded_cfg,
                urlopen_fn=notify_urlopen_fn, smtp_cls=smtp_cls, log_fn=log_cb,
            )
        if portfolio.get("positions") and (loaded_cfg.get("notifications") or {}).get("position_updates_notify", True):
            pos_txt = format_open_positions_update(portfolio, latest_prices, signals, now_utc=now)
            pos_key = "%s|%s" % (today_ist, slot_label or scan_record["scan_id"])
            if pos_txt and _claim_notice_key(paths, "position_notice_slots", pos_key):
                broadcast_notice(
                    "[POSITION UPDATE] NSE Open Paper Positions (%s)" % today_ist,
                    pos_txt,
                    loaded_cfg,
                    urlopen_fn=notify_urlopen_fn,
                    smtp_cls=smtp_cls,
                    send_email=False,
                    log_fn=log_cb,
                )
        if scan_status == "PROVIDER_OUTAGE" and (loaded_cfg.get("notifications") or {}).get("outage_notify", True):
            outage_key = "%s|%s" % (today_ist, slot_label or scan_record["scan_id"])
            if _claim_notice_key(paths, "notified_outages", outage_key):
                err_lines = "\n".join("- %s: %s" % (e["symbol"], e["error"]) for e in errors)
                broadcast_notice(
                    "[OUTAGE] NSE Market Data Provider Unavailable (%s)" % today_ist,
                    "Scan %s failed for all watchlist symbols.\n%s" % (scan_record["scan_id"], err_lines),
                    loaded_cfg,
                    urlopen_fn=notify_urlopen_fn,
                    smtp_cls=smtp_cls,
                    log_fn=log_cb,
                )

    return scan_record


def _claim_notice_key(paths, field, key):
    """Idempotently claim a lifecycle notification key so restarts never duplicate notices."""
    claimed = [False]

    def _update():
        st = _load_tg_state(paths)
        items = st.setdefault(field, [])
        if key not in items:
            items.append(key)
            if len(items) > 200:
                st[field] = items[-200:]
            atomic_write_json(paths.telegram_state_path, st)
            claimed[0] = True

    with_file_lock(paths.telegram_state_path, _update)
    return claimed[0]


def format_scan_summary(scan_record):
    """Readable terminal summary for a completed scan."""
    lines = [
        "Scan %s | %s | Status: %s | Provider: %s"
        % (
            scan_record.get("scan_id"),
            scan_record.get("timestamp_ist"),
            scan_record.get("status"),
            scan_record.get("provider", "-"),
        )
    ]
    if scan_record.get("reason"):
        lines.append("  Note: %s" % scan_record["reason"])
    signals = scan_record.get("signals") or []
    if signals:
        lines.append(
            "  %-10s %-9s %9s %9s %9s %5s %8s %-7s %-6s %s"
            % ("SYMBOL", "ACTION", "ENTRY", "STOP", "TARGET", "QTY", "RISK", "DATA", "RISK?", "REASON")
        )
        for s in signals:
            entry_s = ("%.2f" % s["entry"]) if s.get("entry") is not None else "-"
            stop_s = ("%.2f" % s["stop_loss"]) if s.get("stop_loss") is not None else "-"
            tgt_s = ("%.2f" % s["target"]) if s.get("target") is not None else "-"
            risk_s = ("%.0f" % s["planned_risk_inr"]) if s.get("planned_risk_inr") else "-"
            fresh_s = (s.get("data_freshness") or {}).get("status", "?")
            lines.append(
                "  %-10s %-9s %9s %9s %9s %5d %8s %-7s %-6s %s"
                % (
                    s["symbol"],
                    s["action"],
                    entry_s,
                    stop_s,
                    tgt_s,
                    s.get("quantity", 0),
                    risk_s,
                    fresh_s,
                    s.get("risk_status", "N/A"),
                    s.get("reason", ""),
                )
            )
    for err in scan_record.get("errors") or []:
        lines.append("  [PROVIDER ERROR] %s: %s" % (err.get("symbol"), err.get("error")))
    return "\n".join(lines)


def format_portfolio_status(paths, cfg=None, now_utc=None):
    """Format virtual portfolio & daily scan status for display."""
    loaded_cfg = cfg if cfg is not None else load_config(paths.config_path)
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    today_ist = ist_date_str(now)
    pf = load_portfolio(paths.portfolio_path, initial_capital=loaded_cfg["virtual_capital"])
    scans_st = _load_scans_state(paths)
    signals_st = _load_signals_state(paths)
    summary = portfolio_summary(
        pf,
        latest_prices=scans_st.get("latest_prices"),
        today_ist=today_ist,
        max_daily_risk_inr=float(loaded_cfg.get("max_daily_risk_inr", 500.0)),
    )

    today_scans = [s for s in scans_st.get("scans", []) if s.get("date_ist") == today_ist]
    pending = [
        t for t in signals_st.get("tickets", [])
        if t.get("status") == "PENDING_APPROVAL" and t.get("date_ist") == today_ist
    ]

    lines = [
        "--- INDIA PAPER PORTFOLIO (NSE CASH EQUITY | INR | SIMULATED ONLY) ---",
        "Date (IST)      : %s" % summary["date_ist"],
        "Initial Capital : INR {:,.2f} | Available Cash: INR {:,.2f}".format(
            summary["initial_capital"], summary["cash"]
        ),
        "Open Exposure   : INR {:,.2f} | Total Equity  : INR {:,.2f}".format(
            summary["current_exposure"], summary["total_equity"]
        ),
        "Gross Realized  : INR {:+,.2f} | Unrealized P&L: INR {:+,.2f}".format(
            summary["gross_realized_pnl"], summary["unrealized_pnl"]
        ),
        "Charges / Slip  : INR {:.2f} / INR {:.2f} | Net Realized: INR {:+,.2f} ({})".format(
            summary["total_charges_inr"],
            summary["total_slippage_inr"],
            summary["net_realized_pnl"],
            "Zerodha NSE costs" if summary["costs_modeled"] else "cost_model ready",
        ),
        "Daily Risk Used : INR %.2f / INR %.2f (Remaining: INR %.2f)"
        % (summary["daily_risk_used_inr"], summary["daily_risk_limit_inr"], summary["daily_risk_remaining_inr"]),
        "Today's Scans   : %d | Pending Tickets: %d | Total Executed Trades: %d"
        % (len(today_scans), len(pending), summary["trade_count"]),
    ]
    if summary["positions"]:
        lines.append("Open Positions:")
        for p in summary["positions"]:
            lines.append(
                "  %-10s qty=%d avg=INR %.2f mark=INR %.2f val=INR %.2f unrl=INR %+.2f (stop=%s target=%s)"
                % (
                    p["symbol"], p["qty"], p["avg_entry_price"], p["mark_price"],
                    p["market_value"], p["unrealized_pnl"],
                    p.get("stop_loss") or "-", p.get("target") or "-",
                )
            )
    else:
        lines.append("Open Positions  : None")
    return "\n".join(lines)


def _pid_is_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _write_status(paths, running, now_utc, *, note="", next_scan_ist=None, pid=None, paused=False):
    paths.ensure_state_dir()
    atomic_write_json(paths.status_path, {
        "running": bool(running),
        "paused": bool(paused),
        "pid": pid,
        "updated_at_ist": ist_iso(now_utc),
        "next_scan_ist": next_scan_ist,
        "note": note,
        "paper": True,
        "live_enabled": False,
    })


def request_stop(paths, out_fn=print):
    """Signal a running India scanner daemon to stop cleanly."""
    paths.ensure_state_dir()
    paths.stop_sentinel_path.write_text("stop\n", encoding="utf-8")
    stopped_pid = None
    if paths.pid_path.exists():
        try:
            pid_txt = paths.pid_path.read_text(encoding="utf-8").strip()
            pid = int(pid_txt)
            if pid != os.getpid() and _pid_is_alive(pid):
                os.kill(pid, signal.SIGTERM)
                stopped_pid = pid
        except (OSError, ValueError):
            pass
    _append_log(paths, "INFO", "Stop requested (pid=%s)" % stopped_pid)
    if stopped_pid:
        out_fn("Sent stop signal to India scanner (PID %d)." % stopped_pid)
    else:
        out_fn("Stop sentinel written; scanner will exit cleanly if running.")
    return 0


def recover_pending_tickets(
    paths,
    *,
    cfg=None,
    now_utc=None,
    notify=False,
    notify_urlopen_fn=None,
    smtp_cls=None
):
    """Load fresh pending tickets from today's IST session and expire stale undecided ones."""
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    today_ist = ist_date_str(now)
    loaded_cfg = cfg if cfg is not None else (load_config(paths.config_path) if paths.config_path.exists() else {})
    max_age_min = float((loaded_cfg or {}).get("max_candle_age_minutes", 90))
    decisions_st = _load_decisions_state(paths)
    decided_ids = {d.get("approval_id") for d in decisions_st.get("decisions", [])}

    pending = []

    def _sync_and_collect():
        signals_st = _load_signals_state(paths)
        changed = False
        for ticket in signals_st.get("tickets", []):
            if ticket.get("status") != "PENDING_APPROVAL":
                continue
            aid = ticket.get("approval_id")
            if aid in decided_ids:
                continue
            if ticket.get("date_ist") != today_ist:
                ticket["status"] = "EXPIRED"
                ticket["decision_note"] = "Expired from prior IST session"
                changed = True
                continue
            candle_ts = ticket.get("candle_timestamp")
            if candle_ts:
                try:
                    c_utc = ensure_utc(datetime.datetime.fromisoformat(str(candle_ts).strip().replace("Z", "+00:00")))
                    age_min = (now - c_utc).total_seconds() / 60.0
                    if age_min > max_age_min:
                        ticket["status"] = "EXPIRED"
                        ticket["decision_note"] = "Expired (candle age %.1f min > %.1f min)" % (age_min, max_age_min)
                        changed = True
                        continue
                except ValueError:
                    pass
            pending.append(ticket)
        if changed and paths.signals_path.exists():
            atomic_write_json(paths.signals_path, signals_st)

    with_file_lock(paths.signals_path, _sync_and_collect)

    if notify and pending:
        log_cb = lambda lvl, msg: _append_log(paths, lvl, msg, now_utc=now)
        for ticket in pending:
            if not ticket.get("notified_telegram") or not ticket.get("notified_email"):
                dispatch_ticket_notifications(
                    ticket, paths, loaded_cfg,
                    urlopen_fn=notify_urlopen_fn, smtp_cls=smtp_cls, log_fn=log_cb,
                )

    return pending


def run_scheduler(
    paths,
    provider=None,
    *,
    cfg=None,
    now_fn=None,
    sleep_fn=None,
    input_fn=input,
    out_fn=print,
    interactive=True,
    wait_for_open=True,
    max_cycles=None,
    install_signals=True,
    cloud=False,
    notify=None,
    ai_urlopen_fn=None,
    notify_urlopen_fn=None,
    smtp_cls=None
):
    """Run the automated hourly India paper-trading scanner loop.

    - Monitors from 09:15 IST on NSE trading days and runs the first scan after
      the 09:15-10:15 candle completes (10:15 IST + scan_grace_seconds).
    - Repeats hourly after completed 1h candles (+ scan_grace_seconds) while NSE is open.
    - In local mode (`cloud=False`), stops cleanly after 15:30 IST or on weekends/holidays.
    - In cloud daemon mode (`cloud=True`), sends Telegram/Email alerts, polls Telegram
      for remote YES/NO approvals, sends EOD summary, and sleeps cleanly until next NSE open.
    - Supports safe PID lock, stop sentinel, SIGINT/SIGTERM, and restart recovery.
    """
    paths.ensure_state_dir()
    loaded_cfg = cfg if cfg is not None else load_config(paths.config_path)
    assert_paper_only(loaded_cfg)

    now_getter = now_fn or utc_now
    sleeper = sleep_fn or time.sleep
    prov = provider or YahooIndiaProvider()
    extra_holidays = loaded_cfg.get("extra_holidays")
    notify_on = bool(cloud) if notify is None else bool(notify)
    grace_secs = max(0.0, float(loaded_cfg.get("scan_grace_seconds", 20)))
    notif_cfg = loaded_cfg.get("notifications") or {}
    poll_interval = float(notif_cfg.get("poll_interval_seconds", 3.0))

    # Prevent duplicate scanner daemons
    if paths.pid_path.exists():
        try:
            old_pid = int(paths.pid_path.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _pid_is_alive(old_pid):
                raise ScannerError(
                    "India scanner is already running (PID %d). Run 'python3 -m trader.india stop' first." % old_pid
                )
        except ValueError:
            pass

    if paths.stop_sentinel_path.exists():
        paths.stop_sentinel_path.unlink()

    stop_flag = {"stop": False}
    prev_sigint = None
    prev_sigterm = None

    def _handle_sig(signum, frame):
        stop_flag["stop"] = True

    if install_signals:
        try:
            prev_sigint = signal.signal(signal.SIGINT, _handle_sig)
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sig)
        except ValueError:
            install_signals = False

    paths.pid_path.write_text(str(os.getpid()), encoding="utf-8")
    _append_log(paths, "INFO", "India scanner started (PID %d, cloud=%s)" % (os.getpid(), cloud), now_utc=now_getter())

    out_fn("=" * 72)
    out_fn("INDIA NSE PAPER TRADING SYSTEM | PAPER / SIMULATED ONLY")
    out_fn("Live trading permanently disabled | Manual YES/NO approval mandatory")
    out_fn(
        "Capital: INR {:,.0f} | Max Risk/Trade: INR {:.0f} ({:.2f}%) | Timeframe: {} | Watchlist: {}".format(
            loaded_cfg["virtual_capital"],
            loaded_cfg["risk_per_trade_inr"],
            loaded_cfg["risk_per_trade_pct"],
            loaded_cfg["timeframe"],
            ", ".join(loaded_cfg["watchlist"]),
        )
    )
    out_fn("=" * 72)
    out_fn(format_portfolio_status(paths, cfg=loaded_cfg, now_utc=now_getter()))

    def _log_cb(lvl, msg):
        _append_log(paths, lvl, msg, now_utc=now_getter())

    def _poll_tg():
        if not notify_on:
            return
        tg_poll_once(
            paths, loaded_cfg,
            timeout=0,
            now_utc=now_getter(),
            urlopen_fn=notify_urlopen_fn,
            smtp_cls=smtp_cls,
            log_fn=_log_cb,
        )

    cycles_done = 0
    started_notice_sent = False
    try:
        # Crash/restart recovery: surface pending tickets (and re-send missed notifications)
        recovered = recover_pending_tickets(
            paths, cfg=loaded_cfg, now_utc=now_getter(),
            notify=notify_on, notify_urlopen_fn=notify_urlopen_fn, smtp_cls=smtp_cls,
        )
        if recovered and interactive and not cloud:
            out_fn("\n[RECOVERY] Found %d pending approval ticket(s) from earlier today:" % len(recovered))
            prompt_for_tickets(
                recovered, paths, cfg=loaded_cfg, now_utc=now_getter(),
                input_fn=input_fn, out_fn=out_fn,
            )

        while not stop_flag["stop"] and not paths.stop_sentinel_path.exists():
            now = ensure_utc(now_getter())
            ist_dt = to_ist(now)
            today_ist = ist_dt.date().isoformat()
            trading_ok, day_why = is_trading_day(ist_dt.date(), extra_holidays=extra_holidays)

            if notify_on:
                _poll_tg()

            if not trading_ok:
                nxt = next_market_open_ist(now, extra_holidays=extra_holidays)
                out_fn(
                    "\nNSE closed today (%s). Next NSE open: %s IST."
                    % (day_why, nxt.strftime("%Y-%m-%d %H:%M"))
                )
                if not cloud or (max_cycles is not None and cycles_done >= max_cycles):
                    _write_status(paths, False, now, note="Weekend/Holiday: %s" % day_why, next_scan_ist=nxt.isoformat())
                    break
                wait_open = max((nxt.astimezone(datetime.timezone.utc) - now).total_seconds(), 60.0)
                _write_status(
                    paths, True, now,
                    note="Cloud idle (%s); waiting for next open" % day_why,
                    next_scan_ist=nxt.isoformat(), pid=os.getpid(),
                )
                _interruptible_sleep(wait_open, sleeper, stop_flag, paths, poll_fn=_poll_tg if notify_on else None, poll_every=15.0)
                if ensure_utc(now_getter()) <= now:
                    break
                continue

            if ist_dt.time() >= NSE_CLOSE:
                out_fn("\nNSE market session closed at 15:30 IST.")
                summary_txt = format_portfolio_status(paths, cfg=loaded_cfg, now_utc=now)
                out_fn(summary_txt)
                if notify_on and notif_cfg.get("eod_summary_notify", True):
                    if _claim_notice_key(paths, "eod_summary_dates", today_ist):
                        broadcast_notice(
                            "[EOD SUMMARY] NSE Paper Trading Closed (%s)" % today_ist,
                            summary_txt,
                            loaded_cfg,
                            urlopen_fn=notify_urlopen_fn,
                            smtp_cls=smtp_cls,
                            log_fn=_log_cb,
                        )
                if not cloud or (max_cycles is not None and cycles_done >= max_cycles):
                    _write_status(paths, False, now, note="Session ended at 15:30 IST")
                    break
                nxt = next_market_open_ist(now, extra_holidays=extra_holidays)
                wait_open = max((nxt.astimezone(datetime.timezone.utc) - now).total_seconds(), 60.0)
                _write_status(
                    paths, True, now,
                    note="Session ended; sleeping until next NSE open",
                    next_scan_ist=nxt.isoformat(), pid=os.getpid(),
                )
                _interruptible_sleep(wait_open, sleeper, stop_flag, paths, poll_fn=_poll_tg if notify_on else None, poll_every=15.0)
                if ensure_utc(now_getter()) <= now:
                    break
                continue

            if ist_dt.time().replace(second=0, microsecond=0) < NSE_OPEN:
                open_ist = datetime.datetime.combine(ist_dt.date(), NSE_OPEN).replace(tzinfo=ist_dt.tzinfo)
                if not wait_for_open and not cloud:
                    out_fn("\nNSE pre-open (%s IST). Opens at 09:15 IST." % ist_dt.strftime("%H:%M"))
                    _write_status(paths, False, now, note="Pre-open", next_scan_ist=open_ist.isoformat())
                    break
                wait_secs = max((open_ist.astimezone(datetime.timezone.utc) - now).total_seconds(), 0.0)
                out_fn("\nWaiting for NSE open at 09:15 IST (%.0f seconds)..." % wait_secs)
                _write_status(paths, True, now, note="Waiting for 09:15 IST open", next_scan_ist=open_ist.isoformat(), pid=os.getpid())
                _interruptible_sleep(wait_secs, sleeper, stop_flag, paths, poll_fn=_poll_tg if notify_on else None, poll_every=10.0)
                if ensure_utc(now_getter()) <= now:
                    break
                continue

            # Inside 09:15 - 15:30 IST trading hours
            if notify_on and notif_cfg.get("startup_notify", True) and not started_notice_sent:
                if _claim_notice_key(paths, "startup_dates", today_ist):
                    broadcast_notice(
                        "[STARTUP] NSE Cloud Paper Scanner Active (%s)" % today_ist,
                        format_portfolio_status(paths, cfg=loaded_cfg, now_utc=now),
                        loaded_cfg,
                        urlopen_fn=notify_urlopen_fn,
                        smtp_cls=smtp_cls,
                        send_email=False,
                        log_fn=_log_cb,
                    )
                elif notif_cfg.get("lifecycle_notify", True):
                    broadcast_notice(
                        "[RESTARTED] NSE Cloud Paper Scanner Restarted (%s)" % today_ist,
                        "PID %d recovered at %s.\n\n%s" % (
                            os.getpid(), ist_iso(now), format_portfolio_status(paths, cfg=loaded_cfg, now_utc=now)
                        ),
                        loaded_cfg,
                        urlopen_fn=notify_urlopen_fn,
                        smtp_cls=smtp_cls,
                        send_email=False,
                        log_fn=_log_cb,
                    )
                started_notice_sent = True

            if is_scanner_paused(paths):
                nxt_scan = next_scan_time_ist(now, extra_holidays=extra_holidays, grace_seconds=grace_secs)
                _write_status(
                    paths, True, now, paused=True,
                    note="Paused via Telegram (/resume to continue)",
                    next_scan_ist=nxt_scan.isoformat(), pid=os.getpid(),
                )
                pause_sleep = max(poll_interval, 1.0)
                _interruptible_sleep(pause_sleep, sleeper, stop_flag, paths, poll_fn=_poll_tg if notify_on else None, poll_every=poll_interval)
                if ensure_utc(now_getter()) <= now:
                    break
                continue

            due_slot = current_due_scan_slot(now, extra_holidays=extra_holidays, grace_seconds=grace_secs)
            slot_label = due_slot.strftime("%Y-%m-%d %H:%M") if due_slot is not None else None
            scans_st = _load_scans_state(paths)

            if slot_label and slot_label not in scans_st["processed_slots"]:
                _write_status(paths, True, now, note="Scanning slot %s" % slot_label, pid=os.getpid())
                rec = scan_once(
                    paths,
                    prov,
                    cfg=loaded_cfg,
                    now_utc=now,
                    slot_label=slot_label,
                    manual=False,
                    notify=notify_on,
                    ai_urlopen_fn=ai_urlopen_fn,
                    notify_urlopen_fn=notify_urlopen_fn,
                    smtp_cls=smtp_cls,
                )
                out_fn("\n" + format_scan_summary(rec))

                if rec.get("tickets_created"):
                    sig_st = _load_signals_state(paths)
                    new_ids = set(rec["tickets_created"])
                    to_prompt = [t for t in sig_st["tickets"] if t.get("approval_id") in new_ids]
                    if interactive and not cloud:
                        prompt_for_tickets(
                            to_prompt, paths, cfg=loaded_cfg, now_utc=now,
                            input_fn=input_fn, out_fn=out_fn,
                        )
                    else:
                        out_fn(
                            "[PENDING] %d ticket(s) waiting for manual approval (Telegram / CLI)."
                            % len(to_prompt)
                        )
                    out_fn("\n" + format_portfolio_status(paths, cfg=loaded_cfg, now_utc=now))

                cycles_done += 1
                if max_cycles is not None and cycles_done >= max_cycles:
                    break

            # Determine next hourly scan or 15:30 close
            nxt_scan = next_scan_time_ist(now, extra_holidays=extra_holidays, grace_seconds=grace_secs)
            close_ist = datetime.datetime.combine(ist_dt.date(), NSE_CLOSE).replace(tzinfo=ist_dt.tzinfo)
            if nxt_scan.date() != ist_dt.date() or nxt_scan >= close_ist:
                wait_close = max((close_ist.astimezone(datetime.timezone.utc) - now).total_seconds(), 0.0)
                _write_status(paths, True, now, note="Waiting for 15:30 IST close", next_scan_ist=close_ist.isoformat(), pid=os.getpid())
                if max_cycles is not None and cycles_done >= max_cycles:
                    break
                _interruptible_sleep(wait_close, sleeper, stop_flag, paths, poll_fn=_poll_tg if notify_on else None, poll_every=poll_interval)
                if ensure_utc(now_getter()) <= now:
                    break
                continue

            wait_next = max((nxt_scan.astimezone(datetime.timezone.utc) - now).total_seconds(), 1.0)
            out_fn("\nNext scheduled 1h scan at %s IST..." % nxt_scan.strftime("%H:%M:%S"))
            _write_status(paths, True, now, note="Sleeping until next hourly candle", next_scan_ist=nxt_scan.isoformat(), pid=os.getpid())
            _interruptible_sleep(wait_next, sleeper, stop_flag, paths, poll_fn=_poll_tg if notify_on else None, poll_every=poll_interval)
            if ensure_utc(now_getter()) <= now:
                break
    finally:
        stop_now = ensure_utc(now_getter())
        if notify_on and notif_cfg.get("lifecycle_notify", True):
            try:
                broadcast_notice(
                    "[STOPPED] NSE Cloud Paper Scanner Stopped (%s)" % ist_date_str(stop_now),
                    "Scanner stopped cleanly at %s IST (PAPER / SIMULATED ONLY)." % ist_iso(stop_now),
                    loaded_cfg,
                    urlopen_fn=notify_urlopen_fn,
                    smtp_cls=smtp_cls,
                    send_email=False,
                    log_fn=_log_cb,
                )
            except Exception:
                pass
        if paths.pid_path.exists():
            try:
                if paths.pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    paths.pid_path.unlink()
            except OSError:
                pass
        if paths.stop_sentinel_path.exists():
            try:
                paths.stop_sentinel_path.unlink()
            except OSError:
                pass
        _write_status(paths, False, stop_now, paused=is_scanner_paused(paths), note="Scanner stopped")
        _append_log(paths, "INFO", "India scanner stopped", now_utc=stop_now)
        if install_signals:
            try:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, TypeError):
                pass
    return 0


def _interruptible_sleep(seconds, sleeper, stop_flag, paths, *, poll_fn=None, poll_every=3.0):
    remaining = float(seconds)
    since_poll = 0.0
    while remaining > 0 and not stop_flag["stop"] and not paths.stop_sentinel_path.exists():
        chunk = min(remaining, 1.0)
        sleeper(chunk)
        remaining -= chunk
        if poll_fn is not None:
            since_poll += chunk
            if since_poll >= float(poll_every):
                since_poll = 0.0
                poll_fn()
