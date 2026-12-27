"""Telegram and SMTP TLS Email notifications with independent per-channel deduplication."""

import datetime
import json
import os
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path

from trader.india.calendar_nse import IST, ensure_utc, ist_iso, parse_hhmm, to_ist, utc_now
from trader.india.costs import estimate_trade_charges
from trader.india.portfolio import atomic_write_json, read_json_safe, with_file_lock


class NotificationError(Exception):
    """Raised on malformed notification requests (never exposes credentials)."""


def _redact(text, secret):
    s = str(text or "")
    if secret:
        s = s.replace(secret, "[REDACTED]")
    return s


def telegram_settings(cfg=None):
    """Return (enabled, token, chat_id, user_id) from config + env vars."""
    notif_cfg = (cfg or {}).get("notifications") or {}
    if notif_cfg.get("telegram_enabled") is False:
        return False, "", "", ""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    user_id = os.environ.get("TELEGRAM_USER_ID", "").strip()
    if not (token and chat_id and user_id):
        return False, "", "", ""
    return True, token, chat_id, user_id


def email_settings(cfg=None):
    """Return (enabled, dict) for HTTPS API email (Resend/Brevo on Render Free) or SMTP TLS."""
    notif_cfg = (cfg or {}).get("notifications") or {}
    if notif_cfg.get("email_enabled") is False:
        return False, {}

    to_addr = os.environ.get("EMAIL_TO", "").strip()
    from_addr = os.environ.get("EMAIL_FROM", "").strip()
    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    brevo_key = os.environ.get("BREVO_API_KEY", "").strip()
    pref_provider = os.environ.get("EMAIL_PROVIDER", "").strip().lower()

    if pref_provider == "resend" or (resend_key and not pref_provider):
        if resend_key and from_addr and to_addr:
            return True, {
                "transport": "resend",
                "api_key": resend_key,
                "from_addr": from_addr,
                "to_addrs": [a.strip() for a in to_addr.split(",") if a.strip()],
            }
    if pref_provider == "brevo" or (brevo_key and not pref_provider):
        if brevo_key and from_addr and to_addr:
            return True, {
                "transport": "brevo",
                "api_key": brevo_key,
                "from_addr": from_addr,
                "to_addrs": [a.strip() for a in to_addr.split(",") if a.strip()],
            }

    host = os.environ.get("SMTP_HOST", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    from_addr = from_addr or user
    port_raw = os.environ.get("SMTP_PORT", "587").strip()
    if not (host and user and password and to_addr):
        return False, {}
    try:
        port = int(port_raw)
    except ValueError:
        return False, {}
    use_ssl = os.environ.get("SMTP_USE_SSL", "").strip().lower() in ("1", "true", "yes")
    return True, {
        "transport": "smtp",
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "from_addr": from_addr,
        "to_addrs": [a.strip() for a in to_addr.split(",") if a.strip()],
        "use_ssl": use_ssl,
    }


def ticket_expiration_ist(ticket, cfg):
    """Compute exact IST expiration datetime string for an approval ticket."""
    max_age = float((cfg or {}).get("max_candle_age_minutes", 90))
    candle_ts = ticket.get("candle_timestamp")
    if not candle_ts:
        return "N/A"
    try:
        c_utc = ensure_utc(datetime.datetime.fromisoformat(str(candle_ts).strip().replace("Z", "+00:00")))
        exp_ist = to_ist(c_utc + datetime.timedelta(minutes=max_age))
        after_t = parse_hhmm((cfg or {}).get("no_entries_after", "15:15"), "no_entries_after")
        if after_t is not None and ticket.get("side") == "BUY":
            cutoff_ist = datetime.datetime.combine(exp_ist.date(), after_t).replace(tzinfo=IST)
            if cutoff_ist < exp_ist:
                exp_ist = cutoff_ist
        return exp_ist.strftime("%Y-%m-%d %H:%M IST")
    except Exception:
        return "N/A"


def estimate_ticket_economics(ticket, cfg):
    """Compute estimated Zerodha Delivery & Intraday charges and expected net reward."""
    cm = (cfg or {}).get("cost_model")
    entry = float(ticket.get("entry") or 0.0)
    target = ticket.get("target")
    qty = int(ticket.get("quantity") or 0)
    side = str(ticket.get("side") or "BUY").upper()

    buy_val = round(qty * entry, 2)
    sell_est_px = float(target) if (target is not None and side == "BUY") else entry
    sell_val = round(qty * sell_est_px, 2)

    deliv_buy = estimate_trade_charges("BUY", buy_val, cm, trade_mode="DELIVERY", apply_dp=False)["total_charges_inr"]
    deliv_sell = estimate_trade_charges("SELL", sell_val, cm, trade_mode="DELIVERY", apply_dp=True)["total_charges_inr"]
    deliv_total = round(deliv_buy + deliv_sell, 2)

    intra_buy = estimate_trade_charges("BUY", buy_val, cm, trade_mode="INTRADAY", apply_dp=False)["total_charges_inr"]
    intra_sell = estimate_trade_charges("SELL", sell_val, cm, trade_mode="INTRADAY", apply_dp=False)["total_charges_inr"]
    intra_total = round(intra_buy + intra_sell, 2)

    if target is not None and side == "BUY":
        gross_reward = round((float(target) - entry) * qty, 2)
    else:
        gross_reward = 0.0

    return {
        "delivery_charges_inr": deliv_total,
        "intraday_charges_inr": intra_total,
        "gross_reward_inr": gross_reward,
        "net_reward_delivery_inr": round(gross_reward - deliv_total, 2),
        "net_reward_intraday_inr": round(gross_reward - intra_total, 2),
    }


def format_ticket_alert_text(ticket, cfg):
    """Build complete plain-text trade alert containing all required fields."""
    econ = estimate_ticket_economics(ticket, cfg)
    expires = ticket_expiration_ist(ticket, cfg)
    stop_txt = ("INR %.2f" % ticket["stop_loss"]) if ticket.get("stop_loss") is not None else "N/A"
    tgt_txt = ("INR %.2f" % ticket["target"]) if ticket.get("target") is not None else "N/A"
    rr_txt = ("1 : %.2f" % ticket["risk_reward_ratio"]) if ticket.get("risk_reward_ratio") is not None else "N/A"

    ai = ticket.get("ai_review") or {}
    if ai.get("status") == "OK":
        ai_block = (
            "AI Advisory (%s | Caution %s): %s | Event risks: %s | Note: %s"
            % (
                ai.get("provider", "ai"),
                ai.get("caution_level", "MEDIUM"),
                ai.get("plain_english_summary", ""),
                ai.get("event_risks", ""),
                ai.get("caution_note", ""),
            )
        )
    elif ai.get("status") == "FALLBACK":
        ai_block = "AI Advisory: Fallback (%s)" % ai.get("event_risks", "unavailable")
    else:
        ai_block = "AI Advisory: Disabled (deterministic analysis only)"

    lines = [
        "INDIA NSE PAPER TRADE ALERT (SIMULATED ONLY)",
        "Symbol          : %s (NSE CASH EQUITY)" % ticket["symbol"],
        "Direction       : %s" % ticket["side"],
        "Entry Price     : INR %.2f" % float(ticket["entry"]),
        "Stop-Loss       : %s" % stop_txt,
        "Target          : %s" % tgt_txt,
        "Quantity        : %d share(s) (Order Value: INR %.2f)" % (int(ticket["quantity"]), float(ticket["order_value_inr"])),
        "Planned Risk    : INR %.2f" % float(ticket.get("planned_risk_inr", 0.0)),
        "Reward/Risk     : %s" % rr_txt,
        "Zerodha Charges : Est. INR %.2f (Delivery incl. DP) | INR %.2f (Intraday)"
        % (econ["delivery_charges_inr"], econ["intraday_charges_inr"]),
        "Expected Net Rwd: INR %.2f (Delivery) | INR %.2f (Intraday) [Gross: INR %.2f]"
        % (econ["net_reward_delivery_inr"], econ["net_reward_intraday_inr"], econ["gross_reward_inr"]),
        "Candle (1h IST) : %s" % ticket.get("candle_timestamp"),
        "Tech Reason     : %s" % ticket.get("reason", ""),
        "AI Explanation  : %s" % ai_block,
        "Approval ID     : %s" % ticket["approval_id"],
        "Expires At      : %s" % expires,
        "Mode            : PAPER / SIMULATED ONLY (Live orders permanently disabled)",
    ]
    return "\n".join(lines)


def send_telegram_message(
    token,
    chat_id,
    text,
    *,
    reply_markup=None,
    timeout=15,
    urlopen_fn=None
):
    """Send one Telegram Bot message over HTTPS without ever exposing bot token in errors."""
    opener = urlopen_fn or urllib.request.urlopen
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    payload = {"chat_id": str(chat_id), "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener(req, timeout=timeout) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace"))
        if not isinstance(doc, dict) or not doc.get("ok"):
            raise NotificationError("Telegram API rejected sendMessage")
        return doc
    except NotificationError:
        raise
    except Exception as exc:
        raise NotificationError("Telegram send failed: %s" % _redact(exc, token)) from None


