"""One-command CLI for the India NSE paper-trading system."""

import argparse
import json
import sys
from pathlib import Path

from trader.india.approval import (
    ApprovalError,
    execute_decision,
    parse_approval_reply,
    prompt_for_tickets,
    render_ticket,
)
from trader.india.calendar_nse import (
    ensure_utc,
    is_market_open,
    is_trading_day,
    ist_date_str,
    ist_iso,
    next_market_open_ist,
    parse_now,
    to_ist,
)
from trader.india.config import (
    DEFAULT_CONFIG,
    IndiaConfigError,
    IndiaPaths,
    assert_paper_only,
    load_config,
)
from trader.india.market_data import OfflineIndiaProvider, YahooIndiaProvider
from trader.india.portfolio import (
    PortfolioError,
    atomic_write_json,
    default_portfolio,
    load_portfolio,
    portfolio_summary,
    read_json_safe,
)
from trader.india.scanner import (
    ScannerError,
    _load_scans_state,
    _load_signals_state,
    format_portfolio_status,
    format_scan_summary,
    recover_pending_tickets,
    request_stop,
    run_scheduler,
    scan_once,
)


def _ensure_runtime_files(paths):
    """Initialize config.json and portfolio.json from defaults only if missing (never overwrites)."""
    paths.base_dir.mkdir(parents=True, exist_ok=True)
    if not paths.config_path.exists():
        atomic_write_json(paths.config_path, DEFAULT_CONFIG)
    if paths.portfolio_path.exists():
        # Validate existing portfolio without ever silently overwriting it
        cfg = load_config(paths.config_path)
        load_portfolio(paths.portfolio_path, initial_capital=cfg["virtual_capital"])
    else:
        cfg = load_config(paths.config_path)
        atomic_write_json(paths.portfolio_path, default_portfolio(cfg["virtual_capital"]))


def _provider_from_args(args):
    if getattr(args, "offline", None):
        return OfflineIndiaProvider(args.offline)
    return YahooIndiaProvider()


def cmd_run(args, paths):
    _ensure_runtime_files(paths)
    cfg = load_config(paths.config_path)
    assert_paper_only(cfg)
    prov = _provider_from_args(args)
    now_fn = (lambda: parse_now(args.now)) if getattr(args, "now", None) else None
    cloud_mode = bool(getattr(args, "cloud", False))
    return run_scheduler(
        paths,
        provider=prov,
        cfg=cfg,
        now_fn=now_fn,
        interactive=(not args.no_prompt) and (not cloud_mode),
        wait_for_open=not args.no_wait,
        max_cycles=args.max_cycles,
        cloud=cloud_mode,
        notify=cloud_mode or bool(getattr(args, "notify", False)),
    )


def cmd_scan(args, paths):
    _ensure_runtime_files(paths)
    cfg = load_config(paths.config_path)
    assert_paper_only(cfg)
    now = parse_now(args.now) if args.now else None
    prov = _provider_from_args(args)
    rec = scan_once(
        paths,
        provider=prov,
        cfg=cfg,
        now_utc=now,
        manual=True,
        allow_closed=args.allow_closed,
        notify=bool(getattr(args, "notify", False)),
    )
    if args.json:
        print(json.dumps(rec, indent=2))
        return 0
    print(format_scan_summary(rec))
    if rec.get("tickets_created") and not args.no_prompt:
        sig_st = _load_signals_state(paths)
        new_ids = set(rec["tickets_created"])
        pending = [t for t in sig_st.get("tickets", []) if t.get("approval_id") in new_ids]
        prompt_for_tickets(pending, paths, cfg=cfg, now_utc=now)
    print("\n" + format_portfolio_status(paths, cfg=cfg, now_utc=now))
    return 0


