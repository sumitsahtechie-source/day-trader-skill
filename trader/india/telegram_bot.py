"""Secure outbound Telegram polling handler for remote manual YES/NO approval.

Security model:
- Outbound HTTPS polling (`getUpdates`) only; zero inbound ports exposed.
- Both `TELEGRAM_CHAT_ID` and `TELEGRAM_USER_ID` must match strictly on every
  callback query and command; unauthorized updates are rejected and logged.
- Never accepts AI approvals; all YES approvals re-run `validate_trade` and
  execute exclusively through `execute_decision` -> `paper_engine.execute`.
"""

import datetime
import json
import urllib.request

from trader.india.approval import ApprovalError, execute_decision
from trader.india.calendar_nse import (
    ensure_utc,
    is_market_open,
    ist_date_str,
    ist_iso,
    next_market_open_ist,
    next_scan_time_ist,
    utc_now,
)
from trader.india.config import assert_paper_only, load_config
from trader.india.notifier import (
    _redact,
    notify_decision_confirmation,
    send_telegram_message,
    telegram_settings,
)
from trader.india.portfolio import (
    atomic_write_json,
    load_portfolio,
    portfolio_summary,
    read_json_safe,
    with_file_lock,
)


def _tg_post(token, method, payload, *, timeout=25, urlopen_fn=None):
    opener = urlopen_fn or urllib.request.urlopen
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        raise RuntimeError("Telegram %s failed: %s" % (method, _redact(exc, token))) from None


def _load_tg_state(paths):
    default_doc = {
        "last_update_id": 0,
        "paused": False,
        "paused_at_ist": None,
        "notified_outages": [],
        "eod_summary_dates": [],
        "startup_dates": [],
        "position_notice_slots": [],
    }
    doc = read_json_safe(paths.telegram_state_path, default=default_doc)
    if not isinstance(doc, dict):
        return dict(default_doc)
    for k, v in default_doc.items():
        doc.setdefault(k, [] if isinstance(v, list) else v)
    return doc


def is_scanner_paused(paths):
    """Return True if user paused automated scanning via /pause."""
    st = _load_tg_state(paths)
    return bool(st.get("paused", False))


def set_scanner_paused(paths, paused, *, now_utc=None):
    """Persistently set or clear the scanner pause state under lock."""
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()

    def _update():
        st = _load_tg_state(paths)
        st["paused"] = bool(paused)
        st["paused_at_ist"] = ist_iso(now) if paused else None
        atomic_write_json(paths.telegram_state_path, st)
        return st

    return with_file_lock(paths.telegram_state_path, _update)


def _save_offset(paths, update_id):
    def _update():
        st = _load_tg_state(paths)
        if int(update_id) >= int(st.get("last_update_id", 0)):
            st["last_update_id"] = int(update_id) + 1
            atomic_write_json(paths.telegram_state_path, st)

    with_file_lock(paths.telegram_state_path, _update)


def _find_ticket(paths, approval_id):
    doc = read_json_safe(paths.signals_path, default={"signals": [], "tickets": [], "emitted_keys": []})
    for t in (doc or {}).get("tickets", []):
        if t.get("approval_id") == approval_id:
            return t
    return None


def _expire_ticket_if_stale(ticket, paths, cfg, now_utc):
    max_age_min = float((cfg or {}).get("max_candle_age_minutes", 90))
    today_ist = ist_date_str(now_utc)
    expired_reason = None

    if ticket.get("date_ist") != today_ist:
        expired_reason = "Ticket expired (from prior IST date %s)" % ticket.get("date_ist")
    elif ticket.get("candle_timestamp"):
        try:
            c_utc = ensure_utc(datetime.datetime.fromisoformat(str(ticket["candle_timestamp"]).replace("Z", "+00:00")))
            age_min = (now_utc - c_utc).total_seconds() / 60.0
            if age_min > max_age_min:
                expired_reason = "Ticket expired (candle %.1f min old > %.1f min limit)" % (age_min, max_age_min)
        except ValueError:
            expired_reason = "Ticket has invalid candle_timestamp"

    if not expired_reason:
        return False, None

    aid = ticket["approval_id"]

    def _mark_exp():
        doc = read_json_safe(paths.signals_path, default={"signals": [], "tickets": [], "emitted_keys": []})
        for t in doc.get("tickets", []):
            if t.get("approval_id") == aid and t.get("status") == "PENDING_APPROVAL":
                t["status"] = "EXPIRED"
                t["decided_at_ist"] = ist_iso(now_utc)
                t["decision_note"] = expired_reason
        atomic_write_json(paths.signals_path, doc)

    with_file_lock(paths.signals_path, _mark_exp)
    return True, expired_reason


