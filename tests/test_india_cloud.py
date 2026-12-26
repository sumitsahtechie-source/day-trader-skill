"""Automated tests for India NSE cloud automation, Telegram/Email alerts, AI review, and recovery."""

import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests.test_india_trading import (
    _bullish_breakout_specs,
    _make_yahoo_v8_payload,
    _sideways_specs,
)
from trader.india.ai_reviewer import is_ai_enabled, review_signal
from trader.india.calendar_nse import IST, parse_now
from trader.india.cli import main as india_cli_main
from trader.india.config import DEFAULT_CONFIG, IndiaConfigError, IndiaPaths, load_config
from trader.india.market_data import OfflineIndiaProvider, YahooIndiaProvider
from trader.india.notifier import (
    NotificationError,
    dispatch_ticket_notifications,
    format_ticket_alert_text,
)
from trader.india.portfolio import (
    PortfolioError,
    apply_paper_trade,
    default_portfolio,
    load_portfolio,
)
from trader.india.scanner import recover_pending_tickets, run_scheduler, scan_once
from trader.india.telegram_bot import handle_update, is_scanner_paused, poll_once, set_scanner_paused


class _FakeHTTPResponse(object):
    def __init__(self, body_dict):
        self._raw = json.dumps(body_dict).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeSMTP(object):
    sent_messages = []
    fail_next = False

    def __init__(self, host, port, timeout=15, context=None):
        self.host = host
        self.port = port
        self.logged_in = None

    def ehlo(self):
        return (250, b"OK")

    def starttls(self, context=None):
        return (220, b"Ready")

    def login(self, user, password):
        if _FakeSMTP.fail_next:
            raise OSError("Simulated SMTP auth/network outage")
        self.logged_in = (user, password)

    def send_message(self, msg):
        if _FakeSMTP.fail_next:
            raise OSError("Simulated SMTP send failure")
        _FakeSMTP.sent_messages.append({
            "subject": msg["Subject"],
            "from": msg["From"],
            "to": msg["To"],
            "body": msg.get_content(),
        })

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class CloudNotificationsAndTelegramTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "offline_data"
        self.data_dir.mkdir()
        self.runtime_dir = self.root / "cloud_runtime"
        self.paths = IndiaPaths(self.runtime_dir)
        self.paths.ensure_state_dir()

        self.cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        self.cfg["scan_grace_seconds"] = 20.0
        self.paths.config_path.write_text(json.dumps(self.cfg, indent=2), encoding="utf-8")
        self.paths.portfolio_path.write_text(json.dumps(default_portfolio(50000.0), indent=2), encoding="utf-8")

        for sym, specs in (
            ("RELIANCE", _bullish_breakout_specs(1300.0)),
            ("TCS", _sideways_specs(2600.0)),
            ("INFY", _sideways_specs(1200.0)),
            ("HDFCBANK", _sideways_specs(860.0)),
        ):
            (self.data_dir / ("%s.NS.json" % sym)).write_text(
                json.dumps(_make_yahoo_v8_payload(sym, specs)), encoding="utf-8"
            )
        self.provider = OfflineIndiaProvider(self.data_dir)
        _FakeSMTP.sent_messages = []
        _FakeSMTP.fail_next = False

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123456:FAKE_SECRET_TOKEN",
                "TELEGRAM_CHAT_ID": "99887766",
                "TELEGRAM_USER_ID": "11223344",
                "SMTP_HOST": "smtp.example.com",
                "SMTP_PORT": "587",
                "SMTP_USER": "bot@example.com",
                "SMTP_PASS": "secret_smtp_pass",
                "EMAIL_FROM": "bot@example.com",
                "EMAIL_TO": "trader@example.com",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_telegram_and_email_delivery_fields_and_dedupe(self):
        now = parse_now("2026-12-07 10:20")
        tg_calls = []

        def fake_urlopen(req, timeout=15):
            body = json.loads(req.data.decode("utf-8"))
            tg_calls.append({"url": req.full_url, "body": body})
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 42}})

        rec = scan_once(
            self.paths,
            self.provider,
            cfg=self.cfg,
            now_utc=now,
            slot_label="2026-12-07 10:15",
            notify=True,
            notify_urlopen_fn=fake_urlopen,
            smtp_cls=_FakeSMTP,
        )
        self.assertEqual(len(rec["tickets_created"]), 1)
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(len(_FakeSMTP.sent_messages), 1)

        msg_text = tg_calls[0]["body"]["text"]
        for expected in (
            "RELIANCE",
            "BUY",
            "Entry Price",
            "Stop-Loss",
            "Target",
            "Quantity",
            "Planned Risk",
            "Reward/Risk",
            "Zerodha Charges",
            "Expected Net Rwd",
            "Tech Reason",
            "AI Explanation",
            "Approval ID",
            "Expires At",
        ):
            self.assertIn(expected, msg_text)

        buttons = tg_calls[0]["body"]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(buttons[0]["text"], "APPROVE YES")
        self.assertEqual(buttons[1]["text"], "REJECT NO")
        self.assertTrue(buttons[0]["callback_data"].startswith("APPROVE:IND-"))
        self.assertEqual(msg_text.strip(), _FakeSMTP.sent_messages[0]["body"].strip())

        # Calling dispatch again on same ticket must NOT duplicate Telegram or Email
        sig_doc = json.loads(self.paths.signals_path.read_text(encoding="utf-8"))
        ticket = sig_doc["tickets"][0]
        res2 = dispatch_ticket_notifications(
            ticket, self.paths, self.cfg, urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP
        )
        self.assertEqual(res2["telegram"], "already_sent")
        self.assertEqual(res2["email"], "already_sent")
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(len(_FakeSMTP.sent_messages), 1)

    def test_independent_channel_failure_and_recovery_retry(self):
        now = parse_now("2026-12-07 10:20")
        tg_calls = []

        def failing_tg_urlopen(req, timeout=15):
            raise OSError("Telegram API unreachable with 123456:FAKE_SECRET_TOKEN")

        rec = scan_once(
            self.paths,
            self.provider,
            cfg=self.cfg,
            now_utc=now,
            slot_label="2026-12-07 10:15",
            notify=True,
            notify_urlopen_fn=failing_tg_urlopen,
            smtp_cls=_FakeSMTP,
        )
        self.assertEqual(len(rec["tickets_created"]), 1)
        # Email still succeeded even though Telegram failed
        self.assertEqual(len(_FakeSMTP.sent_messages), 1)
        # Token must be redacted in logs
        log_txt = self.paths.log_path.read_text(encoding="utf-8")
        self.assertNotIn("123456:FAKE_SECRET_TOKEN", log_txt)
        self.assertIn("[REDACTED]", log_txt)

        # Restart recovery retries ONLY failed Telegram channel without duplicating Email
        def working_tg_urlopen(req, timeout=15):
            body = json.loads(req.data.decode("utf-8"))
            tg_calls.append(body)
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 99}})

        pending = recover_pending_tickets(
            self.paths, cfg=self.cfg, now_utc=now, notify=True,
            notify_urlopen_fn=working_tg_urlopen, smtp_cls=_FakeSMTP,
        )
        self.assertEqual(len(pending), 1)
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(len(_FakeSMTP.sent_messages), 1)
        # Notification retries must never execute or create duplicate paper orders
        self.assertFalse(self.paths.ledger_path.exists())
        self.assertEqual(load_portfolio(self.paths.portfolio_path)["trade_history"], [])

    def test_unauthorized_telegram_callback_and_message_rejected(self):
        now = parse_now("2026-12-07 10:20")
        tg_calls = []

        def fake_urlopen(req, timeout=15):
            tg_calls.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 10}})

        rec = scan_once(
            self.paths, self.provider, cfg=self.cfg, now_utc=now, slot_label="2026-12-07 10:15"
        )
        aid = rec["tickets_created"][0]

        # Wrong user_id even with matching chat_id
        bad_cb = {
            "update_id": 1,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": 9999999},
                "message": {"message_id": 10, "chat": {"id": 99887766}},
                "data": "APPROVE:%s" % aid,
            },
        }
        res = handle_update(bad_cb, self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP)
        self.assertEqual(res["status"], "unauthorized")
        self.assertFalse(self.paths.ledger_path.exists())
        self.assertEqual(load_portfolio(self.paths.portfolio_path)["cash"], 50000.0)

        # Wrong chat_id with matching user_id
        bad_msg = {
            "update_id": 2,
            "message": {"from": {"id": 11223344}, "chat": {"id": 55555}, "text": "/approve %s" % aid},
        }
        res2 = handle_update(bad_msg, self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP)
        self.assertEqual(res2["status"], "unauthorized")
        self.assertFalse(self.paths.ledger_path.exists())

    def test_telegram_yes_approval_duplicate_and_reconciliation(self):
        now = parse_now("2026-12-07 10:20")
        tg_calls = []

        def fake_urlopen(req, timeout=15):
            tg_calls.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 55}})

        rec = scan_once(
            self.paths, self.provider, cfg=self.cfg, now_utc=now, slot_label="2026-12-07 10:15",
            notify=True, notify_urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP,
        )
        aid = rec["tickets_created"][0]

        upd = {
            "update_id": 101,
            "callback_query": {
                "id": "cb-yes",
                "from": {"id": 11223344},
                "message": {"message_id": 55, "chat": {"id": 99887766}},
                "data": "APPROVE:%s" % aid,
            },
        }
        res = handle_update(upd, self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP)
        self.assertEqual(res["status"], "APPROVED_SIMULATED")

        pf = load_portfolio(self.paths.portfolio_path)
        ledger = json.loads(self.paths.ledger_path.read_text(encoding="utf-8"))
        self.assertEqual(len(ledger["orders"]), 1)
        self.assertEqual(len(pf["trade_history"]), 1)
        tr = pf["trade_history"][0]
        self.assertGreater(tr["charges_inr"], 0.0)
        self.assertEqual(pf["cash"], round(50000.0 - tr["gross_value"] - tr["charges_inr"], 2))
        # Confirmation sent on both Telegram & Email
        self.assertEqual(len(_FakeSMTP.sent_messages), 2)
        self.assertIn("[PAPER SIMULATED]", _FakeSMTP.sent_messages[-1]["subject"])

        # Duplicate callback for same approval_id must NOT re-execute
        res_dup = handle_update(upd, self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP)
        self.assertEqual(res_dup["status"], "ALREADY_DECIDED")
        self.assertEqual(len(json.loads(self.paths.ledger_path.read_text(encoding="utf-8"))["orders"]), 1)

    def test_telegram_no_rejection_and_expired_approval(self):
        now = parse_now("2026-12-07 10:20")

        def fake_urlopen(req, timeout=15):
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 60}})

        rec = scan_once(self.paths, self.provider, cfg=self.cfg, now_utc=now, slot_label="2026-12-07 10:15")
        aid = rec["tickets_created"][0]

        # Test expired approval (2 hours later > 90 min)
        late = parse_now("2026-12-07 12:20")
        yes_upd = {
            "update_id": 201,
            "callback_query": {
                "id": "cb-exp",
                "from": {"id": 11223344},
                "message": {"message_id": 60, "chat": {"id": 99887766}},
                "data": "APPROVE:%s" % aid,
            },
        }
        exp_res = handle_update(yes_upd, self.paths, self.cfg, now_utc=late, urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP)
        self.assertEqual(exp_res["status"], "EXPIRED")
        self.assertFalse(self.paths.ledger_path.exists())

        # Fresh ticket rejected via NO callback
        d2 = self.root / "cloud_no"
        p2 = IndiaPaths(d2)
        p2.ensure_state_dir()
        p2.config_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        p2.portfolio_path.write_text(json.dumps(default_portfolio(50000.0)), encoding="utf-8")
        rec2 = scan_once(p2, self.provider, cfg=self.cfg, now_utc=now, slot_label="2026-12-07 10:15")
        aid2 = rec2["tickets_created"][0]

        no_upd = {
            "update_id": 202,
            "callback_query": {
                "id": "cb-no",
                "from": {"id": 11223344},
                "message": {"message_id": 61, "chat": {"id": 99887766}},
                "data": "REJECT:%s" % aid2,
            },
        }
        no_res = handle_update(no_upd, p2, self.cfg, now_utc=now, urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP)
        self.assertEqual(no_res["status"], "REJECTED")
        self.assertFalse(p2.ledger_path.exists())
        self.assertEqual(load_portfolio(p2.portfolio_path)["cash"], 50000.0)
        self.assertEqual(load_portfolio(p2.portfolio_path)["positions"], [])


class CloudAiSchedulerAndSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = IndiaPaths(self.root / "rt")
        self.paths.ensure_state_dir()
        self.cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        self.cfg["scan_grace_seconds"] = 20.0
        self.paths.config_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.paths.portfolio_path.write_text(json.dumps(default_portfolio(50000.0)), encoding="utf-8")
        _FakeSMTP.sent_messages = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_ai_disabled_without_key_and_cannot_modify_trade_params_or_fail_scan(self):
        sig = {
            "symbol": "RELIANCE",
            "action": "BUY",
            "entry": 1340.0,
            "stop_loss": 1320.0,
            "target": 1380.0,
            "quantity": 12,
            "planned_risk_inr": 240.0,
            "risk_reward_ratio": 2.0,
            "timeframe": "1h",
            "candle_timestamp": "2026-12-07T10:15:00+05:30",
            "reason": "1h breakout",
            "risk_status": "PASS",
        }
        with mock.patch.dict(os.environ, {"AI_REVIEW_ENABLED": "", "GEMINI_API_KEY": ""}, clear=False):
            self.assertFalse(is_ai_enabled(self.cfg)[0])
            res = review_signal(sig, self.cfg, headlines=[])
            self.assertEqual(res["status"], "DISABLED")

        # Enable AI, simulate timeout/network error -> clean fallback
        ai_cfg = json.loads(json.dumps(self.cfg))
        ai_cfg["ai_review"] = {"enabled": True, "provider": "gemini", "model": "gemini-2.5-flash", "timeout_seconds": 1}

        def timeout_urlopen(req, timeout=5):
            raise TimeoutError("AI API timed out")

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key-never-logged"}, clear=False):
            fb = review_signal(sig, ai_cfg, headlines=["Reliance Q3 update"], urlopen_fn=timeout_urlopen)
            self.assertEqual(fb["status"], "FALLBACK")
            self.assertNotIn("fake-key-never-logged", json.dumps(fb))

        # AI returns response trying to alter entry/qty -> signal fields stay untouched!
        def sneaky_ai_urlopen(req, timeout=5):
            return _FakeHTTPResponse({
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": json.dumps({
                                "plain_english_summary": "Breakout above 3-bar high.",
                                "event_risks": "None observed",
                                "market_condition_notes": "Moderate ATR",
                                "caution_level": "LOW",
                                "caution_note": "Keep strict stop.",
                                "entry": 9999.0,
                                "quantity": 500,
                            })
                        }]
                    }
                }]
            })

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key-never-logged"}, clear=False):
            ok_rev = review_signal(sig, ai_cfg, headlines=[], urlopen_fn=sneaky_ai_urlopen)
            self.assertEqual(ok_rev["status"], "OK")
            self.assertNotIn("entry", ok_rev)
            self.assertNotIn("quantity", ok_rev)
            self.assertEqual((sig["entry"], sig["quantity"]), (1340.0, 12))

    def test_cloud_scheduler_grace_delay_eod_summary_outage_and_poll_offset(self):
        data_dir = self.root / "data"
        data_dir.mkdir()
        for sym, specs in (
            ("RELIANCE", _bullish_breakout_specs(1300.0)),
            ("TCS", _sideways_specs(2600.0)),
            ("INFY", _sideways_specs(1200.0)),
            ("HDFCBANK", _sideways_specs(860.0)),
        ):
            (data_dir / ("%s.NS.json" % sym)).write_text(
                json.dumps(_make_yahoo_v8_payload(sym, specs)), encoding="utf-8"
            )

        tg_sent = []

        def fake_tg_urlopen(req, timeout=15):
            body = json.loads(req.data.decode("utf-8"))
            if req.full_url.endswith("/getUpdates"):
                return _FakeHTTPResponse({"ok": True, "result": []})
            tg_sent.append(body)
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 70 + len(tg_sent)}})

        env = mock.patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:ABC",
                "TELEGRAM_CHAT_ID": "99887766",
                "TELEGRAM_USER_ID": "11223344",
                "SMTP_HOST": "smtp.example.com",
                "SMTP_PORT": "587",
                "SMTP_USER": "bot@example.com",
                "SMTP_PASS": "pass",
                "EMAIL_FROM": "bot@example.com",
                "EMAIL_TO": "trader@example.com",
            },
            clear=False,
        )
        # Advance clock from 10:15:00 (inside 20s grace delay!) -> 10:15:25 -> 15:35 IST
        current = [parse_now("2026-12-07 10:15:00")]

        def adv_sleep(s):
            current[0] = current[0] + datetime.timedelta(seconds=float(s))

        with env:
            buf = io.StringIO()
            with redirect_stdout(buf):
                run_scheduler(
                    self.paths,
                    OfflineIndiaProvider(data_dir),
                    cfg=self.cfg,
                    now_fn=lambda: current[0],
                    sleep_fn=adv_sleep,
                    out_fn=print,
                    interactive=False,
                    max_cycles=6,
                    install_signals=False,
                    cloud=True,
                    notify=True,
                    notify_urlopen_fn=fake_tg_urlopen,
                    smtp_cls=_FakeSMTP,
                )

        scans_doc = json.loads(self.paths.scans_path.read_text(encoding="utf-8"))
        # At 10:15:00 (inside 20s grace delay), first completed candle 10:15 is not yet due;
        # scanner waits past 10:15:20, then scans 10:15..15:15 (all 6 completed 1h candles).
        self.assertEqual(
            scans_doc["processed_slots"],
            [
                "2026-12-07 10:15",
                "2026-12-07 11:15",
                "2026-12-07 12:15",
                "2026-12-07 13:15",
                "2026-12-07 14:15",
                "2026-12-07 15:15",
            ],
        )
        # Verify startup notice + RELIANCE trade alert sent (and no duplicate alerts across 6 scans)
        self.assertTrue(any("[STARTUP]" in m["text"] for m in tg_sent))
        trade_alerts = [m for m in tg_sent if "INDIA NSE PAPER TRADE ALERT" in m["text"]]
        self.assertEqual(len(trade_alerts), 1)

        # Outage alert when Yahoo fails with HTTP 403/429
        def failing_yahoo(req, timeout=15):
            raise OSError("HTTP 403 Forbidden")

        d_out = self.root / "outage_rt"
        p_out = IndiaPaths(d_out)
        p_out.ensure_state_dir()
        p_out.config_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        p_out.portfolio_path.write_text(json.dumps(default_portfolio(50000.0)), encoding="utf-8")
        with env:
            tg_sent.clear()
            scan_once(
                p_out,
                YahooIndiaProvider(urlopen_fn=failing_yahoo, sleep_fn=lambda _: None),
                cfg=self.cfg,
                now_utc=parse_now("2026-12-07 10:20"),
                slot_label="2026-12-07 10:15",
                notify=True,
                notify_urlopen_fn=fake_tg_urlopen,
                smtp_cls=_FakeSMTP,
            )
        self.assertTrue(any("[OUTAGE]" in m["text"] for m in tg_sent))

    def test_corrupt_portfolio_never_silently_overwritten_and_poll_offset_persisted(self):
        # Corrupt existing portfolio.json -> CLI refuses to overwrite it
        self.paths.portfolio_path.write_text("{corrupt json", encoding="utf-8")
        rc = india_cli_main(["--base-dir", str(self.paths.base_dir), "portfolio"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.paths.portfolio_path.read_text(encoding="utf-8"), "{corrupt json")

        # Telegram poll_once persists offset so restart never replays update_id 500
        self.paths.portfolio_path.write_text(json.dumps(default_portfolio(50000.0)), encoding="utf-8")
        env = mock.patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_CHAT_ID": "99887766", "TELEGRAM_USER_ID": "11223344"},
            clear=False,
        )
        seen_offsets = []

        def fake_poll_urlopen(req, timeout=15):
            body = json.loads(req.data.decode("utf-8"))
            if req.full_url.endswith("/getUpdates"):
                seen_offsets.append(body.get("offset"))
                return _FakeHTTPResponse({
                    "ok": True,
                    "result": [{
                        "update_id": 500,
                        "message": {"from": {"id": 11223344}, "chat": {"id": 99887766}, "text": "/status"},
                    }] if body.get("offset") == 0 else [],
                })
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 1}})

        with env:
            poll_once(self.paths, self.cfg, urlopen_fn=fake_poll_urlopen)
            poll_once(self.paths, self.cfg, urlopen_fn=fake_poll_urlopen)

        self.assertEqual(seen_offsets, [0, 501])
        tg_state = json.loads(self.paths.telegram_state_path.read_text(encoding="utf-8"))
        self.assertEqual(tg_state["last_update_id"], 501)

    def _make_offline_provider(self):
        data_dir = self.root / "offline_data_extra"
        data_dir.mkdir(exist_ok=True)
        for sym, specs in (
            ("RELIANCE", _bullish_breakout_specs(1300.0)),
            ("TCS", _sideways_specs(2600.0)),
            ("INFY", _sideways_specs(1200.0)),
            ("HDFCBANK", _sideways_specs(860.0)),
        ):
            (data_dir / ("%s.NS.json" % sym)).write_text(
                json.dumps(_make_yahoo_v8_payload(sym, specs)), encoding="utf-8"
            )
        return OfflineIndiaProvider(data_dir)

    def test_mobile_commands_start_signals_history_status_portfolio_and_pause_resume(self):
        now = parse_now("2026-12-07 10:20")
        provider = self._make_offline_provider()
        tg_sent = []

        def fake_urlopen(req, timeout=15):
            body = json.loads(req.data.decode("utf-8"))
            if req.full_url.endswith("/getUpdates"):
                return _FakeHTTPResponse({"ok": True, "result": []})
            tg_sent.append(body)
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 200 + len(tg_sent)}})

        env = mock.patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:ABC",
                "TELEGRAM_CHAT_ID": "99887766",
                "TELEGRAM_USER_ID": "11223344",
                "SMTP_HOST": "smtp.example.com",
                "SMTP_PORT": "587",
                "SMTP_USER": "bot@example.com",
                "SMTP_PASS": "pass",
                "EMAIL_FROM": "bot@example.com",
                "EMAIL_TO": "trader@example.com",
            },
            clear=False,
        )
        with env:
            # Scan -> 1 RELIANCE BUY pending ticket, then /start, /status, /portfolio, /signals, /history
            rec = scan_once(
                self.paths, provider, cfg=self.cfg, now_utc=now,
                slot_label="2026-12-07 10:15", notify=True,
                notify_urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP,
            )
            aid = rec["tickets_created"][0]

            # Approve the trade so /portfolio (open pos) and /history (1 trade) have real entries
            cb_yes = {
                "update_id": 101,
                "callback_query": {
                    "id": "cb-yes",
                    "from": {"id": 11223344},
                    "message": {"chat": {"id": 99887766}, "message_id": 201},
                    "data": "APPROVE:%s" % aid,
                },
            }
            yes_res = handle_update(cb_yes, self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen, smtp_cls=_FakeSMTP)
            self.assertEqual(yes_res["status"], "APPROVED_SIMULATED")

            # Unauthorized /pause and /signals must be rejected without changing pause state
            for bad_cmd in ("/start", "/signals", "/history", "/pause", "/resume"):
                bad_upd = {"update_id": 102, "message": {"chat": {"id": 99887766}, "from": {"id": 5555}, "text": bad_cmd}}
                r_bad = handle_update(bad_upd, self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen)
                self.assertEqual(r_bad["status"], "unauthorized")
            self.assertFalse(is_scanner_paused(self.paths))

            for cmd_txt in ("/start", "/status", "/portfolio", "/signals", "/history"):
                upd = {"update_id": 110, "message": {"chat": {"id": 99887766}, "from": {"id": 11223344}, "text": cmd_txt}}
                res = handle_update(upd, self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen)
                self.assertEqual(res["status"], "info_replied")

            texts = [m["text"] for m in tg_sent if "text" in m]
            self.assertTrue(any("/pause" in t and "/resume" in t and "/signals" in t for t in texts))
            self.assertTrue(any("INDIA NSE PAPER STATUS" in t and "Next 1h Scan:" in t for t in texts))
            self.assertTrue(any("INDIA PAPER PORTFOLIO" in t and "RELIANCE: qty=" in t for t in texts))
            self.assertTrue(any("TODAY'S NSE 1H SIGNALS" in t and "RELIANCE: BUY" in t for t in texts))
            self.assertTrue(any("PAPER TRADE HISTORY" in t and "PAPER-20261207-0001" in t for t in texts))

            # /pause persists across checks, keeps scheduler healthy & responsive to /resume
            p_res = handle_update(
                {"update_id": 111, "message": {"chat": {"id": 99887766}, "from": {"id": 11223344}, "text": "/pause"}},
                self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen,
            )
            self.assertEqual(p_res["status"], "paused")
            self.assertTrue(is_scanner_paused(self.paths))

            r_res = handle_update(
                {"update_id": 112, "message": {"chat": {"id": 99887766}, "from": {"id": 11223344}, "text": "/resume"}},
                self.paths, self.cfg, now_utc=now, urlopen_fn=fake_urlopen,
            )
            self.assertEqual(r_res["status"], "resumed")
            self.assertFalse(is_scanner_paused(self.paths))

    def test_paused_scheduler_skips_scans_until_resumed_and_sends_lifecycle_and_position_alerts(self):
        provider = self._make_offline_provider()
        # Seed open RELIANCE position with SL=1300, TGT=1360 at 10:15 so next scan emits [POSITION UPDATE]
        apply_paper_trade(
            self.paths.portfolio_path,
            approval_id="OPEN-POS-1", symbol="RELIANCE", side="BUY", qty=10, price=1310.0,
            stop_loss=1295.0, target=1345.0, planned_risk_inr=150.0,
            candle_timestamp="2026-12-07T10:15:00+05:30", now_utc=parse_now("2026-12-07 10:16"),
            cost_model=self.cfg["cost_model"],
        )

        # Start paused, then send /resume via getUpdates on second poll -> triggers RESTARTED/STARTUP, position update, STOPPED
        set_scanner_paused(self.paths, True, now_utc=parse_now("2026-12-07 10:16"))
        current = [parse_now("2026-12-07 10:18")]
        poll_count = [0]
        tg_sent = []

        def fake_poll_or_send(req, timeout=15):
            body = json.loads(req.data.decode("utf-8"))
            if req.full_url.endswith("/getUpdates"):
                poll_count[0] += 1
                if poll_count[0] == 2:
                    return _FakeHTTPResponse({
                        "ok": True,
                        "result": [{
                            "update_id": 900,
                            "message": {"chat": {"id": 99887766}, "from": {"id": 11223344}, "text": "/resume"},
                        }],
                    })
                return _FakeHTTPResponse({"ok": True, "result": []})
            tg_sent.append(body)
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": 300 + len(tg_sent)}})

        def adv_sleep(s):
            current[0] = current[0] + datetime.timedelta(seconds=float(s))

        env = mock.patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:ABC",
                "TELEGRAM_CHAT_ID": "99887766",
                "TELEGRAM_USER_ID": "11223344",
            },
            clear=False,
        )
        with env:
            # First run: starts paused, checks status.paused=True while running=True, resumes via poll -> scans once -> stops
            buf = io.StringIO()
            with redirect_stdout(buf):
                run_scheduler(
                    self.paths,
                    provider,
                    cfg=self.cfg,
                    now_fn=lambda: current[0],
                    sleep_fn=adv_sleep,
                    out_fn=print,
                    interactive=False,
                    max_cycles=1,
                    install_signals=False,
                    cloud=True,
                    notify=True,
                    notify_urlopen_fn=fake_poll_or_send,
                    smtp_cls=_FakeSMTP,
                )

            # Second run same day -> must emit [RESTARTED] instead of repeating [STARTUP]
            current2 = [parse_now("2026-12-07 11:20")]
            with redirect_stdout(io.StringIO()):
                run_scheduler(
                    self.paths,
                    provider,
                    cfg=self.cfg,
                    now_fn=lambda: current2[0],
                    sleep_fn=lambda s: current2.__setitem__(0, current2[0] + datetime.timedelta(seconds=float(s))),
                    out_fn=print,
                    interactive=False,
                    max_cycles=1,
                    install_signals=False,
                    cloud=True,
                    notify=True,
                    notify_urlopen_fn=fake_poll_or_send,
                    smtp_cls=_FakeSMTP,
                )

        sent_texts = [m["text"] for m in tg_sent if "text" in m]
        self.assertTrue(any("[STARTUP]" in t for t in sent_texts))
        self.assertTrue(any("[POSITION UPDATE]" in t and "Stop-Loss:" in t and "Target:" in t for t in sent_texts))
        self.assertTrue(any("[RESTARTED]" in t for t in sent_texts))
        self.assertTrue(any("[STOPPED]" in t for t in sent_texts))
        self.assertFalse(is_scanner_paused(self.paths))


if __name__ == "__main__":
    unittest.main()