def cmd_portfolio(args, paths):
    _ensure_runtime_files(paths)
    cfg = load_config(paths.config_path)
    now = parse_now(args.now) if getattr(args, "now", None) else None
    today_ist = ist_date_str(now) if now else ist_date_str(parse_now(None))
    pf = load_portfolio(paths.portfolio_path, initial_capital=cfg["virtual_capital"])
    scans_st = _load_scans_state(paths)
    summary = portfolio_summary(
        pf,
        latest_prices=scans_st.get("latest_prices"),
        today_ist=today_ist,
        max_daily_risk_inr=float(cfg.get("max_daily_risk_inr", 500.0)),
    )
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(format_portfolio_status(paths, cfg=cfg, now_utc=now))
    return 0


def cmd_history(args, paths):
    _ensure_runtime_files(paths)
    cfg = load_config(paths.config_path)
    pf = load_portfolio(paths.portfolio_path, initial_capital=cfg["virtual_capital"])
    history = pf.get("trade_history", [])
    if args.json:
        print(json.dumps({"currency": "INR", "paper": True, "trade_history": history}, indent=2))
        return 0
    if not history:
        print("No paper trades recorded yet.")
        return 0
    print("INDIA PAPER TRADE HISTORY (SIMULATED ONLY | INR)")
    print("%-20s %-10s %-5s %5s %10s %11s %9s %9s %10s %-17s %s" % (
        "TRADE_ID", "SYMBOL", "SIDE", "QTY", "PRICE", "VALUE", "CHARGES", "SLIPPAGE", "NET_PNL", "STATUS", "TIMESTAMP_IST"
    ))
    for tr in history:
        print("%-20s %-10s %-5s %5d %10.2f %11.2f %9.2f %9.2f %+10.2f %-17s %s" % (
            tr.get("trade_id", ""),
            tr.get("symbol", ""),
            tr.get("side", ""),
            int(tr.get("qty", 0)),
            float(tr.get("price", 0.0)),
            float(tr.get("gross_value", 0.0)),
            float(tr.get("charges_inr", 0.0)),
            float(tr.get("slippage_inr", 0.0)),
            float(tr.get("net_realized_pnl_delta", tr.get("realized_pnl", 0.0))),
            tr.get("status", "PAPER / SIMULATED"),
            tr.get("timestamp_ist", ""),
        ))
    return 0


def cmd_signals(args, paths):
    _ensure_runtime_files(paths)
    now = parse_now(args.now) if getattr(args, "now", None) else parse_now(None)
    today_ist = ist_date_str(now)
    sig_st = _load_signals_state(paths)
    signals = sig_st.get("signals", [])
    tickets = sig_st.get("tickets", [])
    if not args.all:
        signals = [s for s in signals if s.get("date_ist") == today_ist]
        tickets = [t for t in tickets if t.get("date_ist") == today_ist]
    if args.json:
        print(json.dumps({"date_ist": today_ist, "signals": signals, "tickets": tickets}, indent=2))
        return 0
    print("INDIA SIGNALS (%s) | Total: %d | Tickets: %d" % (
        "ALL" if args.all else today_ist, len(signals), len(tickets)
    ))
    for s in signals:
        entry_s = ("INR %.2f" % s["entry"]) if s.get("entry") is not None else "-"
        print("  %s | %-8s | %-9s | entry=%s qty=%d risk=INR %.0f | %s | %s" % (
            s.get("candle_timestamp") or s.get("scan_timestamp_ist") or "-",
            s.get("symbol"),
            s.get("action"),
            entry_s,
            s.get("quantity", 0),
            s.get("planned_risk_inr", 0.0),
            s.get("risk_status", "N/A"),
            s.get("reason", ""),
        ))
    if tickets:
        print("\nApproval Tickets:")
        for t in tickets:
            print("  %s | %s %d %s @ INR %.2f | %s" % (
                t.get("approval_id"), t.get("side"), t.get("quantity", 0),
                t.get("symbol"), t.get("entry", 0.0), t.get("status"),
            ))
    return 0