def _clear_buttons(token, chat_id, message_id, urlopen_fn):
    if not message_id:
        return
    try:
        _tg_post(
            token,
            "editMessageReplyMarkup",
            {"chat_id": str(chat_id), "message_id": int(message_id), "reply_markup": {"inline_keyboard": []}},
            timeout=10,
            urlopen_fn=urlopen_fn,
        )
    except Exception:
        pass


def handle_update(
    update,
    paths,
    cfg,
    *,
    now_utc=None,
    urlopen_fn=None,
    smtp_cls=None,
    log_fn=None
):
    """Process one Telegram update dict with strict chat_id + user_id identity verification."""
    tg_on, token, allowed_chat, allowed_user = telegram_settings(cfg)
    if not tg_on:
        return {"status": "disabled"}

    assert_paper_only(cfg)
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()

    if "callback_query" in update:
        cb = update["callback_query"] or {}
        cb_id = cb.get("id")
        from_user = str((cb.get("from") or {}).get("id", ""))
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        msg_id = msg.get("message_id")
        data = str(cb.get("data") or "").strip()

        if chat_id != allowed_chat or from_user != allowed_user:
            if log_fn:
                log_fn("WARN", "[SECURITY] Rejected unauthorized Telegram callback (chat=%s user=%s)" % (chat_id, from_user))
            if cb_id:
                try:
                    _tg_post(
                        token, "answerCallbackQuery",
                        {"callback_query_id": cb_id, "text": "Unauthorized user.", "show_alert": True},
                        timeout=10, urlopen_fn=urlopen_fn,
                    )
                except Exception:
                    pass
            return {"status": "unauthorized", "chat_id": chat_id, "user_id": from_user}

        if ":" not in data:
            return {"status": "ignored"}
        verb, aid = data.split(":", 1)
        verb = verb.strip().upper()
        aid = aid.strip()
        if verb not in ("APPROVE", "REJECT") or not aid:
            return {"status": "ignored"}

        res = _process_ticket_action(
            aid,
            "YES" if verb == "APPROVE" else "NO",
            paths,
            cfg,
            now_utc=now,
            source="Telegram inline button",
            urlopen_fn=urlopen_fn,
            smtp_cls=smtp_cls,
            log_fn=log_fn,
        )
        if cb_id:
            try:
                _tg_post(
                    token, "answerCallbackQuery",
                    {"callback_query_id": cb_id, "text": res.get("short_reply", res["status"])[:180]},
                    timeout=10, urlopen_fn=urlopen_fn,
                )
            except Exception:
                pass
        if res["status"] in ("APPROVED_SIMULATED", "REJECTED", "EXPIRED", "ALREADY_DECIDED"):
            _clear_buttons(token, allowed_chat, msg_id, urlopen_fn)
        return res

    if "message" in update:
        msg = update["message"] or {}
        from_user = str((msg.get("from") or {}).get("id", ""))
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = str(msg.get("text") or "").strip()

        if chat_id != allowed_chat or from_user != allowed_user:
            if log_fn:
                log_fn("WARN", "[SECURITY] Rejected unauthorized Telegram message (chat=%s user=%s)" % (chat_id, from_user))
            return {"status": "unauthorized", "chat_id": chat_id, "user_id": from_user}

        parts = text.split()
        if not parts:
            return {"status": "ignored"}
        cmd = parts[0].lower().split("@")[0]

        if cmd in ("/start", "/help"):
            paused = is_scanner_paused(paths)
            reply = "\n".join([
                "INDIA NSE CLOUD PAPER TRADER",
                "Mode: PAPER / SIMULATED ONLY (Live orders permanently disabled)",
                "State: %s" % ("PAUSED (/resume to continue)" if paused else "ACTIVE"),
                "",
                "Commands:",
                "/status    - IST clock, NSE session, scanner state & next scan",
                "/portfolio - Capital, cash, open positions & unrealized/net P&L",
                "/signals   - Today's 1h signals & pending approval tickets",
                "/history   - Recent PAPER / SIMULATED trades",
                "/pause     - Pause automated hourly scans (keeps controls alive)",
                "/resume    - Resume automated hourly scans",
                "/approve <ID> | /reject <ID> - Manual decision on a ticket",
            ])
            send_telegram_message(token, allowed_chat, reply, urlopen_fn=urlopen_fn)
            return {"status": "info_replied", "command": cmd}

        if cmd in ("/approve", "/reject"):
            if len(parts) < 2:
                send_telegram_message(
                    token, allowed_chat,
                    "Usage: %s <APPROVAL_ID>" % cmd,
                    urlopen_fn=urlopen_fn,
                )
                return {"status": "usage_replied", "command": cmd}
            aid = parts[1].strip()
            decision = "YES" if cmd == "/approve" else "NO"
            return _process_ticket_action(
                aid, decision, paths, cfg, now_utc=now,
                source="Telegram command", urlopen_fn=urlopen_fn, smtp_cls=smtp_cls, log_fn=log_fn,
            )

        if cmd == "/pause":
            set_scanner_paused(paths, True, now_utc=now)
            if log_fn:
                log_fn("INFO", "Scanner paused via Telegram /pause")
            send_telegram_message(
                token, allowed_chat,
                "Scanner PAUSED at %s. Automated hourly scans suspended; Telegram controls stay active. Send /resume to continue."
                % ist_iso(now),
                urlopen_fn=urlopen_fn,
            )
            return {"status": "paused"}

        if cmd == "/resume":
            set_scanner_paused(paths, False, now_utc=now)
            grace = float((cfg or {}).get("scan_grace_seconds", 20))
            nxt = next_scan_time_ist(now, extra_holidays=(cfg or {}).get("extra_holidays"), grace_seconds=grace)
            if log_fn:
                log_fn("INFO", "Scanner resumed via Telegram /resume")
            send_telegram_message(
                token, allowed_chat,
                "Scanner RESUMED at %s. Next 1h completed-candle scan: %s IST."
                % (ist_iso(now), nxt.strftime("%Y-%m-%d %H:%M:%S")),
                urlopen_fn=urlopen_fn,
            )
            return {"status": "resumed"}

        if cmd == "/status":
            open_ok, open_why = is_market_open(now, extra_holidays=cfg.get("extra_holidays"))
            paused = is_scanner_paused(paths)
            scans_st = read_json_safe(paths.scans_path, default={"scans": []}) or {}
            signals_st = read_json_safe(paths.signals_path, default={"tickets": []}) or {}
            scanner_st = read_json_safe(paths.status_path, default={"running": False}) or {}
            today_ist = ist_date_str(now)
            today_scans = [s for s in scans_st.get("scans", []) if s.get("date_ist") == today_ist]
            pending = [
                t for t in signals_st.get("tickets", [])
                if t.get("status") == "PENDING_APPROVAL" and t.get("date_ist") == today_ist
            ]
            last_scan = today_scans[-1]["timestamp_ist"] if today_scans else "None today"
            grace = float((cfg or {}).get("scan_grace_seconds", 20))
            nxt_scan = next_scan_time_ist(now, extra_holidays=cfg.get("extra_holidays"), grace_seconds=grace)
            nxt_open = next_market_open_ist(now, extra_holidays=cfg.get("extra_holidays"))
            state_lbl = "PAUSED" if paused else ("RUNNING" if scanner_st.get("running") else "STOPPED")
            reply = "\n".join([
                "INDIA NSE PAPER STATUS (%s)" % ist_iso(now),
                "Market      : %s" % ("OPEN (%s)" % open_why if open_ok else open_why),
                "Scanner     : %s | Mode: PAPER / SIMULATED (live=False)" % state_lbl,
                "Today Scans : %d | Last Scan: %s" % (len(today_scans), last_scan),
                "Pending Tkt : %d | Next 1h Scan: %s IST" % (len(pending), nxt_scan.strftime("%Y-%m-%d %H:%M:%S")),
                "Next Open   : %s IST" % nxt_open.strftime("%Y-%m-%d %H:%M"),
            ])
            send_telegram_message(token, allowed_chat, reply, urlopen_fn=urlopen_fn)
            return {"status": "info_replied", "command": "/status"}

        if cmd == "/portfolio":
            pf = load_portfolio(paths.portfolio_path, initial_capital=cfg["virtual_capital"])
            scans_st = read_json_safe(paths.scans_path, default={"latest_prices": {}})
            summary = portfolio_summary(
                pf,
                latest_prices=(scans_st or {}).get("latest_prices"),
                today_ist=ist_date_str(now),
                max_daily_risk_inr=float(cfg.get("max_daily_risk_inr", 500.0)),
            )
            lines = [
                "INDIA PAPER PORTFOLIO (%s | PAPER ONLY)" % ist_iso(now),
                "Initial Cap : INR %.2f | Cash: INR %.2f" % (summary["initial_capital"], summary["cash"]),
                "Exposure    : INR %.2f | Equity: INR %.2f" % (summary["current_exposure"], summary["total_equity"]),
                "Gross PnL   : INR %+.2f | Unrealized: INR %+.2f" % (summary["gross_realized_pnl"], summary["unrealized_pnl"]),
                "Charges/Slip: INR %.2f / INR %.2f | Net PnL: INR %+.2f"
                % (summary["total_charges_inr"], summary["total_slippage_inr"], summary["net_realized_pnl"]),
                "Daily Risk  : INR %.2f / INR %.2f (Rem: INR %.2f)"
                % (summary["daily_risk_used_inr"], summary["daily_risk_limit_inr"], summary["daily_risk_remaining_inr"]),
                "Trades Done : %d | Open Positions: %d" % (summary["trade_count"], summary["open_positions_count"]),
            ]
            for pos in summary["positions"]:
                lines.append(
                    "- %s: qty=%d avg=%.2f mark=%.2f unrl=%+.2f (SL=%s TGT=%s)"
                    % (
                        pos["symbol"], pos["qty"], pos["avg_entry_price"], pos["mark_price"],
                        pos["unrealized_pnl"], pos.get("stop_loss") or "-", pos.get("target") or "-",
                    )
                )
            send_telegram_message(token, allowed_chat, "\n".join(lines), urlopen_fn=urlopen_fn)
            return {"status": "info_replied", "command": "/portfolio"}

        if cmd == "/signals":
            today_ist = ist_date_str(now)
            sig_st = read_json_safe(paths.signals_path, default={"signals": [], "tickets": []}) or {}
            today_sigs = [s for s in sig_st.get("signals", []) if s.get("date_ist") == today_ist]
            latest_by_sym = {}
            for s in today_sigs:
                latest_by_sym[str(s.get("symbol", "")).upper()] = s
            pending = [
                t for t in sig_st.get("tickets", [])
                if t.get("status") == "PENDING_APPROVAL" and t.get("date_ist") == today_ist
            ]
            lines = ["TODAY'S NSE 1H SIGNALS (%s | Total scans entries: %d)" % (today_ist, len(today_sigs))]
            if not latest_by_sym:
                lines.append("No completed 1h signals recorded yet today.")
            else:
                for sym in sorted(latest_by_sym):
                    s = latest_by_sym[sym]
                    px_txt = "entry=%.2f SL=%.2f TGT=%.2f qty=%d" % (
                        s.get("entry") or 0.0, s.get("stop_loss") or 0.0, s.get("target") or 0.0, s.get("quantity", 0)
                    ) if s.get("action") in ("BUY", "SELL") else (s.get("reason", "")[:80])
                    lines.append("- %s: %s (%s) | %s" % (sym, s.get("action"), s.get("risk_status", "N/A"), px_txt))
            if pending:
                lines.append("\nPending Approval Tickets (%d):" % len(pending))
                for t in pending:
                    lines.append(
                        "- %s | %s %d %s @ %.2f | /approve %s | /reject %s"
                        % (t["approval_id"], t["side"], t["quantity"], t["symbol"], t["entry"], t["approval_id"], t["approval_id"])
                    )
            else:
                lines.append("\nPending Approval Tickets: None")
            send_telegram_message(token, allowed_chat, "\n".join(lines), urlopen_fn=urlopen_fn)
            return {"status": "info_replied", "command": "/signals"}

        if cmd == "/history":
            pf = load_portfolio(paths.portfolio_path, initial_capital=cfg["virtual_capital"])
            history = pf.get("trade_history", [])
            if not history:
                send_telegram_message(
                    token, allowed_chat,
                    "PAPER TRADE HISTORY: No simulated paper trades recorded yet (PAPER / SIMULATED ONLY).",
                    urlopen_fn=urlopen_fn,
                )
                return {"status": "info_replied", "command": "/history"}
            recent = history[-10:]
            lines = ["PAPER TRADE HISTORY (Last %d of %d | SIMULATED ONLY)" % (len(recent), len(history))]
            for tr in recent:
                pnl_d = float(tr.get("net_realized_pnl_delta", tr.get("realized_pnl", 0.0)))
                lines.append(
                    "- %s | %s %d %s @ INR %.2f | chg=%.2f | pnl=%+.2f | %s"
                    % (
                        tr.get("trade_id", ""), tr.get("side", ""), int(tr.get("qty", 0)),
                        tr.get("symbol", ""), float(tr.get("price", 0.0)),
                        float(tr.get("charges_inr", 0.0)), pnl_d, tr.get("timestamp_ist", ""),
                    )
                )
            send_telegram_message(token, allowed_chat, "\n".join(lines), urlopen_fn=urlopen_fn)
            return {"status": "info_replied", "command": "/history"}

    return {"status": "ignored"}


