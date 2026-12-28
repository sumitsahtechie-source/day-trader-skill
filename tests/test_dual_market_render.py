"""Automated tests for Neon-compatible DB persistence, US runner, web UI/API, and Render Free readiness."""

import copy
import datetime
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from tests.test_india_cloud import _FakeHTTPResponse
from tests.test_india_trading import (
    _bullish_breakout_specs,
    _make_yahoo_v8_payload,
    _sideways_specs,
)
from trader.common.database import (
    DatabaseError,
    PostgresStore,
    SQLiteStore,
    migrate_local_json_to_store,
    normalize_neon_dsn,
    redact_dsn,
)
from trader.india.calendar_nse import parse_now
from trader.india.config import DEFAULT_CONFIG as INDIA_DEFAULT_CONFIG, IndiaConfigError, IndiaPaths
from trader.india.market_data import OfflineIndiaProvider
from trader.india.notifier import email_settings, send_email_message
from trader.india.portfolio import default_portfolio
from trader.us.paper_runner import (
    DEFAULT_US_CONFIG,
    USConfigError,
    USPaths,
    OfflineUSProvider,
    assert_us_paper_only,
    default_us_portfolio,
    is_us_market_open,
    is_us_trading_day,
    parse_us_now,
)
from trader.web.server import WebAuthConfig, create_http_server
from trader.web.service import DualMarketService


def _us_breakout_specs(base_price=10.0, target_date=datetime.date(2026, 12, 7)):
    """Generate 25 completed 1h NYSE/NASDAQ candles ending in a clean bullish breakout at 10:30 ET."""
    tz_est = datetime.timezone(datetime.timedelta(hours=-5))
    trading_days = []
    d = target_date - datetime.timedelta(days=10)
    while d < target_date:
        if is_us_trading_day(d)[0]:
            trading_days.append(d)
        d += datetime.timedelta(days=1)
    hours = [
        datetime.time(9, 30), datetime.time(10, 30), datetime.time(11, 30),
        datetime.time(12, 30), datetime.time(13, 30), datetime.time(14, 30),
    ]
    specs = []
    price = float(base_price)
    deltas = [0.15, -0.08, 0.12, -0.06, 0.14, -0.08]
    for td in trading_days[-4:]:
        for idx, hr in enumerate(hours):
            dt = datetime.datetime.combine(td, hr).replace(tzinfo=tz_est)
            o = price
            c = o + deltas[idx % len(deltas)]
            h = max(o, c) + 0.08
            l = min(o, c) - 0.08
            price = c
            specs.append((dt, round(o, 2), round(h, 2), round(l, 2), round(c, 2), 100000))
    # Add target_date 09:30 ET bar (closes 10:30 ET) breaking 3-bar high
    bo_dt = datetime.datetime.combine(target_date, datetime.time(9, 30)).replace(tzinfo=tz_est)
    prev_high = max(s[2] for s in specs[-3:])
    bo_open = round(price, 2)
    bo_close = round(prev_high + 0.12, 2)
    specs.append((bo_dt, bo_open, round(bo_close + 0.05, 2), round(bo_open - 0.04, 2), bo_close, 250000))
    return specs


def _make_us_payload(sym, specs):
    utc = datetime.timezone.utc
    ts = [int(dt.astimezone(utc).timestamp()) for dt, *_ in specs]
    return {
        "chart": {
            "result": [{
                "meta": {
                    "symbol": sym,
                    "exchangeName": "NMS",
                    "currency": "USD",
                    "regularMarketPrice": specs[-1][4],
                    "regularMarketTime": ts[-1],
                },
                "timestamp": ts,
                "indicators": {
                    "quote": [{
                        "open": [s[1] for s in specs],
                        "high": [s[2] for s in specs],
                        "low": [s[3] for s in specs],
                        "close": [s[4] for s in specs],
                        "volume": [s[5] for s in specs],
                    }]
                },
            }],
            "error": None,
        }
    }


class _FakePgCursor(object):
    def __init__(self, log):
        self.log = log
        self._one = None
        self._all = []

    def execute(self, sql, params=()):
        self.log.append((sql.strip(), params))
        if "SELECT version FROM schema_migrations" in sql:
            self._one = (1,)
        else:
            self._one = None
        self._all = []

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _FakePgConn(object):
    def __init__(self):
        self.queries = []
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    def cursor(self):
        return _FakePgCursor(self.queries)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed = True


class NeonPostgresAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_neon_dsn_ssl_and_postgres_store_contract(self):
        dsn = normalize_neon_dsn("postgres://trader:supersecret@ep-frosty-123.us-east-2.aws.neon.tech/paperdb")
        self.assertIn("sslmode=require", dsn)
        self.assertTrue(dsn.startswith("postgresql://"))
        self.assertNotIn("supersecret", redact_dsn(dsn))

        local_dsn = normalize_neon_dsn("postgresql://user:pass@localhost:5432/devdb")
        self.assertNotIn("sslmode=require", local_dsn)

        conns = []
        def factory(_dsn):
            c = _FakePgConn()
            conns.append(c)
            return c

        pg = PostgresStore(dsn, conn_factory=factory)
        pg.ensure_schema()
        hc = pg.healthcheck()
        self.assertTrue(hc["ok"])
        self.assertEqual(conns[0].committed, 1)
        self.assertTrue(conns[0].closed)
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS portfolios" in q[0] for q in conns[0].queries))
        self.assertTrue(any("FOR UPDATE" in q[0] for q in []) or pg.supports_for_update)

        # Failed transaction triggers rollback
        def failing_factory(_dsn):
            c = _FakePgConn()
            def bad_cursor():
                raise RuntimeError("Simulated DB disconnect")
            c.cursor = bad_cursor
            conns.append(c)
            return c

        pg_fail = PostgresStore(dsn, conn_factory=failing_factory)
        with self.assertRaises(RuntimeError):
            pg_fail.load_portfolio("india")
        self.assertEqual(conns[-1].rolled_back, 1)

        # Transient connect error during Neon cold wake recovers on retry
        wake_attempts = [0]
        def wake_factory(_dsn):
            wake_attempts[0] += 1
            if wake_attempts[0] == 1:
                raise OSError("Neon waking up")
            return _FakePgConn()

        pg_wake = PostgresStore(dsn, conn_factory=wake_factory, connect_retries=1)
        self.assertTrue(pg_wake.healthcheck()["ok"])
        self.assertEqual(wake_attempts[0], 2)

        # RENDER=true blocks ALLOW_INSECURE_LOCAL and refuses booting without DATABASE_URL
        with mock.patch.dict(os.environ, {"RENDER": "true", "ALLOW_INSECURE_LOCAL": "true", "DATABASE_URL": ""}, clear=False):
            cfg_render = WebAuthConfig(allow_open_local=True)
            self.assertFalse(cfg_render.allow_open_local)
            from trader.web.__main__ import main as web_main
            with mock.patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(web_main(["--port", "0"]), 1)

    def test_additive_migration_preserves_india_and_us_records_and_never_overwrites(self):
        ind_dir = self.root / "india"
        us_dir = self.root / "us"
        (ind_dir / "state").mkdir(parents=True)
        (us_dir / "state").mkdir(parents=True)

        ind_pf = default_portfolio(50000.0)
        ind_pf["cash"] = 37000.0
        ind_pf["trade_history"].append({
            "trade_id": "PAPER-20261207-0001", "approval_id": "IND-HIST-1",
            "symbol": "RELIANCE", "side": "BUY", "qty": 10, "price": 1300.0,
            "charges_inr": 15.0, "date_ist": "2026-12-07",
        })
        (ind_dir / "portfolio.json").write_text(json.dumps(ind_pf), encoding="utf-8")
        (ind_dir / "simulated_orders.json").write_text(json.dumps({
            "orders": [{"approval_id": "IND-HIST-1", "symbol": "RELIANCE", "side": "buy", "qty": 10, "status": "SIMULATED"}]
        }), encoding="utf-8")
        (ind_dir / "state" / "scans.json").write_text(json.dumps({
            "scans": [{"scan_id": "SCAN-1", "date_ist": "2026-12-07", "slot_ist": "2026-12-07 10:15", "status": "OK"}],
            "processed_slots": ["2026-12-07 10:15"],
            "latest_prices": {"RELIANCE": 1310.0},
        }), encoding="utf-8")

        us_pf = default_us_portfolio(53.74)
        (us_dir / "portfolio.json").write_text(json.dumps(us_pf), encoding="utf-8")

        store = SQLiteStore(self.root / "dual.db")
        res1 = migrate_local_json_to_store(store, india_base_dir=ind_dir, us_base_dir=us_dir)
        self.assertTrue(res1["india"]["portfolio_inserted"])
        self.assertTrue(res1["us"]["portfolio_inserted"])
        self.assertTrue(store.has_scan_slot("india", "2026-12-07 10:15"))
        self.assertEqual(store.load_portfolio("india")["cash"], 37000.0)
        self.assertEqual(store.load_portfolio("us")["cash"], 53.74)

        # Second migration run with empty source portfolio must NOT overwrite populated DB state
        (ind_dir / "portfolio.json").write_text(json.dumps(default_portfolio(50000.0)), encoding="utf-8")
        res2 = migrate_local_json_to_store(store, india_base_dir=ind_dir, us_base_dir=us_dir)
        self.assertFalse(res2["india"]["portfolio_inserted"])
        self.assertEqual(store.load_portfolio("india")["cash"], 37000.0)
        self.assertEqual(len(store.load_orders("india")), 1)


class DualMarketWebAndRenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

        self.ind_fx = self.root / "ind_fx"
        self.ind_fx.mkdir()
        for sym, specs in (
            ("RELIANCE", _bullish_breakout_specs(1300.0)),
            ("TCS", _sideways_specs(2600.0)),
            ("INFY", _sideways_specs(1200.0)),
            ("HDFCBANK", _sideways_specs(860.0)),
        ):
            (self.ind_fx / ("%s.NS.json" % sym)).write_text(
                json.dumps(_make_yahoo_v8_payload(sym, specs)), encoding="utf-8"
            )

        self.us_fx = self.root / "us_fx"
        self.us_fx.mkdir()
        for sym, specs in (
            ("AAPL", _us_breakout_specs(10.0)),
            ("MSFT", _us_breakout_specs(100.0)),  # too expensive for $53.74 -> blocked/NO TRADE or risk blocked
            ("NVDA", _us_breakout_specs(100.0)),
            ("SPY", _us_breakout_specs(100.0)),
        ):
            (self.us_fx / ("%s.json" % sym)).write_text(
                json.dumps(_make_us_payload(sym, specs)), encoding="utf-8"
            )

        self.store = SQLiteStore(self.root / "render_sim.db")
        self.ind_paths = IndiaPaths(self.root / "ind_rt")
        self.us_paths = USPaths(self.root / "us_rt")
        self.ind_paths.ensure_state_dir()
        self.us_paths.ensure_state_dir()
        self.ind_paths.config_path.write_text(json.dumps(INDIA_DEFAULT_CONFIG), encoding="utf-8")
        self.us_paths.config_path.write_text(json.dumps(DEFAULT_US_CONFIG), encoding="utf-8")

        self.tg_sent = []
        self.email_sent = []

        def fake_urlopen(req, timeout=15):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            body = json.loads(req.data.decode("utf-8")) if getattr(req, "data", None) else {}
            if "api.resend.com" in url or "api.brevo.com" in url:
                self.email_sent.append((url, body))
                return _FakeHTTPResponse({"id": "email-1"})
            self.tg_sent.append((url, body))
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": len(self.tg_sent)}})

        self.fake_urlopen = fake_urlopen
        self.env = mock.patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:SECRET_TOKEN",
                "TELEGRAM_CHAT_ID": "998877",
                "TELEGRAM_USER_ID": "112233",
                "TELEGRAM_WEBHOOK_SECRET": "wh-secret-999",
                "EMAIL_PROVIDER": "resend",
                "RESEND_API_KEY": "re_secret_key",
                "EMAIL_FROM": "alerts@example.com",
                "EMAIL_TO": "user@example.com",
                "DASHBOARD_PASSWORD": "dash-pass-123",
                "DASHBOARD_TOKEN": "dash-tok-456",
                "CRON_SECRET": "cron-sec-789",
            },
            clear=False,
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _service(self):
        return DualMarketService(
            store=self.store,
            india_paths=self.ind_paths,
            us_paths=self.us_paths,
            india_provider=OfflineIndiaProvider(self.ind_fx),
            us_provider=OfflineUSProvider(self.us_fx),
            notify_urlopen_fn=self.fake_urlopen,
        )

    def test_paper_only_protections_and_us_holiday_clock(self):
        for bad_k in ("paper", "live_enabled", "allow_short", "allow_margin", "allow_options", "manual_approval_required"):
            bad = copy.deepcopy(DEFAULT_US_CONFIG)
            bad[bad_k] = (bad_k in ("live_enabled", "allow_short", "allow_margin", "allow_options"))
            with self.assertRaises(USConfigError):
                assert_us_paper_only(bad)

        bad_ind = copy.deepcopy(INDIA_DEFAULT_CONFIG)
        bad_ind["live_enabled"] = True
        with self.assertRaises(IndiaConfigError):
            DualMarketService(store=self.store, india_cfg=bad_ind)

        self.assertFalse(is_us_trading_day(datetime.date(2026, 12, 25))[0])
        self.assertTrue(is_us_market_open(parse_us_now("2026-12-24 12:30"))[0])
        self.assertFalse(is_us_market_open(parse_us_now("2026-12-24 13:00"))[0])  # Christmas Eve early close

    def test_https_email_transports_resend_and_brevo(self):
        calls = []
        def opener(req, timeout=15):
            calls.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return _FakeHTTPResponse({"id": "ok"})

        with mock.patch.dict(os.environ, {"EMAIL_PROVIDER": "resend", "RESEND_API_KEY": "rk"}, clear=False):
            ok, cfg = email_settings(INDIA_DEFAULT_CONFIG)
            self.assertTrue(ok)
            self.assertEqual(cfg["transport"], "resend")
            self.assertTrue(send_email_message(cfg, "Subj", "Body", urlopen_fn=opener))
            self.assertIn("api.resend.com", calls[-1][0])

        with mock.patch.dict(os.environ, {"EMAIL_PROVIDER": "brevo", "BREVO_API_KEY": "bk"}, clear=False):
            ok, cfg = email_settings(INDIA_DEFAULT_CONFIG)
            self.assertTrue(ok)
            self.assertEqual(cfg["transport"], "brevo")
            self.assertTrue(send_email_message(cfg, "Subj", "Body", urlopen_fn=opener))
            self.assertIn("api.brevo.com", calls[-1][0])

    def test_non_blocking_web_api_manual_scans_approvals_cron_webhook_and_recovery(self):
        svc = self._service()
        auth = WebAuthConfig()
        httpd = create_http_server(svc, auth, host="127.0.0.1", port=0)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        def http_call(path, *, method="GET", body=None, headers=None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            hdrs = dict(headers or {})
            if data is not None and "Content-Type" not in hdrs:
                hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode("utf-8")

        try:
            # 1. Health endpoint & unauthenticated rejection
            st, raw = http_call("/healthz")
            self.assertEqual(st, 200)
            hc = json.loads(raw)
            self.assertTrue(hc["ok"] and hc["paper"] and not hc["live_enabled"])
            st_unauth, _ = http_call("/api/dashboard")
            self.assertEqual(st_unauth, 401)

            hdr = {"Authorization": "Bearer dash-tok-456"}

            # 2. Manual India scan + Manual US scan (isolated INR & USD!)
            ind_time = parse_now("2026-12-07 10:20")
            ind_rec = svc.manual_scan("india", allow_closed=False, notify=True, now_utc=ind_time)
            self.assertEqual(ind_rec["status"], "OK")
            self.assertEqual(len(ind_rec["tickets_created"]), 1)
            ind_aid = ind_rec["tickets_created"][0]

            us_time = parse_us_now("2026-12-07 10:35")
            us_rec = svc.manual_scan("us", allow_closed=False, notify=True, now_utc=us_time)
            self.assertEqual(us_rec["status"], "OK")
            self.assertEqual(len(us_rec["tickets_created"]), 1)
            us_aid = us_rec["tickets_created"][0]

            # Verify HTTPS email & Telegram alerts delivered for BOTH markets
            self.assertGreaterEqual(len(self.tg_sent), 2)
            self.assertGreaterEqual(len(self.email_sent), 2)

            # 3. Dashboard HTML & API renders separate INR and USD portfolios safely
            st_dash, dash_html = http_call("/", headers=hdr)
            self.assertEqual(st_dash, 200)
            self.assertIn('name="viewport"', dash_html)
            self.assertIn("India NSE (INR)", dash_html)
            self.assertIn("US Equities (USD)", dash_html)
            self.assertIn(ind_aid, dash_html)
            self.assertIn(us_aid, dash_html)

            # 4. Telegram webhook security: reject bad secret & bad user; approve India via webhook
            bad_wh_st, _ = http_call(
                "/telegram/webhook", method="POST",
                body={"update_id": 1, "message": {"from": {"id": 112233}, "chat": {"id": 998877}, "text": "/status"}},
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )
            self.assertEqual(bad_wh_st, 403)

            res_ind = svc.handle_telegram_webhook(
                {"update_id": 2, "callback_query": {"id": "cb-ind-1", "from": {"id": 112233}, "message": {"message_id": 77, "chat": {"id": 998877}}, "data": "APPROVE:" + ind_aid}},
                secret_header="wh-secret-999",
                now_utc=ind_time,
            )
            self.assertEqual(res_ind["status"], "APPROVED_SIMULATED")
            self.assertTrue(any("answerCallbackQuery" in u for u, _ in self.tg_sent))
            self.assertTrue(any("editMessageReplyMarkup" in u for u, _ in self.tg_sent))

            # Duplicate approval via API fails cleanly
            st_dup, dup_raw = http_call("/api/approve", method="POST", body={"approval_id": ind_aid}, headers=hdr)
            self.assertEqual(st_dup, 400)
            self.assertEqual(json.loads(dup_raw)["status"], "ALREADY_DECIDED")

            # Approve US via authenticated API (no real broker, updates USD $53.74 separately)
            us_res = svc.decide_ticket(us_aid, "YES", source="API", now_utc=us_time)
            self.assertEqual(us_res["status"], "APPROVED_SIMULATED")

            # 5. Cron endpoint auth + duplicate slot prevention
            st_cron_bad, _ = http_call("/api/cron/scan", method="POST")
            self.assertEqual(st_cron_bad, 401)
            cron_hdr = {"Authorization": "Bearer cron-sec-789"}
            st_cron_ok, _ = http_call("/api/cron/scan", method="POST", headers=cron_hdr)
            self.assertEqual(st_cron_ok, 200)

            cron1 = svc.cron_tick(now_utc=parse_now("2026-12-07 11:20"), notify=False)
            self.assertEqual(cron1["india"]["status"], "OK")
            cron2 = svc.cron_tick(now_utc=parse_now("2026-12-07 11:25"), notify=False)
            self.assertEqual(cron2["india"]["status"], "DUPLICATE_SLOT_SKIPPED")

            # 6. Simulated container wipe / restart recovery via brand-new DualMarketService on same DB
            svc2 = self._service()
            snap = svc2.dashboard_snapshot(now_utc=parse_now("2026-12-07 11:25"))
            self.assertLess(snap["india"]["summary"]["cash"], 50000.0)
            self.assertEqual(len(snap["india"]["trade_history"]), 1)
            self.assertLess(snap["us"]["summary"]["cash"], 53.74)
            self.assertEqual(len(snap["us"]["trade_history"]), 1)
            self.assertEqual(snap["india"]["summary"]["currency"], "INR")
            self.assertEqual(snap["us"]["summary"]["currency"], "USD")

            # 7. US rejection, expired ticket, and US daily loss limit validation
            store2 = SQLiteStore(self.root / "us_reject_exp.db")
            ind2 = IndiaPaths(self.root / "ind2")
            us2 = USPaths(self.root / "us2")
            ind2.ensure_state_dir()
            us2.ensure_state_dir()
            svc_us = DualMarketService(
                store=store2, india_paths=ind2, us_paths=us2,
                india_provider=OfflineIndiaProvider(self.ind_fx),
                us_provider=OfflineUSProvider(self.us_fx),
                notify_urlopen_fn=self.fake_urlopen,
            )
            us_scan_r = svc_us.manual_scan("us", allow_closed=False, notify=False, now_utc=us_time)
            aid_us_rej = us_scan_r["tickets_created"][0]
            rej_out = svc_us.decide_ticket(aid_us_rej, "NO", source="Telegram webhook", now_utc=us_time)
            self.assertEqual(rej_out["status"], "REJECTED")
            self.assertEqual(svc_us.dashboard_snapshot(now_utc=us_time)["us"]["summary"]["cash"], 53.74)

            # Expired ticket (> 90 min later) is rejected cleanly without touching portfolio
            us_fx2 = self.root / "us_fx2"
            us_fx2.mkdir()
            (us_fx2 / "AAPL.json").write_text(json.dumps(_make_us_payload("AAPL", _us_breakout_specs(10.0))), encoding="utf-8")
            store3 = SQLiteStore(self.root / "us_exp.db")
            svc_exp = DualMarketService(
                store=store3, india_paths=IndiaPaths(self.root / "ind3"), us_paths=USPaths(self.root / "us3"),
                india_provider=OfflineIndiaProvider(self.ind_fx), us_provider=OfflineUSProvider(us_fx2),
                notify_urlopen_fn=self.fake_urlopen,
            )
            exp_rec = svc_exp.manual_scan("us", allow_closed=False, notify=False, now_utc=us_time)
            aid_exp = exp_rec["tickets_created"][0]
            late_us = us_time + datetime.timedelta(minutes=120)
            exp_out = svc_exp.decide_ticket(aid_exp, "YES", source="Web dashboard", now_utc=late_us)
            self.assertEqual(exp_out["status"], "EXPIRED")
            self.assertEqual(svc_exp.dashboard_snapshot(now_utc=late_us)["us"]["summary"]["cash"], 53.74)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_bounded_backoff_outage_eod_startup_and_db_gate(self):
        import io
        import urllib.error
        from trader.india.market_data import YahooIndiaProvider
        from trader.us.paper_runner import YahooUSProvider, parse_us_now
        import trader.web.__main__ as web_main

        # 1. Bounded exponential backoff (attempt 0 & 1 fail with 429/timeout, attempt 2 succeeds)
        for cls_prov, now_dt, make_ok in (
            (YahooUSProvider, parse_us_now("2026-12-07 10:35"), lambda: json.dumps(_make_us_payload("AAPL", _us_breakout_specs(10.0)))),
            (YahooIndiaProvider, parse_now("2026-12-07 10:20"), lambda: json.dumps(_make_yahoo_v8_payload("RELIANCE", _bullish_breakout_specs(1300.0)))),
        ):
            delays = []
            calls = [0]

            class _Resp(object):
                def __init__(self, body):
                    self._body = body.encode("utf-8")

                def read(self):
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            def fake_open(req, timeout=15):
                calls[0] += 1
                # Each attempt hits both Yahoo hosts (total 4 failures for 2 failed attempts)
                if calls[0] <= 4:
                    raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
                return _Resp(make_ok())

            prov = cls_prov(backoff=1.0, max_retries=2, sleep_fn=delays.append, urlopen_fn=fake_open)
            sym = "AAPL" if cls_prov is YahooUSProvider else "RELIANCE"
            res = prov.fetch_hourly_candles(sym, now_utc=now_dt)
            self.assertTrue(res["ok"], res)
            self.assertEqual(delays, [1.0, 2.0])

        # 2. Deduplicated outage notifications (India + US) and EOD summaries across restarts
        class _FailAll(object):
            name = "failing_provider"

            def fetch_hourly_candles(self, symbol, lookback_days=30, now_utc=None, extra_holidays=None):
                return {"symbol": symbol, "ok": False, "provider": "failing_provider", "error": "HTTP 503 outage", "candles": []}

        store = SQLiteStore(self.root / "outage_eod.db")
        ind_p = IndiaPaths(self.root / "ind_o")
        us_p = USPaths(self.root / "us_o")
        ind_p.ensure_state_dir()
        us_p.ensure_state_dir()
        svc = DualMarketService(
            store=store, india_paths=ind_p, us_paths=us_p,
            india_provider=_FailAll(), us_provider=_FailAll(),
            notify_urlopen_fn=self.fake_urlopen,
        )

        # Outage during active NSE slot (10:20 IST) and US slot (10:35 ET)
        svc.cron_tick(now_utc=parse_now("2026-12-07 10:20"), notify=True)
        svc.cron_tick(now_utc=parse_us_now("2026-12-07 10:35"), notify=True)
        subjects = [body.get("subject", "") for _, body in self.email_sent]
        self.assertTrue(any("[INDIA OUTAGE]" in s for s in subjects), subjects)
        self.assertTrue(any("[US OUTAGE]" in s for s in subjects), subjects)

        # Post-close EOD summaries sent once per market day even after service restart
        svc.cron_tick(now_utc=parse_now("2026-12-07 15:40"), notify=True)
        svc.cron_tick(now_utc=parse_us_now("2026-12-07 16:05"), notify=True)
        before_restart = len(self.email_sent)
        svc_restarted = DualMarketService(
            store=store, india_paths=ind_p, us_paths=us_p,
            india_provider=_FailAll(), us_provider=_FailAll(),
            notify_urlopen_fn=self.fake_urlopen,
        )
        svc_restarted.cron_tick(now_utc=parse_now("2026-12-07 15:50"), notify=True)
        svc_restarted.cron_tick(now_utc=parse_us_now("2026-12-07 16:15"), notify=True)
        self.assertEqual(len(self.email_sent), before_restart)
        eod_subjects = [body.get("subject", "") for _, body in self.email_sent]
        self.assertEqual(sum("[EOD SUMMARY]" in s for s in eod_subjects), 1)
        self.assertEqual(sum("[US EOD SUMMARY]" in s for s in eod_subjects), 1)

        # Startup notice deduplicated per UTC day across restarts
        st_1 = svc.send_startup_notice(now_utc=parse_now("2026-12-07 10:20"))
        st_2 = svc_restarted.send_startup_notice(now_utc=parse_now("2026-12-07 11:00"))
        self.assertEqual(st_1.get("telegram"), "sent")
        self.assertEqual(st_2.get("status"), "already_sent")

        # 3. DB startup healthcheck gate blocks traffic & redacts DSN secrets on error
        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"RENDER": "true", "DATABASE_URL": "postgresql://u:SuperSecret99@badhost.invalid/db"}, clear=False):
            with mock.patch.object(web_main, "build_store_from_env", side_effect=RuntimeError("conn refused")):
                with mock.patch("sys.stderr", err_buf):
                    rc = web_main.main([])
        self.assertEqual(rc, 1)
        self.assertNotIn("SuperSecret99", err_buf.getvalue())
        self.assertIn("[REDACTED]", err_buf.getvalue())

    def test_notification_retry_reliability_per_channel_and_across_restarts(self):
        from trader.india.scanner import scan_once as india_scan_once

        store = SQLiteStore(self.root / "retry_notices.db")
        ind_p = IndiaPaths(self.root / "ind_r")
        us_p = USPaths(self.root / "us_r")
        ind_p.ensure_state_dir()
        us_p.ensure_state_dir()

        tg_calls = []
        em_calls = []
        mode = {"tg_ok": False, "em_ok": False}

        def flaky_urlopen(req, timeout=15):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            body = json.loads(req.data.decode("utf-8")) if getattr(req, "data", None) else {}
            if "api.resend.com" in url or "api.brevo.com" in url:
                if not mode["em_ok"]:
                    raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)
                em_calls.append(body)
                return _FakeHTTPResponse({"id": "em-%d" % len(em_calls)})
            if not mode["tg_ok"]:
                raise urllib.error.HTTPError(url, 503, "Telegram Down", {}, None)
            tg_calls.append(body)
            return _FakeHTTPResponse({"ok": True, "result": {"message_id": len(tg_calls)}})

        svc1 = DualMarketService(
            store=store, india_paths=ind_p, us_paths=us_p,
            india_provider=OfflineIndiaProvider(self.ind_fx),
            us_provider=OfflineUSProvider(self.us_fx),
            notify_urlopen_fn=flaky_urlopen,
        )

        # Attempt 1: Both Telegram and Email fail -> NEITHER marked delivered
        now_eod = parse_now("2026-12-07 15:40")
        svc1.cron_tick(now_utc=now_eod, notify=True)
        self.assertEqual(len(tg_calls), 0)
        self.assertEqual(len(em_calls), 0)
        self.assertEqual(store.get_notice_channels("india:notice_eod_summary_dates", "2026-12-07"), {"telegram": False, "email": False})

        # Attempt 2 (after restart): Telegram succeeds, Email still fails -> only Telegram marked
        mode["tg_ok"] = True
        svc2 = DualMarketService(
            store=store, india_paths=ind_p, us_paths=us_p,
            india_provider=OfflineIndiaProvider(self.ind_fx),
            us_provider=OfflineUSProvider(self.us_fx),
            notify_urlopen_fn=flaky_urlopen,
        )
        svc2.cron_tick(now_utc=now_eod, notify=True)
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(len(em_calls), 0)
        self.assertEqual(store.get_notice_channels("india:notice_eod_summary_dates", "2026-12-07"), {"telegram": True, "email": False})

        # Attempt 3 (after another restart): Email recovers -> Email sent, Telegram NOT duplicated!
        mode["em_ok"] = True
        svc3 = DualMarketService(
            store=store, india_paths=ind_p, us_paths=us_p,
            india_provider=OfflineIndiaProvider(self.ind_fx),
            us_provider=OfflineUSProvider(self.us_fx),
            notify_urlopen_fn=flaky_urlopen,
        )
        svc3.cron_tick(now_utc=now_eod, notify=True)
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(len(em_calls), 1)
        self.assertEqual(store.get_notice_channels("india:notice_eod_summary_dates", "2026-12-07"), {"telegram": True, "email": True})

        # Attempt 4: Both confirmed -> zero duplicate notifications
        svc3.cron_tick(now_utc=now_eod, notify=True)
        self.assertEqual(len(tg_calls), 1)
        self.assertEqual(len(em_calls), 1)

        # Startup notice follows the exact same partial-failure retry contract
        mode["tg_ok"] = True
        mode["em_ok"] = False
        r_part = svc3.send_startup_notice(now_utc=now_eod)
        self.assertEqual(r_part["telegram"], "sent")
        self.assertEqual(r_part["email"], "failed")
        self.assertEqual(r_part["status"], "partial")
        mode["em_ok"] = True
        r_fin = svc3.send_startup_notice(now_utc=now_eod)
        self.assertEqual(r_fin["telegram"], "already_sent")
        self.assertEqual(r_fin["email"], "sent")
        self.assertEqual(r_fin["status"], "sent")
        r_dup = svc3.send_startup_notice(now_utc=now_eod)
        self.assertEqual(r_dup["status"], "already_sent")

        # JSON-backed India outage retries failed email without duplicating telegram
        class _FailAll(object):
            name = "failing_nse"

            def fetch_hourly_candles(self, symbol, lookback_days=30, now_utc=None, extra_holidays=None):
                return {"symbol": symbol, "ok": False, "provider": "failing_nse", "error": "down", "candles": []}

        ind_json_p = IndiaPaths(self.root / "ind_json_retry")
        ind_json_p.ensure_state_dir()
        ind_json_p.config_path.write_text(json.dumps(INDIA_DEFAULT_CONFIG), encoding="utf-8")
        tg_before, em_before = len(tg_calls), len(em_calls)
        mode["tg_ok"], mode["em_ok"] = True, False
        india_scan_once(ind_json_p, _FailAll(), cfg=INDIA_DEFAULT_CONFIG, now_utc=parse_now("2026-12-07 10:20"), slot_label="2026-12-07 10:15", manual=True, notify=True, notify_urlopen_fn=flaky_urlopen)
        self.assertEqual(len(tg_calls) - tg_before, 1)
        self.assertEqual(len(em_calls) - em_before, 0)
        mode["em_ok"] = True
        india_scan_once(ind_json_p, _FailAll(), cfg=INDIA_DEFAULT_CONFIG, now_utc=parse_now("2026-12-07 10:25"), slot_label="2026-12-07 10:15", manual=True, notify=True, notify_urlopen_fn=flaky_urlopen)
        self.assertEqual(len(tg_calls) - tg_before, 1)
        self.assertEqual(len(em_calls) - em_before, 1)

    def test_database_exception_secret_redaction(self):
        from trader.common.database import sanitize_db_error
        import trader.web.__main__ as web_main

        raw_dsn = "postgresql://neonuser:TopSecretPass%4099@ep-cool-123.aws.neon.tech:5432/paperdb?sslmode=require&token=TokVal123"
        leak_msg = (
            "connection to server failed for %s ; "
            "libpq detail: user=neonuser password='TopSecretPass@99' sslpassword=\"KeySecret9\" api_key=ApiKey77"
            % raw_dsn
        )

        # 1. sanitize_db_error & redact_dsn scrub every credential variant
        cleaned = sanitize_db_error(leak_msg, dsn=raw_dsn)
        for secret in ("TopSecretPass@99", "TopSecretPass%4099", "TokVal123", "KeySecret9", "ApiKey77", "neonuser"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("[REDACTED]", cleaned)

        # 2. PostgresStore._connect & _run_tx sanitize raised exceptions and drop raw __context__
        def leaky_connect(_dsn):
            raise RuntimeError(leak_msg)

        pg_conn_err = PostgresStore(raw_dsn, conn_factory=leaky_connect, connect_retries=0)
        with self.assertRaises(DatabaseError) as ctx_conn:
            pg_conn_err.healthcheck()
        msg_conn = str(ctx_conn.exception)
        for secret in ("TopSecretPass@99", "TopSecretPass%4099", "TokVal123", "KeySecret9", "ApiKey77", "neonuser"):
            self.assertNotIn(secret, msg_conn)
        self.assertIsNone(ctx_conn.exception.__cause__)

        def leaky_cursor_factory(_dsn):
            c = _FakePgConn()
            def bad_cur():
                raise RuntimeError("query error on " + leak_msg)
            c.cursor = bad_cur
            return c

        pg_tx_err = PostgresStore(raw_dsn, conn_factory=leaky_cursor_factory)
        with self.assertRaises(DatabaseError) as ctx_tx:
            pg_tx_err.load_portfolio("india")
        for secret in ("TopSecretPass@99", "TopSecretPass%4099", "TokVal123", "KeySecret9", "ApiKey77", "neonuser"):
            self.assertNotIn(secret, str(ctx_tx.exception))

        # 3. CLI startup failure redacts credential-laden exception messages in stderr
        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"RENDER": "true", "DATABASE_URL": raw_dsn}, clear=False):
            with mock.patch.object(web_main, "build_store_from_env", side_effect=RuntimeError(leak_msg)):
                with mock.patch("sys.stderr", err_buf):
                    rc = web_main.main([])
        self.assertEqual(rc, 1)
        for secret in ("TopSecretPass@99", "TopSecretPass%4099", "TokVal123", "KeySecret9", "ApiKey77", "neonuser"):
            self.assertNotIn(secret, err_buf.getvalue())

        # 4. /healthz 503 response sanitizes exception text
        class _BadHealthStore(SQLiteStore):
            def healthcheck(self):
                raise RuntimeError(leak_msg)

        svc = DualMarketService(
            store=_BadHealthStore(self.root / "bad_hc.db"),
            india_paths=self.ind_paths, us_paths=self.us_paths,
            india_provider=OfflineIndiaProvider(self.ind_fx),
            us_provider=OfflineUSProvider(self.us_fx),
        )
        srv = create_http_server(svc, WebAuthConfig(dashboard_password="pw"), host="127.0.0.1", port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            with self.assertRaises(urllib.error.HTTPError) as http_ctx:
                urllib.request.urlopen("http://127.0.0.1:%d/healthz" % port, timeout=5)
            self.assertEqual(http_ctx.exception.code, 503)
            body = http_ctx.exception.read().decode("utf-8")
            http_ctx.exception.close()
            for secret in ("TopSecretPass@99", "TopSecretPass%4099", "TokVal123", "KeySecret9", "ApiKey77", "neonuser"):
                self.assertNotIn(secret, body)
            self.assertIn("[REDACTED]", body)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_save_portfolio_only_if_absent_atomic_and_concurrent(self):
        # 1. PostgresStore issues single atomic INSERT ... ON CONFLICT (market) DO NOTHING
        dsn = "postgres://trader:pw@ep-cool-123.us-east-2.aws.neon.tech/paperdb"
        pg_logs = []
        rowcounts = [1, 0]

        class _RowCountCursor(_FakePgCursor):
            def __init__(self, log, rc):
                super().__init__(log)
                self.rowcount = rc

        def pg_factory(_dsn):
            c = _FakePgConn()
            rc = rowcounts.pop(0) if rowcounts else 1
            def mk_cur():
                cur = _RowCountCursor(c.queries, rc)
                pg_logs.append(c.queries)
                return cur
            c.cursor = mk_cur
            return c

        pg = PostgresStore(dsn, conn_factory=pg_factory)
        pf1 = default_portfolio(50000.0)
        pf2 = default_portfolio(99999.0)
        self.assertTrue(pg.save_portfolio("india", pf1, only_if_absent=True))
        self.assertFalse(pg.save_portfolio("india", pf2, only_if_absent=True))
        first_sql = pg_logs[0][0][0]
        self.assertIn("ON CONFLICT (market) DO NOTHING", first_sql)
        self.assertNotIn("DO UPDATE", first_sql)
        self.assertEqual(len(pg_logs[0]), 1)

        # 2. Concurrent writers with only_if_absent=True never overwrite the winning initial insert
        store = SQLiteStore(self.root / "concurrent_pf.db")
        store.ensure_schema()
        barrier = threading.Barrier(4)
        results = []
        lock = threading.Lock()

        def worker(idx):
            pf = default_portfolio(50000.0 + idx)
            pf["cash"] = 41000.0 if idx == 0 else 1000.0 * idx
            barrier.wait(timeout=5)
            inserted = store.save_portfolio("india", pf, only_if_absent=True)
            with lock:
                results.append((idx, inserted, pf["cash"]))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)

        winners = [r for r in results if r[1] is True]
        losers = [r for r in results if r[1] is False]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 3)
        self.assertEqual(store.load_portfolio("india")["cash"], winners[0][2])

        # 3. only_if_absent=False preserves overwrite/update semantics
        updated = store.load_portfolio("india")
        updated["cash"] = 35500.0
        self.assertTrue(store.save_portfolio("india", updated, only_if_absent=False))
        self.assertEqual(store.load_portfolio("india")["cash"], 35500.0)

    def test_telegram_webhook_secret_render_fail_closed_and_local_mode(self):
        svc = self._service()
        srv = create_http_server(svc, WebAuthConfig(dashboard_password="pw"), host="127.0.0.1", port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            payload = {
                "update_id": 901,
                "message": {"from": {"id": 112233}, "chat": {"id": 998877}, "text": "/status"},
            }

            def post_webhook(secret_hdr=None):
                hdrs = {"Content-Type": "application/json"}
                if secret_hdr is not None:
                    hdrs["X-Telegram-Bot-Api-Secret-Token"] = secret_hdr
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/telegram/webhook" % port,
                    data=json.dumps(payload).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    body = json.loads(exc.read().decode("utf-8"))
                    exc.close()
                    return exc.code, body

            # 1. RENDER=true with missing TELEGRAM_WEBHOOK_SECRET MUST fail closed (403)
            with mock.patch.dict(os.environ, {"RENDER": "true", "TELEGRAM_WEBHOOK_SECRET": ""}, clear=False):
                st, body = post_webhook("anything")
                self.assertEqual(st, 403)
                self.assertEqual(body["status"], "unauthorized_webhook_secret")

            # 2. RENDER=true with configured secret: wrong -> 403, right -> 200
            with mock.patch.dict(os.environ, {"RENDER": "true", "TELEGRAM_WEBHOOK_SECRET": "prod-wh-secret"}, clear=False):
                st_bad, body_bad = post_webhook("wrong-secret")
                self.assertEqual(st_bad, 403)
                self.assertEqual(body_bad["status"], "unauthorized_webhook_secret")
                st_ok, body_ok = post_webhook("prod-wh-secret")
                self.assertEqual(st_ok, 200)
                self.assertEqual(body_ok["status"], "info_replied")

            # 3. Local dev (RENDER unset) without TELEGRAM_WEBHOOK_SECRET preserves local access for verified chat/user
            with mock.patch.dict(os.environ, {"RENDER": "", "TELEGRAM_WEBHOOK_SECRET": ""}, clear=False):
                st_loc, body_loc = post_webhook()
                self.assertEqual(st_loc, 200)
                self.assertEqual(body_loc["status"], "info_replied")

            # 4. Local dev WITH TELEGRAM_WEBHOOK_SECRET still enforces constant-time match
            with mock.patch.dict(os.environ, {"RENDER": "", "TELEGRAM_WEBHOOK_SECRET": "local-sec"}, clear=False):
                st_loc_bad, _ = post_webhook("bad")
                self.assertEqual(st_loc_bad, 403)
                st_loc_ok, body_loc_ok = post_webhook("local-sec")
                self.assertEqual(st_loc_ok, 200)
                self.assertEqual(body_loc_ok["status"], "info_replied")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_logout_dashboard_signals_delay_badge_and_us_cron_concurrency(self):
        import http.client
        from trader.india.market_data import YahooIndiaProvider
        from trader.us.paper_runner import YahooUSProvider
        from trader.web.ui import render_dashboard_html

        # 1. Delayed data status indicator with Yahoo providers before any scan
        svc_yahoo = DualMarketService(
            store=SQLiteStore(self.root / "yahoo_meta.db"),
            india_paths=self.ind_paths,
            us_paths=self.us_paths,
            india_provider=YahooIndiaProvider(),
            us_provider=YahooUSProvider(),
        )
        snap_y = svc_yahoo.dashboard_snapshot(now_utc=parse_now("2026-12-07 10:20"))
        self.assertTrue(snap_y["india"]["data_status"]["delayed"])
        self.assertEqual(snap_y["india"]["data_status"]["status"], "NO_SCAN_YET")
        self.assertTrue(snap_y["us"]["data_status"]["delayed"])
        html_y = render_dashboard_html(snap_y)
        self.assertIn("DELAYED FEED", html_y)
        self.assertIn("Delayed / Unofficial Yahoo Finance 1h bars", html_y)

        # 2. Offline scan populates Today's Signals, Recent Scans, Sign Out button, and separate INR/USD sections
        svc = self._service()
        ind_time = parse_now("2026-12-07 10:20")
        us_time = parse_us_now("2026-12-07 10:35")
        svc.manual_scan("india", allow_closed=False, notify=False, now_utc=ind_time)
        svc.manual_scan("us", allow_closed=False, notify=False, now_utc=us_time)

        snap = svc.dashboard_snapshot(now_utc=us_time)
        self.assertFalse(snap["india"]["data_status"]["delayed"])
        self.assertEqual(snap["india"]["data_status"]["status"], "OK")
        self.assertFalse(snap["us"]["data_status"]["delayed"])
        self.assertEqual(snap["us"]["data_status"]["status"], "OK")

        html_dash = render_dashboard_html(snap)
        for expected in (
            'action="/logout"',
            "Sign Out",
            "India NSE (INR)",
            "US Equities (USD)",
            "Today's India Signals",
            "Recent India Scans",
            "Today's US Signals",
            "Recent US Scans",
            "OFFLINE / TEST",
            "RELIANCE",
            "AAPL",
        ):
            self.assertIn(expected, html_dash)

        # 3. Secure POST /logout clears session cookie and rejects GET /logout CSRF
        srv = create_http_server(svc, WebAuthConfig(dashboard_password="dash-pass-123"), host="127.0.0.1", port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]

            def raw_req(method, path, body="", headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                data = resp.read().decode("utf-8", "replace")
                hdrs = dict(resp.getheaders())
                conn.close()
                return resp.status, hdrs, data

            # Login -> valid cookie
            st_in, hdr_in, _ = raw_req(
                "POST", "/login",
                body="password=dash-pass-123",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st_in, 303)
            set_cookie = hdr_in.get("Set-Cookie") or hdr_in.get("set-cookie") or ""
            cookie_val = set_cookie.split(";", 1)[0]
            self.assertTrue(cookie_val.startswith("dts_session="))

            # Authenticated GET / succeeds; GET /logout does NOT clear session (returns 404)
            st_home, _, body_home = raw_req("GET", "/", headers={"Cookie": cookie_val})
            self.assertEqual(st_home, 200)
            self.assertIn('action="/logout"', body_home)
            st_get_out, _, _ = raw_req("GET", "/logout", headers={"Cookie": cookie_val})
            self.assertEqual(st_get_out, 404)

            # POST /logout under HTTPS/Render clears cookie with Max-Age=0 + Secure + redirects to /login
            st_out, hdr_out, _ = raw_req(
                "POST", "/logout",
                headers={"Cookie": cookie_val, "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(st_out, 303)
            self.assertEqual(hdr_out.get("Location") or hdr_out.get("location"), "/login")
            cleared_hdr = hdr_out.get("Set-Cookie") or hdr_out.get("set-cookie") or ""
            self.assertIn("dts_session=;", cleared_hdr)
            self.assertIn("Max-Age=0", cleared_hdr)
            self.assertIn("HttpOnly", cleared_hdr)
            self.assertIn("Secure", cleared_hdr)

            # Re-sending cleared cookie cannot access protected routes
            cleared_pair = cleared_hdr.split(";", 1)[0]
            st_after, hdr_after, _ = raw_req("GET", "/", headers={"Cookie": cleared_pair})
            self.assertEqual(st_after, 303)
            self.assertEqual(hdr_after.get("Location") or hdr_after.get("location"), "/login")
            st_api_after, _, _ = raw_req("GET", "/api/dashboard", headers={"Cookie": cleared_pair})
            self.assertEqual(st_api_after, 401)
        finally:
            srv.shutdown()
            srv.server_close()

        # 4. Concurrent US cron_tick calls on same completed slot prevent overlapping duplicate scans
        svc_conc = DualMarketService(
            store=SQLiteStore(self.root / "us_cron_conc.db"),
            india_paths=IndiaPaths(self.root / "ind_c"),
            us_paths=USPaths(self.root / "us_c"),
            india_provider=OfflineIndiaProvider(self.ind_fx),
            us_provider=OfflineUSProvider(self.us_fx),
            notify_urlopen_fn=self.fake_urlopen,
        )
        barrier = threading.Barrier(4)
        outcomes = []
        lock = threading.Lock()

        def run_cron():
            barrier.wait(timeout=5)
            res = svc_conc.cron_tick(now_utc=us_time, notify=False)
            with lock:
                outcomes.append(res["us"]["status"])

        ths = [threading.Thread(target=run_cron) for _ in range(4)]
        for th in ths:
            th.start()
        for th in ths:
            th.join(timeout=10)

        self.assertEqual(outcomes.count("OK"), 1, outcomes)
        self.assertEqual(outcomes.count("DUPLICATE_SLOT_SKIPPED"), 3, outcomes)
        snap_c = svc_conc.dashboard_snapshot(now_utc=us_time)
        self.assertEqual(len(snap_c["us"]["pending_tickets"]), 1)


if __name__ == "__main__":
    unittest.main()