def cmd_approve_or_reject(args, paths, force_decision=None):
    _ensure_runtime_files(paths)
    cfg = load_config(paths.config_path)
    assert_paper_only(cfg)
    now = parse_now(args.now) if getattr(args, "now", None) else parse_now(None)
    sig_st = _load_signals_state(paths)

    if getattr(args, "id", None):
        matches = [t for t in sig_st.get("tickets", []) if t.get("approval_id") == args.id]
        if not matches:
            raise ApprovalError("Approval ticket not found: %s" % args.id)
        ticket = matches[-1]
        if force_decision == "NO" or (getattr(args, "reply", None) and args.reply.strip().upper() in ("NO", "N")):
            res = execute_decision(ticket, "NO", paths, cfg=cfg, now_utc=now, reply_text=getattr(args, "reply", "NO"))
            print("[REJECTED] %s declined." % ticket["approval_id"])
            return 0
        reply = getattr(args, "reply", None)
        if not reply:
            print(render_ticket(ticket))
            prompt_for_tickets([ticket], paths, cfg=cfg, now_utc=now)
            return 0
        kind, why = parse_approval_reply(reply, ticket)
        if kind == "INVALID":
            raise ApprovalError(why)
        res = execute_decision(ticket, kind, paths, cfg=cfg, now_utc=now, reply_text=reply)
        if res["outcome"] == "APPROVED_SIMULATED":
            tr = res["trade_record"]
            print("[PAPER / SIMULATED] %s: %s %d %s @ INR %.2f" % (
                tr["trade_id"], tr["side"], tr["qty"], tr["symbol"], tr["price"]
            ))
        else:
            print("[REJECTED] %s declined." % ticket["approval_id"])
        return 0

    pending = recover_pending_tickets(paths, cfg=cfg, now_utc=now)
    if not pending:
        print("No pending approval tickets for today (%s)." % ist_date_str(now))
        return 0
    if force_decision == "NO":
        for t in pending:
            execute_decision(t, "NO", paths, cfg=cfg, now_utc=now, reply_text="NO")
            print("[REJECTED] %s declined." % t["approval_id"])
        return 0
    prompt_for_tickets(pending, paths, cfg=cfg, now_utc=now)
    return 0


def cmd_stop(args, paths):
    return request_stop(paths)