def _process_ticket_action(
    approval_id,
    decision,
    paths,
    cfg,
    *,
    now_utc,
    source,
    urlopen_fn=None,
    smtp_cls=None,
    log_fn=None
):
    tg_on, token, allowed_chat, _ = telegram_settings(cfg)
    ticket = _find_ticket(paths, approval_id)
    if ticket is None:
        if tg_on:
            send_telegram_message(token, allowed_chat, "Unknown approval ID: %s" % approval_id, urlopen_fn=urlopen_fn)
        return {"status": "NOT_FOUND", "approval_id": approval_id, "short_reply": "Ticket not found"}

    cur_status = ticket.get("status")
    if cur_status != "PENDING_APPROVAL":
        if tg_on:
            send_telegram_message(
                token, allowed_chat,
                "Approval ID %s already processed (%s)." % (approval_id, cur_status),
                urlopen_fn=urlopen_fn,
            )
        return {"status": "ALREADY_DECIDED", "approval_id": approval_id, "short_reply": "Already %s" % cur_status}

    if decision == "YES":
        expired, exp_reason = _expire_ticket_if_stale(ticket, paths, cfg, now_utc)
        if expired:
            notify_decision_confirmation(
                {"outcome": "BLOCKED", "error": exp_reason},
                ticket, cfg, urlopen_fn=urlopen_fn, smtp_cls=smtp_cls, log_fn=log_fn,
            )
            return {"status": "EXPIRED", "approval_id": approval_id, "short_reply": "Ticket expired"}

    try:
        outcome = execute_decision(
            ticket,
            decision,
            paths,
            cfg=cfg,
            now_utc=now_utc,
            reply_text="%s (%s)" % (decision, source),
        )
    except ApprovalError as exc:
        notify_decision_confirmation(
            {"outcome": "BLOCKED", "error": str(exc)},
            ticket, cfg, urlopen_fn=urlopen_fn, smtp_cls=smtp_cls, log_fn=log_fn,
        )
        return {"status": "BLOCKED", "approval_id": approval_id, "error": str(exc), "short_reply": "Blocked by risk"}

    notify_decision_confirmation(outcome, ticket, cfg, urlopen_fn=urlopen_fn, smtp_cls=smtp_cls, log_fn=log_fn)
    return {
        "status": outcome["outcome"],
        "approval_id": approval_id,
        "outcome": outcome,
        "short_reply": outcome["outcome"],
    }