def send_email_message(smtp_cfg, subject, body, *, smtp_cls=None, urlopen_fn=None):
    """Send one plaintext email via HTTPS Email API (Resend/Brevo) or SMTP TLS."""
    transport = smtp_cfg.get("transport", "smtp")
    if transport == "resend":
        opener = urlopen_fn or urllib.request.urlopen
        api_key = smtp_cfg["api_key"]
        payload = json.dumps({
            "from": smtp_cfg["from_addr"],
            "to": smtp_cfg["to_addrs"],
            "subject": subject,
            "text": body,
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", "replace")
            return bool(raw)
        except Exception as exc:
            raise NotificationError("Resend email failed: %s" % _redact(exc, api_key)) from None

    if transport == "brevo":
        opener = urlopen_fn or urllib.request.urlopen
        api_key = smtp_cfg["api_key"]
        payload = json.dumps({
            "sender": {"email": smtp_cfg["from_addr"]},
            "to": [{"email": addr} for addr in smtp_cfg["to_addrs"]],
            "subject": subject,
            "textContent": body,
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=payload,
            headers={"api-key": api_key, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", "replace")
            return bool(raw)
        except Exception as exc:
            raise NotificationError("Brevo email failed: %s" % _redact(exc, api_key)) from None

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_cfg["from_addr"]
    msg["To"] = ", ".join(smtp_cfg["to_addrs"])
    msg.set_content(body)

    context = ssl.create_default_context()
    host = smtp_cfg["host"]
    port = int(smtp_cfg["port"])
    try:
        if smtp_cfg.get("use_ssl") or port == 465:
            cls = smtp_cls or smtplib.SMTP_SSL
            with cls(host, port, timeout=15, context=context) as server:
                server.login(smtp_cfg["user"], smtp_cfg["password"])
                server.send_message(msg)
        else:
            cls = smtp_cls or smtplib.SMTP
            with cls(host, port, timeout=15) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(smtp_cfg["user"], smtp_cfg["password"])
                server.send_message(msg)
        return True
    except Exception as exc:
        raise NotificationError("Email send failed: %s" % _redact(exc, smtp_cfg.get("password"))) from None


def _ticket_inline_keyboard(approval_id):
    return {
        "inline_keyboard": [
            [
                {"text": "APPROVE YES", "callback_data": "APPROVE:%s" % approval_id},
                {"text": "REJECT NO", "callback_data": "REJECT:%s" % approval_id},
            ]
        ]
    }


def dispatch_ticket_notifications(
    ticket,
    paths,
    cfg,
    *,
    urlopen_fn=None,
    smtp_cls=None,
    log_fn=None
):
    """Send Telegram and Email alerts for `ticket` with independent per-channel dedupe."""
    aid = ticket["approval_id"]
    tg_on, tg_token, tg_chat, _ = telegram_settings(cfg)
    em_on, em_cfg = email_settings(cfg)

    result = {"approval_id": aid, "telegram": "skipped", "email": "skipped", "errors": []}
    text = format_ticket_alert_text(ticket, cfg)

    # Check current notification flags under lock
    def _read_flags():
        doc = read_json_safe(paths.signals_path, default={"signals": [], "tickets": [], "emitted_keys": []})
        for t in doc.get("tickets", []):
            if t.get("approval_id") == aid:
                return bool(t.get("notified_telegram")), bool(t.get("notified_email"))
        return bool(ticket.get("notified_telegram")), bool(ticket.get("notified_email"))

    sent_tg, sent_em = with_file_lock(paths.signals_path, _read_flags)

    # Telegram channel (independent)
    if tg_on and not sent_tg:
        try:
            resp = send_telegram_message(
                tg_token,
                tg_chat,
                text,
                reply_markup=_ticket_inline_keyboard(aid),
                urlopen_fn=urlopen_fn,
            )
            msg_id = (resp.get("result") or {}).get("message_id")
            _mark_ticket_notified(paths.signals_path, aid, channel="telegram", message_id=msg_id)
            ticket["notified_telegram"] = True
            result["telegram"] = "sent"
        except NotificationError as exc:
            result["telegram"] = "failed"
            result["errors"].append(str(exc))
            if log_fn:
                log_fn("ERROR", str(exc))
    elif sent_tg:
        result["telegram"] = "already_sent"

    # Email channel (independent - still runs even if Telegram failed)
    if em_on and not sent_em:
        subj = "[PAPER ALERT] %s %s %d share(s) @ INR %.2f (%s)" % (
            ticket["side"], ticket["symbol"], int(ticket["quantity"]), float(ticket["entry"]), aid
        )
        try:
            send_email_message(em_cfg, subj, text, smtp_cls=smtp_cls, urlopen_fn=urlopen_fn)
            _mark_ticket_notified(paths.signals_path, aid, channel="email")
            ticket["notified_email"] = True
            result["email"] = "sent"
        except NotificationError as exc:
            result["email"] = "failed"
            result["errors"].append(str(exc))
            if log_fn:
                log_fn("ERROR", str(exc))
    elif sent_em:
        result["email"] = "already_sent"

    return result


def _mark_ticket_notified(signals_path, approval_id, *, channel, message_id=None):
    def _update():
        doc = read_json_safe(signals_path, default={"signals": [], "tickets": [], "emitted_keys": []})
        if not isinstance(doc, dict):
            return
        for t in doc.get("tickets", []):
            if t.get("approval_id") == approval_id:
                if channel == "telegram":
                    t["notified_telegram"] = True
                    t["notified_telegram_at_ist"] = ist_iso(utc_now())
                    if message_id is not None:
                        t["telegram_message_id"] = message_id
                elif channel == "email":
                    t["notified_email"] = True
                    t["notified_email_at_ist"] = ist_iso(utc_now())
        atomic_write_json(signals_path, doc)

    with_file_lock(signals_path, _update)


def broadcast_notice(
    subject,
    body,
    cfg,
    *,
    urlopen_fn=None,
    smtp_cls=None,
    send_telegram=True,
    send_email=True,
    log_fn=None
):
    """Send a lifecycle notice (startup, confirmation, EOD summary, outage) over configured channels."""
    out = {"telegram": "skipped", "email": "skipped", "errors": []}
    tg_on, tg_token, tg_chat, _ = telegram_settings(cfg)
    em_on, em_cfg = email_settings(cfg)

    if send_telegram and tg_on:
        try:
            send_telegram_message(tg_token, tg_chat, "%s\n\n%s" % (subject, body), urlopen_fn=urlopen_fn)
            out["telegram"] = "sent"
        except NotificationError as exc:
            out["telegram"] = "failed"
            out["errors"].append(str(exc))
            if log_fn:
                log_fn("ERROR", str(exc))

    if send_email and em_on:
        try:
            send_email_message(em_cfg, subject, body, smtp_cls=smtp_cls, urlopen_fn=urlopen_fn)
            out["email"] = "sent"
        except NotificationError as exc:
            out["email"] = "failed"
            out["errors"].append(str(exc))
            if log_fn:
                log_fn("ERROR", str(exc))

    return out


def dispatch_lifecycle_notice(
    notice_key,
    subject,
    body,
    cfg,
    *,
    read_channels_fn,
    mark_channel_fn,
    send_telegram=True,
    send_email=True,
    urlopen_fn=None,
    smtp_cls=None,
    log_fn=None
):
    """Deliver a lifecycle notice with per-channel confirmation tracking and safe retries.

    Never marks a channel as delivered before the provider confirms success.
    Failed channels are retried on subsequent calls without duplicating channels
    that already succeeded.
    """
    tg_on, tg_token, tg_chat, _ = telegram_settings(cfg)
    em_on, em_cfg = email_settings(cfg)
    delivered = dict(read_channels_fn(notice_key) or {})
    tg_done = bool(delivered.get("telegram"))
    em_done = bool(delivered.get("email"))

    out = {"telegram": "skipped", "email": "skipped", "errors": [], "status": "skipped"}
    active_targets = []

    if send_telegram and tg_on:
        active_targets.append("telegram")
        if tg_done:
            out["telegram"] = "already_sent"
        else:
            try:
                send_telegram_message(tg_token, tg_chat, "%s\n\n%s" % (subject, body), urlopen_fn=urlopen_fn)
                mark_channel_fn(notice_key, "telegram")
                out["telegram"] = "sent"
            except NotificationError as exc:
                out["telegram"] = "failed"
                out["errors"].append(str(exc))
                if log_fn:
                    log_fn("ERROR", str(exc))

    if send_email and em_on:
        active_targets.append("email")
        if em_done:
            out["email"] = "already_sent"
        else:
            try:
                send_email_message(em_cfg, subject, body, smtp_cls=smtp_cls, urlopen_fn=urlopen_fn)
                mark_channel_fn(notice_key, "email")
                out["email"] = "sent"
            except NotificationError as exc:
                out["email"] = "failed"
                out["errors"].append(str(exc))
                if log_fn:
                    log_fn("ERROR", str(exc))

    if not active_targets:
        out["status"] = "skipped"
    elif any(out[c] == "failed" for c in active_targets):
        out["status"] = "partial" if any(out[c] in ("sent", "already_sent") for c in active_targets) else "failed"
    elif all(out[c] == "already_sent" for c in active_targets):
        out["status"] = "already_sent"
    else:
        out["status"] = "sent"
    return out


def json_notice_callbacks(json_path, field, lock_fn, read_fn, write_fn, max_entries=200):
    """Build locked read/mark callbacks for per-channel notice state stored in JSON."""

    def _read(notice_key):
        def _do():
            doc = read_fn(json_path, default={}) or {}
            bucket = doc.get(field)
            if isinstance(bucket, dict):
                entry = bucket.get(notice_key)
                if isinstance(entry, dict):
                    return {"telegram": bool(entry.get("telegram")), "email": bool(entry.get("email"))}
            elif isinstance(bucket, list) and notice_key in bucket:
                return {"telegram": True, "email": True}
            return {"telegram": False, "email": False}

        return lock_fn(json_path, _do)

    def _mark(notice_key, channel):
        def _do():
            doc = read_fn(json_path, default={}) or {}
            raw_bucket = doc.get(field)
            if isinstance(raw_bucket, dict):
                bucket = dict(raw_bucket)
            elif isinstance(raw_bucket, list):
                bucket = {str(k): {"telegram": True, "email": True} for k in raw_bucket}
            else:
                bucket = {}
            entry = dict(bucket.get(notice_key) or {})
            entry[str(channel)] = True
            bucket.pop(notice_key, None)
            bucket[notice_key] = entry
            if len(bucket) > int(max_entries):
                excess = len(bucket) - int(max_entries)
                for old_k in list(bucket.keys())[:excess]:
                    bucket.pop(old_k, None)
            doc[field] = bucket
            write_fn(json_path, doc)

        return lock_fn(json_path, _do)

    return _read, _mark


def notify_decision_confirmation(outcome_dict, ticket, cfg, *, urlopen_fn=None, smtp_cls=None, log_fn=None):
    """Notify user via Telegram and Email after YES simulation or NO rejection."""
    outcome = outcome_dict.get("outcome")
    if outcome == "APPROVED_SIMULATED":
        tr = outcome_dict["trade_record"]
        pf = outcome_dict["portfolio"]
        subject = "[PAPER SIMULATED] %s %d %s @ INR %.2f" % (
            tr["side"], tr["qty"], tr["symbol"], tr["price"]
        )
        body = "\n".join([
            "Trade ID    : %s" % tr["trade_id"],
            "Approval ID : %s" % ticket["approval_id"],
            "Order       : %s %d %s @ INR %.2f (Gross: INR %.2f)"
            % (tr["side"], tr["qty"], tr["symbol"], tr["price"], tr["gross_value"]),
            "Charges     : INR %.2f | Slippage: INR %.2f"
            % (tr.get("charges_inr", 0.0), tr.get("slippage_inr", 0.0)),
            "Cash After  : INR %.2f | Net Realized P&L: INR %+.2f"
            % (pf["cash"], pf.get("net_realized_pnl", 0.0)),
            "Status      : PAPER / SIMULATED ONLY (No real broker order)",
        ])
    elif outcome == "REJECTED":
        subject = "[PAPER REJECTED] %s %d %s (%s)" % (
            ticket["side"], ticket["quantity"], ticket["symbol"], ticket["approval_id"]
        )
        body = "Approval ID %s was rejected. Paper portfolio cash and positions remain unchanged." % ticket["approval_id"]
    else:
        subject = "[PAPER BLOCKED] %s %s (%s)" % (ticket["side"], ticket["symbol"], ticket["approval_id"])
        body = str(outcome_dict.get("error") or "Execution blocked by risk/freshness validation.")
    return broadcast_notice(subject, body, cfg, urlopen_fn=urlopen_fn, smtp_cls=smtp_cls, log_fn=log_fn)


def format_open_positions_update(portfolio, latest_prices, signals, now_utc=None):
    """Build a concise stop-loss, target, and mark-to-market summary for open positions."""
    positions = (portfolio or {}).get("positions") or []
    if not positions:
        return None
    ts_str = ist_iso(ensure_utc(now_utc) if now_utc is not None else utc_now())
    sig_by_sym = {str(s.get("symbol", "")).upper(): s for s in (signals or []) if isinstance(s, dict)}
    lines = ["OPEN NSE PAPER POSITIONS (%s)" % ts_str]
    for pos in positions:
        sym = str(pos.get("symbol", "")).upper()
        qty = int(pos.get("qty", 0))
        if qty <= 0:
            continue
        avg = float(pos.get("avg_entry_price", 0.0))
        mark = float((latest_prices or {}).get(sym) or avg)
        unrl = round((mark - avg) * qty, 2)
        sl = pos.get("stop_loss")
        tgt = pos.get("target")
        sl_txt = "INR %.2f (%.2f%% away)" % (float(sl), ((mark - float(sl)) / mark) * 100.0) if sl and mark > 0 else "-"
        tgt_txt = "INR %.2f (%.2f%% away)" % (float(tgt), ((float(tgt) - mark) / mark) * 100.0) if tgt and mark > 0 else "-"
        sig = sig_by_sym.get(sym) or {}
        action_note = sig.get("action", "HOLD")
        if action_note == "SELL":
            action_note = "SELL SIGNAL TRIGGERED (%s)" % sig.get("reason", "exit rule")
        else:
            action_note = "HOLD (%s)" % sig.get("reason", "within SL/target bounds")
        lines.extend([
            "%s: qty=%d | avg=INR %.2f | mark=INR %.2f | unrl=INR %+.2f" % (sym, qty, avg, mark, unrl),
            "  Stop-Loss: %s | Target: %s" % (sl_txt, tgt_txt),
            "  Status   : %s" % action_note,
        ])
    lines.append("Mode: PAPER / SIMULATED ONLY (No live broker orders)")
    return "\n".join(lines)