def cmd_status(args, paths):
    _ensure_runtime_files(paths)
    cfg = load_config(paths.config_path)
    now = parse_now(args.now) if getattr(args, "now", None) else parse_now(None)
    ist_dt = to_ist(now)
    open_ok, open_why = is_market_open(now, extra_holidays=cfg.get("extra_holidays"))
    day_ok, day_why = is_trading_day(ist_dt.date(), extra_holidays=cfg.get("extra_holidays"))
    scanner_st = read_json_safe(paths.status_path, default={"running": False})
    if args.json:
        print(json.dumps({
            "ist_time": ist_iso(now),
            "trading_day": day_ok,
            "day_reason": day_why,
            "market_open": open_ok,
            "market_reason": open_why,
            "next_open_ist": next_market_open_ist(now, extra_holidays=cfg.get("extra_holidays")).isoformat(),
            "scanner": scanner_st,
        }, indent=2))
        return 0
    print("IST Clock       : %s (%s)" % (ist_dt.strftime("%Y-%m-%d %H:%M:%S IST"), ist_dt.strftime("%A")))
    print("NSE Market      : %s (%s)" % ("OPEN" if open_ok else "CLOSED", open_why))
    print("Scanner Running : %s (%s)" % (scanner_st.get("running", False), scanner_st.get("note", "idle")))
    print(format_portfolio_status(paths, cfg=cfg, now_utc=now))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m trader.india",
        description="Automated India NSE 1-hour paper-trading system (SIMULATED ONLY; no live orders).",
    )
    parser.add_argument("--base-dir", help="Override trader/india runtime directory")
    parser.add_argument("--now", help="Pin clock (IST like '2026-12-07 10:15' or UTC '...Z')")
    parser.add_argument("--offline", help="Read offline market data JSON directory or bundle")
    parser.add_argument("--no-prompt", action="store_true", help="Do not block on interactive YES/NO prompt")
    parser.add_argument("--no-wait", action="store_true", help="Do not wait before 09:15 IST open")
    parser.add_argument("--max-cycles", type=int, help="Stop scheduler after N hourly scan cycles")
    parser.add_argument("--cloud", action="store_true", help="Run headless cloud daemon with Telegram/Email alerts")
    parser.add_argument("--notify", action="store_true", help="Dispatch Telegram/Email notifications")

    sub = parser.add_subparsers(dest="cmd")

    p_run = sub.add_parser("run", help="Start automated hourly scanner and interactive approval loop")
    p_run.add_argument("--now", help="Pin clock")
    p_run.add_argument("--offline", help="Offline market data directory or bundle")
    p_run.add_argument("--no-prompt", action="store_true")
    p_run.add_argument("--no-wait", action="store_true")
    p_run.add_argument("--max-cycles", type=int)
    p_run.add_argument("--cloud", action="store_true")
    p_run.add_argument("--notify", action="store_true")

    p_scan = sub.add_parser("scan", help="Run one manual watchlist scan")
    p_scan.add_argument("--now", help="Pin clock")
    p_scan.add_argument("--offline", help="Offline market data directory or bundle")
    p_scan.add_argument("--allow-closed", action="store_true", help="Inspect candles even when market is closed")
    p_scan.add_argument("--no-prompt", action="store_true")
    p_scan.add_argument("--notify", action="store_true")
    p_scan.add_argument("--json", action="store_true")

    p_pf = sub.add_parser("portfolio", help="View virtual paper portfolio")
    p_pf.add_argument("--now", help="Pin clock")
    p_pf.add_argument("--json", action="store_true")

    p_hist = sub.add_parser("history", help="View paper trade history")
    p_hist.add_argument("--json", action="store_true")

    p_sig = sub.add_parser("signals", help="View today's signals and approval tickets")
    p_sig.add_argument("--now", help="Pin clock")
    p_sig.add_argument("--all", action="store_true", help="Show all historical signals")
    p_sig.add_argument("--json", action="store_true")

    p_app = sub.add_parser("approve", help="Manually approve or inspect pending tickets")
    p_app.add_argument("--id", help="Specific approval_id")
    p_app.add_argument("--reply", help="Explicit YES or NO reply")
    p_app.add_argument("--now", help="Pin clock")

    p_rej = sub.add_parser("reject", help="Reject a pending approval ticket")
    p_rej.add_argument("--id", help="Specific approval_id")
    p_rej.add_argument("--reply", default="NO")
    p_rej.add_argument("--now", help="Pin clock")

    sub.add_parser("stop", help="Stop the running India scanner")

    p_st = sub.add_parser("status", help="View NSE clock, scanner status, and portfolio")
    p_st.add_argument("--now", help="Pin clock")
    p_st.add_argument("--json", action="store_true")

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = IndiaPaths(args.base_dir)
    cmd = args.cmd or "run"
    try:
        if cmd == "run":
            return cmd_run(args, paths)
        if cmd == "scan":
            return cmd_scan(args, paths)
        if cmd == "portfolio":
            return cmd_portfolio(args, paths)
        if cmd == "history":
            return cmd_history(args, paths)
        if cmd == "signals":
            return cmd_signals(args, paths)
        if cmd == "approve":
            return cmd_approve_or_reject(args, paths)
        if cmd == "reject":
            return cmd_approve_or_reject(args, paths, force_decision="NO")
        if cmd == "stop":
            return cmd_stop(args, paths)
        if cmd == "status":
            return cmd_status(args, paths)
        parser.print_help()
        return 1
    except (IndiaConfigError, PortfolioError, ApprovalError, ScannerError, Exception) as exc:
        print("trader.india: %s" % exc, file=sys.stderr)
        return 1