def poll_once(
    paths,
    cfg,
    *,
    timeout=0,
    now_utc=None,
    urlopen_fn=None,
    smtp_cls=None,
    log_fn=None
):
    """Fetch and process pending Telegram updates once using persisted offset."""
    tg_on, token, _, _ = telegram_settings(cfg)
    if not tg_on:
        return []
    st = _load_tg_state(paths)
    offset = int(st.get("last_update_id", 0))
    try:
        resp = _tg_post(
            token,
            "getUpdates",
            {"offset": offset, "timeout": int(timeout), "allowed_updates": ["message", "callback_query"]},
            timeout=max(int(timeout) + 10, 15),
            urlopen_fn=urlopen_fn,
        )
    except Exception as exc:
        if log_fn:
            log_fn("WARN", str(exc))
        return []

    if not isinstance(resp, dict) or not resp.get("ok"):
        return []

    results = []
    for upd in resp.get("result") or []:
        uid = upd.get("update_id")
        try:
            res = handle_update(
                upd, paths, cfg, now_utc=now_utc, urlopen_fn=urlopen_fn, smtp_cls=smtp_cls, log_fn=log_fn
            )
            results.append(res)
        except Exception as exc:
            if log_fn:
                log_fn("ERROR", "Failed handling Telegram update %s: %s" % (uid, _redact(exc, token)))
        finally:
            if uid is not None:
                _save_offset(paths, uid)
    return results
