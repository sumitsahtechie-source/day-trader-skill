"""Comprehensive automated tests for the India NSE 1-hour paper-trading system."""

import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from trader.india.analyst import analyze_symbol
from trader.india.approval import (
    ApprovalError,
    create_ticket,
    execute_decision,
    parse_approval_reply,
    render_ticket,
)
from trader.india.calendar_nse import (
    IST,
    UTC,
    current_due_scan_slot,
    is_candle_completed,
    is_market_open,
    is_trading_day,
    is_valid_1h_candle_start,
    next_scan_time_ist,
    parse_now,
    to_ist,
)
from trader.india.cli import main as india_cli_main
from trader.india.config import (
    DEFAULT_CONFIG,
    IndiaConfigError,
    IndiaPaths,
    assert_paper_only,
    load_config,
)
from trader.india.costs import ZERODHA_NSE_COST_MODEL, estimate_trade_charges
from trader.india.market_data import (
    OfflineIndiaProvider,
    YahooIndiaProvider,
    parse_yahoo_v8_hourly,
)
from trader.india.portfolio import (
    PortfolioError,
    apply_paper_trade,
    default_portfolio,
    load_portfolio,
    portfolio_summary,
)
from trader.india.risk import RISK_DISCLAIMER, compute_position_size, validate_trade
from trader.india.scanner import recover_pending_tickets, request_stop, run_scheduler, scan_once
from trader.india.zerodha_sim import simulate_order


def _ist_dt(year, month, day, hour, minute):
    return datetime.datetime(year, month, day, hour, minute, tzinfo=IST)


def _make_yahoo_v8_payload(symbol, candle_specs, *, market_price=None, exchange="NSI", currency="INR"):
    """Build a realistic Yahoo v8 hourly chart JSON payload from (ist_dt, o, h, l, c, v)."""
    timestamps = [int(dt.astimezone(UTC).timestamp()) for dt, *_ in candle_specs]
    opens = [float(o) for _, o, _, _, _, _ in candle_specs]
    highs = [float(h) for _, _, h, _, _, _ in candle_specs]
    lows = [float(l) for _, _, _, l, _, _ in candle_specs]
    closes = [float(c) for _, _, _, _, c, _ in candle_specs]
    vols = [int(v) for _, _, _, _, _, v in candle_specs]
    last_close = closes[-1] if closes else 1000.0
    last_ts = timestamps[-1] if timestamps else int(_ist_dt(2026, 12, 7, 10, 15).astimezone(UTC).timestamp())
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "symbol": "%s.NS" % symbol,
                        "exchangeName": exchange,
                        "currency": currency,
                        "regularMarketPrice": market_price if market_price is not None else last_close,
                        "regularMarketTime": last_ts,
                    },
                    "timestamp": timestamps,
                    "indicators": {
                        "quote": [
                            {
                                "open": opens,
                                "high": highs,
                                "low": lows,
                                "close": closes,
                                "volume": vols,
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }


def _bullish_breakout_specs(base_price=1000.0, target_date=datetime.date(2026, 12, 7)):
    """Generate 24 completed 1h NSE candles ending in a clean bullish 1h breakout on target_date 10:15."""
    # Previous 3 trading days (Thu Dec 3, Fri Dec 4, plus Dec 7 09:15..10:15 = 6+6+6+1... wait 24 bars)
    trading_days = []
    d = target_date - datetime.timedelta(days=10)
    while d < target_date:
        if is_trading_day(d)[0]:
            trading_days.append(d)
        d += datetime.timedelta(days=1)
    # Take last 4 trading days before target_date (24 bars) + 09:15 on target_date
    days_used = trading_days[-4:]
    hours = [
        datetime.time(9, 15),
        datetime.time(10, 15),
        datetime.time(11, 15),
        datetime.time(12, 15),
        datetime.time(13, 15),
        datetime.time(14, 15),
    ]
    specs = []
    price = float(base_price)
    # Realistic oscillating uptrend so RSI14 sits around ~58-63 before breakout
    deltas = [3.0, -2.0, 2.5, -1.5, 3.0, -2.0]
    for idx_day, td in enumerate(days_used):
        for idx_hr, hr in enumerate(hours):
            dt = datetime.datetime.combine(td, hr).replace(tzinfo=IST)
            if idx_day < 3:
                delta = deltas[idx_hr % len(deltas)]
            else:
                delta = -1.5 if idx_hr % 2 == 0 else 1.8
            o = price
            c = price + delta
            h = max(o, c) + 1.5
            l = min(o, c) - 1.5
            price = c
            specs.append((dt, round(o, 2), round(h, 2), round(l, 2), round(c, 2), 100000))

    # Add target_date 09:15 bar (closes at 10:15 IST) as a clean breakout bar
    breakout_dt = datetime.datetime.combine(target_date, datetime.time(9, 15)).replace(tzinfo=IST)
    prev_high = max(s[2] for s in specs[-3:])
    bo_open = round(price, 2)
    bo_close = round(prev_high + 3.0, 2)
    bo_high = round(bo_close + 1.5, 2)
    bo_low = round(bo_open - 1.0, 2)
    specs.append((breakout_dt, bo_open, bo_high, bo_low, bo_close, 250000))
    return specs


def _sideways_specs(base_price=1000.0, target_date=datetime.date(2026, 12, 7)):
    """Generate 25 completed 1h candles in a flat range (should produce NO TRADE)."""
    trading_days = []
    d = target_date - datetime.timedelta(days=10)
    while d < target_date:
        if is_trading_day(d)[0]:
            trading_days.append(d)
        d += datetime.timedelta(days=1)
    hours = [
        datetime.time(9, 15), datetime.time(10, 15), datetime.time(11, 15),
        datetime.time(12, 15), datetime.time(13, 15), datetime.time(14, 15),
    ]
    specs = []
    for td in trading_days[-4:]:
        for idx, hr in enumerate(hours):
            dt = datetime.datetime.combine(td, hr).replace(tzinfo=IST)
            if idx % 2 == 0:
                specs.append((dt, base_price, base_price + 2.0, base_price - 2.0, base_price - 1.0, 50000))
            else:
                specs.append((dt, base_price - 1.0, base_price + 1.5, base_price - 2.5, base_price, 50000))
    dt_today = datetime.datetime.combine(target_date, datetime.time(9, 15)).replace(tzinfo=IST)
    specs.append((dt_today, base_price, base_price + 1.0, base_price - 2.0, base_price - 1.0, 50000))
    return specs


class CalendarAndSessionTests(unittest.TestCase):
    def test_ist_timezone_and_nse_market_hours(self):
        # 2026-12-07 is Monday (NSE trading day)
        utc_open = parse_now("2026-12-07 09:15")
        self.assertEqual(to_ist(utc_open).strftime("%Y-%m-%d %H:%M"), "2026-12-07 09:15")
        self.assertEqual(utc_open.strftime("%Y-%m-%d %H:%M"), "2026-12-07 03:45")

        self.assertFalse(is_market_open(parse_now("2026-12-07 09:14"))[0])
        self.assertTrue(is_market_open(parse_now("2026-12-07 09:15"))[0])
        self.assertTrue(is_market_open(parse_now("2026-12-07 15:29"))[0])
        self.assertFalse(is_market_open(parse_now("2026-12-07 15:30"))[0])

    def test_weekends_and_exchange_holidays_blocked(self):
        # Saturday & Sunday
        self.assertFalse(is_trading_day(datetime.date(2026, 12, 5))[0])
        self.assertFalse(is_trading_day(datetime.date(2026, 12, 6))[0])
        # Republic Day & Good Friday & Christmas
        self.assertFalse(is_trading_day(datetime.date(2026, 1, 26))[0])
        self.assertFalse(is_trading_day(datetime.date(2026, 4, 3))[0])
        self.assertFalse(is_trading_day(datetime.date(2026, 12, 25))[0])
        # Custom extra holiday
        self.assertFalse(
            is_trading_day(datetime.date(2026, 12, 7), extra_holidays={"2026-12-07": "Special Closure"})[0]
        )

    def test_completed_1h_candle_grid_and_next_scan(self):
        # 09:15 bar closes at 10:15 IST
        c_0915 = _ist_dt(2026, 12, 7, 9, 15).astimezone(UTC)
        self.assertTrue(is_valid_1h_candle_start(c_0915))
        self.assertFalse(is_candle_completed(c_0915, parse_now("2026-12-07 10:14")))
        self.assertTrue(is_candle_completed(c_0915, parse_now("2026-12-07 10:15")))

        # 15:15 is a 15-minute slice, NOT a valid 1-hour candle
        c_1515 = _ist_dt(2026, 12, 7, 15, 15).astimezone(UTC)
        self.assertFalse(is_valid_1h_candle_start(c_1515))

        # At 09:15 IST and 10:15:00 IST (within 20s grace delay), no 1h candle scan is due yet
        self.assertIsNone(current_due_scan_slot(parse_now("2026-12-07 09:15"), grace_seconds=20))
        self.assertIsNone(current_due_scan_slot(parse_now("2026-12-07 10:15:00"), grace_seconds=20))
        due_1015 = current_due_scan_slot(parse_now("2026-12-07 10:15:20"), grace_seconds=20)
        self.assertIsNotNone(due_1015)
        self.assertEqual(due_1015.strftime("%Y-%m-%d %H:%M"), "2026-12-07 10:15")
        self.assertEqual(
            next_scan_time_ist(parse_now("2026-12-07 09:15"), grace_seconds=20).strftime("%Y-%m-%d %H:%M:%S"),
            "2026-12-07 10:15:20",
        )

        nxt = next_scan_time_ist(parse_now("2026-12-07 10:20"))
        self.assertEqual(nxt.strftime("%Y-%m-%d %H:%M"), "2026-12-07 11:15")
        # After 15:15 on Friday Dec 4, next scan jumps over weekend to Monday Dec 7 10:15
        nxt_fri = next_scan_time_ist(parse_now("2026-12-04 15:20"))
        self.assertEqual(nxt_fri.strftime("%Y-%m-%d %H:%M"), "2026-12-07 10:15")


class RiskAndPositionSizingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(DEFAULT_CONFIG)
        self.pf = default_portfolio(50000.0)
        self.now = parse_now("2026-12-07 10:20")

    def _proposal(self, **over):
        p = {
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "segment": "CASH_EQUITY",
            "side": "BUY",
            "quantity": 12,
            "entry": 1340.0,
            "stop_loss": 1320.0,
            "target": 1380.0,
            "candle_timestamp": "2026-12-07T10:15:00+05:30",
            "candle_count": 25,
            "data_freshness": {"status": "FRESH", "age_minutes": 5.0},
        }
        p.update(over)
        return p

    def test_valid_trade_passes_and_includes_disclaimer(self):
        res = validate_trade(self._proposal(), self.cfg, self.pf, now_utc=self.now)
        self.assertEqual(res["verdict"], "PASS", res["reasons"])
        self.assertEqual(res["planned_risk_inr"], 240.0)
        self.assertEqual(res["risk_reward_ratio"], 2.0)
        self.assertEqual(res["safety_note"], RISK_DISCLAIMER)

    def test_position_sizing_enforces_250_max_risk_and_cash(self):
        # Risk per share = 20 -> max 12 shares (12 * 20 = 240 <= 250)
        s = compute_position_size(1340.0, 1320.0, 50000.0, 50000.0, self.cfg)
        self.assertEqual(s["qty"], 12)
        self.assertLessEqual(s["planned_risk_inr"], 250.0)

        # If 1 share risk > 250 -> 0 shares
        s_zero = compute_position_size(2600.0, 2300.0, 50000.0, 50000.0, self.cfg)
        self.assertEqual(s_zero["qty"], 0)
        self.assertEqual(s_zero["bound_by"], "max_risk_inr")

    def test_exceeding_250_risk_is_blocked(self):
        res = validate_trade(self._proposal(quantity=13), self.cfg, self.pf, now_utc=self.now)
        self.assertEqual(res["verdict"], "BLOCK")
        self.assertTrue(any("max_risk" in r for r in res["reasons"]))

    def test_invalid_stop_loss_rejected(self):
        for bad_stop in (1340.0, 1350.0, 1339.95, 0.0, -10.0, None):
            res = validate_trade(self._proposal(stop_loss=bad_stop), self.cfg, self.pf, now_utc=self.now)
            self.assertEqual(res["verdict"], "BLOCK", "stop=%r should block" % (bad_stop,))

    def test_insufficient_cash_and_margin_blocked(self):
        low_pf = default_portfolio(5000.0)
        low_pf["cash"] = 5000.0
        res = validate_trade(self._proposal(), self.cfg, low_pf, now_utc=self.now)
        self.assertEqual(res["verdict"], "BLOCK")
        self.assertTrue(any("cash:" in r for r in res["reasons"]))

    def test_watchlist_exchange_and_short_selling_blocked(self):
        self.assertEqual(
            validate_trade(self._proposal(symbol="ZOMATO"), self.cfg, self.pf, now_utc=self.now)["verdict"],
            "BLOCK",
        )
        self.assertEqual(
            validate_trade(self._proposal(exchange="BSE"), self.cfg, self.pf, now_utc=self.now)["verdict"],
            "BLOCK",
        )
        self.assertEqual(
            validate_trade(self._proposal(product="MIS"), self.cfg, self.pf, now_utc=self.now)["verdict"],
            "BLOCK",
        )
        self.assertEqual(
            validate_trade(self._proposal(side="SELL", quantity=1), self.cfg, self.pf, now_utc=self.now)["verdict"],
            "BLOCK",
        )

    def test_stale_missing_insufficient_data_and_bad_rr_blocked(self):
        res_stale = validate_trade(
            self._proposal(data_freshness={"status": "STALE", "age_minutes": 120.0}),
            self.cfg, self.pf, now_utc=self.now,
        )
        self.assertEqual(res_stale["verdict"], "BLOCK")

        res_miss = validate_trade(
            self._proposal(data_freshness={"status": "MISSING"}),
            self.cfg, self.pf, now_utc=self.now,
        )
        self.assertEqual(res_miss["verdict"], "BLOCK")

        res_short_hist = validate_trade(
            self._proposal(candle_count=10), self.cfg, self.pf, now_utc=self.now
        )
        self.assertEqual(res_short_hist["verdict"], "BLOCK")

        res_bad_rr = validate_trade(
            self._proposal(target=1345.0), self.cfg, self.pf, now_utc=self.now
        )
        self.assertEqual(res_bad_rr["verdict"], "BLOCK")

    def test_duplicate_and_daily_risk_limits(self):
        pf = default_portfolio(50000.0)
        pf["daily_risk"]["2026-12-07"] = 400.0
        res = validate_trade(self._proposal(), self.cfg, pf, now_utc=self.now)
        self.assertEqual(res["verdict"], "BLOCK")
        self.assertTrue(any("daily_risk" in r for r in res["reasons"]))

        pf2 = default_portfolio(50000.0)
        pf2["trade_history"].append({
            "date_ist": "2026-12-07",
            "symbol": "RELIANCE",
            "side": "BUY",
            "candle_timestamp": "2026-12-07T10:15:00+05:30",
        })
        res_dup = validate_trade(self._proposal(), self.cfg, pf2, now_utc=self.now)
        self.assertEqual(res_dup["verdict"], "BLOCK")
        self.assertTrue(any("duplicate" in r for r in res_dup["reasons"]))

    def test_live_trading_and_unsafe_flags_always_rejected(self):
        for key, val in (
            ("paper", False),
            ("live_enabled", True),
            ("allow_margin", True),
            ("allow_options", True),
            ("allow_short", True),
            ("manual_approval_required", False),
        ):
            bad = dict(self.cfg)
            bad[key] = val
            with self.assertRaises(IndiaConfigError):
                assert_paper_only(bad)
            with self.assertRaises(IndiaConfigError):
                validate_trade(self._proposal(), bad, self.pf, now_utc=self.now)


class MarketDataAndAnalystTests(unittest.TestCase):
    def test_uncompleted_and_off_grid_candles_are_excluded(self):
        specs = _bullish_breakout_specs(1300.0)
        # Add 10:15 candle (not yet completed at 10:30!) and 15:15 / 15:30 off-grid bars
        specs_with_incomplete = list(specs) + [
            (_ist_dt(2026, 12, 7, 10, 15), 1340.0, 1345.0, 1338.0, 1344.0, 100000),
            (_ist_dt(2026, 12, 4, 15, 15), 1330.0, 1331.0, 1329.0, 1330.5, 50000),
            (_ist_dt(2026, 12, 4, 15, 30), 1330.5, 1330.5, 1330.5, 1330.5, 0),
        ]
        payload = _make_yahoo_v8_payload("RELIANCE", specs_with_incomplete)
        series = parse_yahoo_v8_hourly(payload, "RELIANCE", now_utc=parse_now("2026-12-07 10:30"))
        self.assertTrue(series["ok"])
        # Latest completed candle must be 09:15 (closing 10:15), NOT 10:15 (still forming at 10:30)!
        self.assertEqual(series["candles"][-1]["start_ist"], "2026-12-07T09:15:00+05:30")
        self.assertEqual(series["candles"][-1]["close_ist"], "2026-12-07T10:15:00+05:30")
        self.assertGreaterEqual(series["filtered_incomplete_count"], 3)

    def test_provider_outage_never_fabricates_data(self):
        def failing_urlopen(req, timeout=15):
            raise OSError("Simulated network outage")

        prov = YahooIndiaProvider(urlopen_fn=failing_urlopen, sleep_fn=lambda _: None)
        series = prov.fetch_hourly_candles("RELIANCE", now_utc=parse_now("2026-12-07 10:20"))
        self.assertFalse(series["ok"])
        self.assertEqual(series["candles"], [])
        sig = analyze_symbol(series, DEFAULT_CONFIG, default_portfolio(50000.0), now_utc=parse_now("2026-12-07 10:20"))
        self.assertEqual(sig["action"], "NO TRADE")
        self.assertEqual(sig["data_freshness"]["status"], "MISSING")
        self.assertEqual(sig["risk_status"], "BLOCK")

    def test_wrong_exchange_or_currency_rejected(self):
        specs = _bullish_breakout_specs(1300.0)
        bad_exch = _make_yahoo_v8_payload("RELIANCE", specs, exchange="NYQ", currency="USD")
        series = parse_yahoo_v8_hourly(bad_exch, "RELIANCE", now_utc=parse_now("2026-12-07 10:20"))
        self.assertFalse(series["ok"])
        self.assertIn("Exchange mismatch", series["error"])

    def test_analyst_produces_valid_buy_and_no_trade_outputs(self):
        now = parse_now("2026-12-07 10:20")
        pf = default_portfolio(50000.0)

        buy_payload = _make_yahoo_v8_payload("RELIANCE", _bullish_breakout_specs(1300.0))
        buy_series = parse_yahoo_v8_hourly(buy_payload, "RELIANCE", now_utc=now)
        sig_buy = analyze_symbol(buy_series, DEFAULT_CONFIG, pf, now_utc=now)
        self.assertEqual(sig_buy["action"], "BUY", sig_buy)
        self.assertEqual(sig_buy["risk_status"], "PASS", sig_buy)
        self.assertLessEqual(sig_buy["planned_risk_inr"], 250.0)
        self.assertGreaterEqual(sig_buy["risk_reward_ratio"], 1.5)
        self.assertGreater(sig_buy["quantity"], 0)
        self.assertEqual(sig_buy["timeframe"], "1h")

        flat_payload = _make_yahoo_v8_payload("TCS", _sideways_specs(2600.0))
        flat_series = parse_yahoo_v8_hourly(flat_payload, "TCS", now_utc=now)
        sig_flat = analyze_symbol(flat_series, DEFAULT_CONFIG, pf, now_utc=now)
        self.assertEqual(sig_flat["action"], "NO TRADE")


class ApprovalAndPortfolioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = IndiaPaths(self.tmp.name)
        self.paths.config_path.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
        self.paths.portfolio_path.write_text(json.dumps(default_portfolio(50000.0), indent=2), encoding="utf-8")
        self.now = parse_now("2026-12-07 10:20")
        self.signal = {
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "currency": "INR",
            "action": "BUY",
            "entry": 1340.0,
            "stop_loss": 1320.0,
            "target": 1380.0,
            "quantity": 12,
            "planned_risk_inr": 240.0,
            "risk_reward_ratio": 2.0,
            "timeframe": "1h",
            "candle_timestamp": "2026-12-07T10:15:00+05:30",
            "candle_count": 25,
            "reason": "1h breakout",
            "data_freshness": {"status": "FRESH", "age_minutes": 5.0},
            "risk_status": "PASS",
        }
        self.ticket = create_ticket(self.signal, now_utc=self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reply_parser_strict_yes_and_no(self):
        self.assertEqual(parse_approval_reply("YES", self.ticket)[0], "YES")
        self.assertEqual(parse_approval_reply("yes RELIANCE", self.ticket)[0], "YES")
        self.assertEqual(parse_approval_reply("NO", self.ticket)[0], "NO")
        for bad in ("ok", "sure", "yes all", "yes?", "yes TCS", "yes but wait", ""):
            self.assertEqual(parse_approval_reply(bad, self.ticket)[0], "INVALID", bad)

    def test_yes_approval_executes_once_and_updates_portfolio_and_ledger(self):
        text = render_ticket(self.ticket)
        self.assertIn("PAPER TRADE APPROVAL TICKET", text)
        self.assertIn("RELIANCE", text)
        self.assertIn("INR 240.00", text)

        out = execute_decision(self.ticket, "YES", self.paths, now_utc=self.now, reply_text="YES")
        self.assertEqual(out["outcome"], "APPROVED_SIMULATED")
        self.assertEqual(out["ledger_record"]["status"], "SIMULATED")
        self.assertEqual(out["trade_record"]["status"], "PAPER / SIMULATED")

        pf = load_portfolio(self.paths.portfolio_path)
        buy_chg = out["trade_record"]["charges_inr"]
        self.assertGreater(buy_chg, 0.0)
        self.assertEqual(pf["cash"], round(50000.0 - 12 * 1340.0 - buy_chg, 2))
        self.assertEqual(len(pf["positions"]), 1)
        self.assertEqual(pf["positions"][0]["avg_entry_price"], 1340.0)
        self.assertEqual(pf["daily_risk"]["2026-12-07"], 240.0)

        # Duplicate approval of same ticket must fail and not touch ledger or portfolio
        with self.assertRaises(ApprovalError):
            execute_decision(self.ticket, "YES", self.paths, now_utc=self.now, reply_text="YES")
        ledger = json.loads(self.paths.ledger_path.read_text(encoding="utf-8"))
        self.assertEqual(len(ledger["orders"]), 1)

    def test_no_approval_records_rejection_without_modifying_portfolio(self):
        out = execute_decision(self.ticket, "NO", self.paths, now_utc=self.now, reply_text="NO")
        self.assertEqual(out["outcome"], "REJECTED")
        self.assertFalse(self.paths.ledger_path.exists())
        pf = load_portfolio(self.paths.portfolio_path)
        self.assertEqual(pf["cash"], 50000.0)
        self.assertEqual(pf["positions"], [])
        self.assertEqual(pf["trade_history"], [])

    def test_portfolio_buy_and_sell_accounting_and_no_shorting(self):
        apply_paper_trade(
            self.paths.portfolio_path,
            approval_id="A1", symbol="INFY", side="BUY", qty=10, price=1200.0,
            stop_loss=1180.0, target=1240.0, planned_risk_inr=200.0,
            candle_timestamp="2026-12-07T10:15:00+05:30", now_utc=self.now,
        )
        apply_paper_trade(
            self.paths.portfolio_path,
            approval_id="A2", symbol="INFY", side="BUY", qty=10, price=1220.0,
            stop_loss=1195.0, target=1260.0, planned_risk_inr=250.0,
            candle_timestamp="2026-12-07T11:15:00+05:30", now_utc=parse_now("2026-12-07 11:20"),
        )
        pf, sell_rec = apply_paper_trade(
            self.paths.portfolio_path,
            approval_id="A3", symbol="INFY", side="SELL", qty=8, price=1250.0,
            candle_timestamp="2026-12-07T12:15:00+05:30", now_utc=parse_now("2026-12-07 12:20"),
        )
        # FIFO relief: 8 shares relieved from first lot @ 1200 -> (1250 - 1200) * 8 = +400.0 realized P&L
        # Remaining: 2 @ 1200 + 10 @ 1220 = 14,600 / 12 = 1216.6667
        self.assertEqual(sell_rec["realized_pnl"], 400.0)
        self.assertEqual(pf["realized_pnl"], 400.0)
        self.assertEqual(pf["positions"][0]["qty"], 12)
        self.assertEqual(pf["positions"][0]["avg_entry_price"], 1216.6667)

        summary = portfolio_summary(pf, latest_prices={"INFY": 1260.0}, today_ist="2026-12-07")
        self.assertEqual(summary["current_exposure"], 12 * 1260.0)
        self.assertEqual(summary["unrealized_pnl"], round(12 * (1260.0 - 1216.6667), 2))
        self.assertEqual(summary["daily_risk_used_inr"], 450.0)

        # Cannot sell more than held (no shorting)
        with self.assertRaises(PortfolioError):
            apply_paper_trade(
                self.paths.portfolio_path,
                approval_id="A4", symbol="INFY", side="SELL", qty=13, price=1260.0,
                now_utc=parse_now("2026-12-07 13:20"),
            )

    def test_zerodha_sim_rejects_live_mode(self):
        cfg = dict(DEFAULT_CONFIG)
        cfg["live_enabled"] = True
        self.paths.config_path.write_text(json.dumps(cfg), encoding="utf-8")
        with self.assertRaises(IndiaConfigError):
            simulate_order(
                {"approval_id": "X1", "symbol": "RELIANCE", "side": "buy", "qty": 1},
                risk_passed_today=True,
                explicit_yes=True,
                allow_once=True,
                config_path=str(self.paths.config_path),
                ledger_path=str(self.paths.ledger_path),
            )


class SchedulerRecoveryAndCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data_dir = self.root / "offline_data"
        self.data_dir.mkdir()
        self.base_dir = self.root / "india_runtime"
        self.base_dir.mkdir()
        self.paths = IndiaPaths(self.base_dir)
        self.paths.config_path.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
        self.paths.portfolio_path.write_text(json.dumps(default_portfolio(50000.0), indent=2), encoding="utf-8")

        # Stage offline 1h data for all 4 NSE watchlist stocks
        payloads = {
            "RELIANCE": _make_yahoo_v8_payload("RELIANCE", _bullish_breakout_specs(1300.0)),
            "TCS": _make_yahoo_v8_payload("TCS", _sideways_specs(2600.0)),
            "INFY": _make_yahoo_v8_payload("INFY", _sideways_specs(1200.0)),
            "HDFCBANK": _make_yahoo_v8_payload("HDFCBANK", _sideways_specs(860.0)),
        }
        for sym, doc in payloads.items():
            (self.data_dir / ("%s.NS.json" % sym)).write_text(json.dumps(doc), encoding="utf-8")
        self.provider = OfflineIndiaProvider(self.data_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def test_scheduler_runs_hourly_dedupes_and_recovers_pending_tickets(self):
        now = parse_now("2026-12-07 10:20")
        buf = io.StringIO()
        # Run 1st cycle non-interactive -> creates 1 pending RELIANCE ticket
        with redirect_stdout(buf):
            code = run_scheduler(
                self.paths,
                self.provider,
                now_fn=lambda: now,
                sleep_fn=lambda _: None,
                out_fn=print,
                interactive=False,
                max_cycles=1,
                install_signals=False,
            )
        self.assertEqual(code, 0)
        pending = recover_pending_tickets(self.paths, now_utc=now)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["symbol"], "RELIANCE")

        # Duplicate scan of same hourly slot 10:15 must be skipped
        dup_rec = scan_once(
            self.paths, self.provider, now_utc=now, slot_label="2026-12-07 10:15", manual=False
        )
        self.assertEqual(dup_rec["status"], "DUPLICATE_SLOT_SKIPPED")

        # Restart recovery prompts user and executes YES once
        answers = iter(["YES"])
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            run_scheduler(
                self.paths,
                self.provider,
                now_fn=lambda: now,
                sleep_fn=lambda _: None,
                input_fn=lambda _prompt: next(answers),
                out_fn=print,
                interactive=True,
                max_cycles=1,
                install_signals=False,
            )
        self.assertIn("PAPER / SIMULATED", buf2.getvalue())
        self.assertEqual(len(recover_pending_tickets(self.paths, now_utc=now)), 0)
        pf = load_portfolio(self.paths.portfolio_path)
        self.assertEqual(len(pf["trade_history"]), 1)
        self.assertEqual(pf["trade_history"][0]["symbol"], "RELIANCE")

    def test_scheduler_stops_on_weekend_holiday_and_post_close(self):
        for stamp in ("2026-12-06 10:30", "2026-12-25 10:30", "2026-12-07 15:35"):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = run_scheduler(
                    self.paths,
                    self.provider,
                    now_fn=lambda s=stamp: parse_now(s),
                    sleep_fn=lambda _: None,
                    out_fn=print,
                    interactive=False,
                    install_signals=False,
                )
            self.assertEqual(code, 0)
            self.assertFalse(self.paths.pid_path.exists())

    def test_stop_command_and_cli_subcommands(self):
        # Stop sentinel creation
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(request_stop(self.paths, out_fn=print), 0)
        self.assertTrue(self.paths.stop_sentinel_path.exists())

        # CLI scan + approve + portfolio + history + signals + status
        out = io.StringIO()
        with redirect_stdout(out):
            rc = india_cli_main([
                "--base-dir", str(self.base_dir),
                "scan", "--now", "2026-12-07 10:20", "--offline", str(self.data_dir), "--no-prompt",
            ])
        self.assertEqual(rc, 0)
        self.assertIn("RELIANCE", out.getvalue())

        sig_out = io.StringIO()
        with redirect_stdout(sig_out):
            self.assertEqual(india_cli_main([
                "--base-dir", str(self.base_dir),
                "signals", "--now", "2026-12-07 10:20", "--json",
            ]), 0)
        tickets = json.loads(sig_out.getvalue())["tickets"]
        self.assertEqual(len(tickets), 1)
        aid = tickets[0]["approval_id"]

        app_out = io.StringIO()
        with redirect_stdout(app_out):
            self.assertEqual(india_cli_main([
                "--base-dir", str(self.base_dir),
                "approve", "--id", aid, "--reply", "YES", "--now", "2026-12-07 10:20",
            ]), 0)
        self.assertIn("PAPER / SIMULATED", app_out.getvalue())

        hist_out = io.StringIO()
        with redirect_stdout(hist_out):
            self.assertEqual(india_cli_main(["--base-dir", str(self.base_dir), "history"]), 0)
        self.assertIn("RELIANCE", hist_out.getvalue())

        pf_out = io.StringIO()
        with redirect_stdout(pf_out):
            self.assertEqual(india_cli_main(["--base-dir", str(self.base_dir), "portfolio", "--now", "2026-12-07 10:20"]), 0)
        self.assertIn("Available Cash", pf_out.getvalue())

        st_out = io.StringIO()
        with redirect_stdout(st_out):
            self.assertEqual(india_cli_main(["--base-dir", str(self.base_dir), "status", "--now", "2026-12-07 10:20"]), 0)
        self.assertIn("NSE Market      : OPEN", st_out.getvalue())

    def test_sell_exit_flow_on_open_position_and_subprocess_entrypoint(self):
        import subprocess
        import sys

        now = parse_now("2026-12-07 10:20")
        # Seed an open RELIANCE position with stop_loss = 1320.0
        apply_paper_trade(
            self.paths.portfolio_path,
            approval_id="SEED-001", symbol="RELIANCE", side="BUY", qty=10, price=1330.0,
            stop_loss=1320.0, target=1360.0, planned_risk_inr=100.0,
            candle_timestamp="2026-12-07T09:15:00+05:30", now_utc=parse_now("2026-12-07 09:20"),
        )
        # Make RELIANCE close below stop_loss 1320.0 at 10:15 IST
        specs = _sideways_specs(1335.0)
        last_dt = specs[-1][0]
        specs[-1] = (last_dt, 1328.0, 1329.0, 1310.0, 1312.0, 150000)
        (self.data_dir / "RELIANCE.NS.json").write_text(
            json.dumps(_make_yahoo_v8_payload("RELIANCE", specs)), encoding="utf-8"
        )

        # Subprocess `python3 -m trader.india` scan + interactive YES approval
        proc = subprocess.run(
            [
                sys.executable, "-m", "trader.india",
                "--base-dir", str(self.base_dir),
                "scan", "--now", "2026-12-07 10:20", "--offline", str(self.data_dir),
            ],
            input="YES\n",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SELL 10 share(s)", proc.stdout)
        self.assertIn("PAPER / SIMULATED", proc.stdout)

        pf = load_portfolio(self.paths.portfolio_path)
        self.assertEqual(pf["positions"], [])
        self.assertEqual(pf["realized_pnl"], -180.0)  # 10 * (1312 - 1330)

    def test_multi_hour_scheduler_advances_and_stops_at_close(self):
        # Simulate a full NSE trading day from 09:15 IST through 15:30 IST close
        current = [parse_now("2026-12-07 09:15")]

        def advance_sleep(seconds):
            current[0] = current[0] + datetime.timedelta(seconds=float(seconds))

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_scheduler(
                self.paths,
                self.provider,
                now_fn=lambda: current[0],
                sleep_fn=advance_sleep,
                out_fn=print,
                interactive=False,
                install_signals=False,
            )
        self.assertEqual(code, 0)
        scans_doc = json.loads(self.paths.scans_path.read_text(encoding="utf-8"))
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
        self.assertIn("NSE market session closed at 15:30 IST", buf.getvalue())

    def test_stale_ticket_blocked_at_late_approval_and_expired_on_recovery(self):
        # Create ticket at 10:20 IST for 10:15 candle
        sig_time = parse_now("2026-12-07 10:20")
        run_scheduler(
            self.paths,
            self.provider,
            now_fn=lambda: sig_time,
            sleep_fn=lambda _: None,
            out_fn=print,
            interactive=False,
            max_cycles=1,
            install_signals=False,
        )
        pending = recover_pending_tickets(self.paths, now_utc=sig_time)
        self.assertEqual(len(pending), 1)
        ticket = pending[0]

        # Attempt to approve 2 hours later (12:20 IST > 90 min max_candle_age_minutes)
        late_time = parse_now("2026-12-07 12:20")
        with self.assertRaises(ApprovalError):
            execute_decision(ticket, "YES", self.paths, now_utc=late_time, reply_text="YES")
        self.assertFalse(self.paths.ledger_path.exists())

        # Recovery at 12:20 IST expires the stale pending ticket
        self.assertEqual(recover_pending_tickets(self.paths, now_utc=late_time), [])
        sig_doc = json.loads(self.paths.signals_path.read_text(encoding="utf-8"))
        self.assertEqual(sig_doc["tickets"][0]["status"], "EXPIRED")

    def test_missing_exchange_or_currency_metadata_rejected_and_calendar_warning(self):
        specs = _bullish_breakout_specs(1300.0)
        missing_meta = _make_yahoo_v8_payload("RELIANCE", specs, exchange="", currency="")
        series = parse_yahoo_v8_hourly(missing_meta, "RELIANCE", now_utc=parse_now("2026-12-07 10:20"))
        self.assertFalse(series["ok"])
        self.assertIn("Exchange mismatch", series["error"])

        # Year outside 2026-2027 emits calendar warning in risk validation
        future_day = datetime.date(2028, 1, 10)  # Monday
        res = validate_trade(
            {
                "symbol": "RELIANCE",
                "exchange": "NSE",
                "segment": "CASH_EQUITY",
                "side": "BUY",
                "quantity": 10,
                "entry": 1340.0,
                "stop_loss": 1320.0,
                "target": 1380.0,
                "candle_timestamp": "2028-01-10T10:15:00+05:30",
                "candle_count": 25,
                "data_freshness": {"status": "FRESH", "age_minutes": 5.0},
            },
            DEFAULT_CONFIG,
            default_portfolio(50000.0),
            now_utc=parse_now("2028-01-10 10:20"),
        )
        self.assertTrue(any("holiday calendar covers 2026-2027 only" in w for w in res["warnings"]))

    def test_configurable_cost_model_and_slippage_accounting(self):
        cost_cfg = {
            "enabled": True,
            "slippage_bps": 10.0,          # 0.10%
            "brokerage_pct": 0.0,
            "brokerage_max_inr": 0.0,
            "stt_buy_pct": 0.1,
            "stt_sell_pct": 0.1,
            "exchange_tx_pct": 0.00307,
            "sebi_pct": 0.0001,
            "stamp_duty_buy_pct": 0.015,
            "gst_pct": 18.0,
            "dp_charge_sell_inr": 15.34,
        }
        # Negative rate rejected
        bad_cfg = dict(DEFAULT_CONFIG)
        bad_cfg["cost_model"] = {"enabled": True, "stt_buy_pct": -0.1}
        bad_cfg_path = self.root / "bad_cost_cfg.json"
        bad_cfg_path.write_text(json.dumps(bad_cfg), encoding="utf-8")
        with self.assertRaises(IndiaConfigError):
            load_config(bad_cfg_path)

        pf_path = self.root / "cost_pf.json"
        pf, buy_rec = apply_paper_trade(
            pf_path,
            approval_id="C-BUY",
            symbol="RELIANCE",
            side="BUY",
            qty=10,
            price=1000.0,
            stop_loss=980.0,
            target=1040.0,
            planned_risk_inr=200.0,
            candle_timestamp="2026-12-07T10:15:00+05:30",
            now_utc=parse_now("2026-12-07 10:20"),
            cost_model=cost_cfg,
        )
        # Slippage +10 bps on 1000.0 = 1001.0 -> gross_value 10010.0
        self.assertEqual(buy_rec["price"], 1001.0)
        self.assertGreater(buy_rec["charges_inr"], 10.0)
        self.assertEqual(pf["cash"], round(50000.0 - 10010.0 - buy_rec["charges_inr"], 2))

        pf, sell_rec = apply_paper_trade(
            pf_path,
            approval_id="C-SELL",
            symbol="RELIANCE",
            side="SELL",
            qty=10,
            price=1020.0,
            candle_timestamp="2026-12-07T11:15:00+05:30",
            now_utc=parse_now("2026-12-07 11:20"),
            cost_model=cost_cfg,
        )
        # Slippage -10 bps on 1020.0 = 1018.98; gross profit = (1018.98 - 1001.0)*10 = 179.80
        self.assertEqual(sell_rec["price"], 1018.98)
        self.assertEqual(pf["realized_pnl"], 179.8)
        self.assertEqual(pf["total_charges_inr"], round(buy_rec["charges_inr"] + sell_rec["charges_inr"], 2))
        self.assertEqual(pf["net_realized_pnl"], round(179.8 - pf["total_charges_inr"], 2))
        summary = portfolio_summary(pf, today_ist="2026-12-07")
        self.assertTrue(summary["costs_modeled"])
        self.assertEqual(summary["net_realized_pnl"], pf["net_realized_pnl"])
        self.assertEqual(pf["gross_realized_pnl"], 200.0)
        self.assertEqual(pf["total_slippage_inr"], 20.2)
        self.assertEqual(
            pf["net_realized_pnl"],
            round(pf["gross_realized_pnl"] - pf["total_charges_inr"] - pf["total_slippage_inr"], 2),
        )


class ZerodhaCostModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pf_path = self.root / "portfolio.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_delivery_buy_and_sell_charges_and_rounding(self):
        # Delivery BUY: INR 26,000 turnover (20 @ 1300)
        buy_c = estimate_trade_charges("BUY", 26000.0, ZERODHA_NSE_COST_MODEL, trade_mode="DELIVERY")
        self.assertEqual(buy_c["brokerage_inr"], 0.0)
        self.assertEqual(buy_c["stt_inr"], 26.0)           # round(26000 * 0.001) = 26
        self.assertEqual(buy_c["exchange_tx_inr"], 0.80)    # 26000 * 0.0000307 = 0.7982 -> 0.80
        self.assertEqual(buy_c["sebi_inr"], 0.03)           # 26000 * 0.000001 = 0.026 -> 0.03
        self.assertEqual(buy_c["stamp_duty_inr"], 4.0)      # round(26000 * 0.00015 = 3.90) = 4
        self.assertEqual(buy_c["gst_inr"], 0.15)            # 18% of (0 + 0.80 + 0.03) = 0.1494 -> 0.15
        self.assertEqual(buy_c["dp_charge_inr"], 0.0)
        self.assertEqual(buy_c["total_charges_inr"], 30.98)

        # Delivery SELL: INR 27,000 turnover (20 @ 1350)
        sell_c = estimate_trade_charges(
            "SELL", 27000.0, ZERODHA_NSE_COST_MODEL, trade_mode="DELIVERY", apply_dp=True
        )
        self.assertEqual(sell_c["brokerage_inr"], 0.0)
        self.assertEqual(sell_c["stt_inr"], 27.0)           # round(27000 * 0.001) = 27
        self.assertEqual(sell_c["exchange_tx_inr"], 0.83)   # 27000 * 0.0000307 = 0.8289 -> 0.83
        self.assertEqual(sell_c["sebi_inr"], 0.03)
        self.assertEqual(sell_c["stamp_duty_inr"], 0.0)     # buy side only!
        self.assertEqual(sell_c["gst_inr"], 0.15)
        self.assertEqual(sell_c["dp_charge_inr"], 15.34)
        self.assertEqual(sell_c["total_charges_inr"], 43.35)

    def test_intraday_charges_brokerage_cap_stt_stamp_and_no_dp(self):
        # Intraday BUY: INR 80,000 -> 0.03% = 24 -> capped at INR 20.00!
        buy_i = estimate_trade_charges("BUY", 80000.0, ZERODHA_NSE_COST_MODEL, trade_mode="INTRADAY")
        self.assertEqual(buy_i["brokerage_inr"], 20.0)
        self.assertEqual(buy_i["stt_inr"], 0.0)             # intraday STT on sell only!
        self.assertEqual(buy_i["exchange_tx_inr"], 2.46)    # 80000 * 0.0000307 = 2.456 -> 2.46
        self.assertEqual(buy_i["sebi_inr"], 0.08)
        self.assertEqual(buy_i["stamp_duty_inr"], 2.0)      # round(80000 * 0.00003 = 2.40) = 2
        self.assertEqual(buy_i["gst_inr"], 4.06)            # 18% of (20 + 2.46 + 0.08) = 4.0572 -> 4.06
        self.assertEqual(buy_i["dp_charge_inr"], 0.0)
        self.assertEqual(buy_i["total_charges_inr"], 28.60)

        # Intraday SELL: INR 81,000 -> 0.03% = 24.30 -> capped at INR 20.00; STT 0.025% = 20.25 -> 20
        sell_i = estimate_trade_charges("SELL", 81000.0, ZERODHA_NSE_COST_MODEL, trade_mode="INTRADAY")
        self.assertEqual(sell_i["brokerage_inr"], 20.0)
        self.assertEqual(sell_i["stt_inr"], 20.0)
        self.assertEqual(sell_i["exchange_tx_inr"], 2.49)
        self.assertEqual(sell_i["sebi_inr"], 0.08)
        self.assertEqual(sell_i["stamp_duty_inr"], 0.0)     # buy side only!
        self.assertEqual(sell_i["gst_inr"], 4.06)            # 18% of (20 + 2.49 + 0.08) = 4.0626 -> 4.06
        self.assertEqual(sell_i["dp_charge_inr"], 0.0)      # no DP on intraday!
        self.assertEqual(sell_i["total_charges_inr"], 46.63)

    def test_same_day_cnc_round_trip_reclassifies_to_intraday_and_reconciles(self):
        # Buy 20 @ 2000 (INR 40,000) & sell 20 @ 2050 (INR 41,000) same day -> INTRADAY!
        pf, buy_rec = apply_paper_trade(
            self.pf_path,
            approval_id="INTRA-B1", symbol="RELIANCE", side="BUY", qty=20, price=2000.0,
            stop_loss=1980.0, target=2040.0, planned_risk_inr=400.0,
            candle_timestamp="2026-12-07T10:15:00+05:30",
            now_utc=parse_now("2026-12-07 10:20"),
            cost_model=ZERODHA_NSE_COST_MODEL,
        )
        pf, sell_rec = apply_paper_trade(
            self.pf_path,
            approval_id="INTRA-S1", symbol="RELIANCE", side="SELL", qty=20, price=2050.0,
            candle_timestamp="2026-12-07T14:15:00+05:30",
            now_utc=parse_now("2026-12-07 14:20"),
            cost_model=ZERODHA_NSE_COST_MODEL,
        )
        self.assertEqual(sell_rec["charges_breakdown"]["trade_classification"], "INTRADAY")
        self.assertEqual(sell_rec["charges_breakdown"]["dp_charge_inr"], 0.0)

        exp_buy = estimate_trade_charges("BUY", 40000.0, ZERODHA_NSE_COST_MODEL, trade_mode="INTRADAY")["total_charges_inr"]
        exp_sell = estimate_trade_charges("SELL", 41000.0, ZERODHA_NSE_COST_MODEL, trade_mode="INTRADAY")["total_charges_inr"]
        self.assertEqual(pf["total_charges_inr"], round(exp_buy + exp_sell, 2))
        self.assertEqual(pf["gross_realized_pnl"], 1000.0)
        self.assertEqual(pf["net_realized_pnl"], round(1000.0 - pf["total_charges_inr"], 2))
        self.assertEqual(pf["cash"], round(50000.0 + pf["net_realized_pnl"], 2))

    def test_delivery_partial_sells_charge_dp_once_per_scrip_per_day(self):
        # Buy 20 @ 1300 on Day 1 (2026-12-07)
        apply_paper_trade(
            self.pf_path,
            approval_id="DEL-B1", symbol="RELIANCE", side="BUY", qty=20, price=1300.0,
            stop_loss=1285.0, target=1340.0, planned_risk_inr=300.0,
            candle_timestamp="2026-12-07T10:15:00+05:30",
            now_utc=parse_now("2026-12-07 10:20"),
            cost_model=ZERODHA_NSE_COST_MODEL,
        )
        # Sell 10 @ 1350 on Day 2 (2026-12-08 10:15) -> DP charged ONCE (15.34)
        pf, s1 = apply_paper_trade(
            self.pf_path,
            approval_id="DEL-S1", symbol="RELIANCE", side="SELL", qty=10, price=1350.0,
            candle_timestamp="2026-12-08T10:15:00+05:30",
            now_utc=parse_now("2026-12-08 10:20"),
            cost_model=ZERODHA_NSE_COST_MODEL,
        )
        self.assertEqual(s1["charges_breakdown"]["trade_classification"], "DELIVERY")
        self.assertEqual(s1["charges_breakdown"]["dp_charge_inr"], 15.34)

        # Sell remaining 10 @ 1360 later on Day 2 (2026-12-08 14:15) -> NO duplicate DP charge!
        pf, s2 = apply_paper_trade(
            self.pf_path,
            approval_id="DEL-S2", symbol="RELIANCE", side="SELL", qty=10, price=1360.0,
            candle_timestamp="2026-12-08T14:15:00+05:30",
            now_utc=parse_now("2026-12-08 14:20"),
            cost_model=ZERODHA_NSE_COST_MODEL,
        )
        self.assertEqual(s2["charges_breakdown"]["dp_charge_inr"], 0.0)
        self.assertEqual(pf["gross_realized_pnl"], 1100.0)
        self.assertEqual(pf["cash"], round(50000.0 + pf["net_realized_pnl"], 2))

    def test_partial_intraday_sells_cap_buy_brokerage_at_20_and_separate_slippage(self):
        # Buy 50 @ 2000 (INR 1,00,000) with 5 bps slippage, sell 30 + 20 same day
        cm = dict(ZERODHA_NSE_COST_MODEL)
        cm["slippage_bps"] = 5.0
        apply_paper_trade(
            self.pf_path,
            approval_id="PS-B1", symbol="RELIANCE", side="BUY", qty=50, price=2000.0,
            now_utc=parse_now("2026-12-07 10:20"), initial_capital=200000.0, cost_model=cm,
        )
        apply_paper_trade(
            self.pf_path,
            approval_id="PS-S1", symbol="RELIANCE", side="SELL", qty=30, price=2020.0,
            now_utc=parse_now("2026-12-07 11:20"), initial_capital=200000.0, cost_model=cm,
        )
        pf, s2 = apply_paper_trade(
            self.pf_path,
            approval_id="PS-S2", symbol="RELIANCE", side="SELL", qty=20, price=2030.0,
            now_utc=parse_now("2026-12-07 14:20"), initial_capital=200000.0, cost_model=cm,
        )
        # Reconcile exact buy intraday charges (capped once at INR 20) + two sell intraday charges
        buy_fill_px = 2001.0
        exp_buy = estimate_trade_charges("BUY", 50 * buy_fill_px, cm, trade_mode="INTRADAY")["total_charges_inr"]
        exp_s1 = estimate_trade_charges("SELL", 30 * 2018.99, cm, trade_mode="INTRADAY")["total_charges_inr"]
        exp_s2 = estimate_trade_charges("SELL", 20 * 2028.985, cm, trade_mode="INTRADAY")["total_charges_inr"]
        self.assertEqual(pf["total_charges_inr"], round(exp_buy + exp_s1 + exp_s2, 2))
        self.assertGreater(pf["total_slippage_inr"], 0.0)
        self.assertEqual(
            pf["net_realized_pnl"],
            round(pf["gross_realized_pnl"] - pf["total_charges_inr"] - pf["total_slippage_inr"], 2),
        )
        self.assertEqual(pf["cash"], round(200000.0 + pf["net_realized_pnl"], 2))

    def test_restart_recovery_never_duplicates_charges_and_active_config_valid(self):
        # Duplicate approval ID rejected without altering charges or cash
        apply_paper_trade(
            self.pf_path,
            approval_id="ONCE-1", symbol="RELIANCE", side="BUY", qty=10, price=1300.0,
            now_utc=parse_now("2026-12-07 10:20"), cost_model=ZERODHA_NSE_COST_MODEL,
        )
        before = load_portfolio(self.pf_path)
        with self.assertRaises(PortfolioError):
            apply_paper_trade(
                self.pf_path,
                approval_id="ONCE-1", symbol="RELIANCE", side="BUY", qty=10, price=1300.0,
                now_utc=parse_now("2026-12-07 10:25"), cost_model=ZERODHA_NSE_COST_MODEL,
            )
        after = load_portfolio(self.pf_path)
        self.assertEqual(before["cash"], after["cash"])
        self.assertEqual(before["total_charges_inr"], after["total_charges_inr"])

        # Active config check (if present on disk)
        active_cfg_path = Path(__file__).resolve().parent.parent / "trader" / "india" / "config.json"
        if active_cfg_path.exists():
            cfg = load_config(active_cfg_path)
            assert_paper_only(cfg)
            self.assertTrue(cfg["cost_model"]["enabled"])
            self.assertEqual(cfg["cost_model"]["provider"], "zerodha_nse")
            self.assertEqual(cfg["virtual_capital"], 50000.0)
            self.assertEqual(cfg["exchange"], "NSE")
            self.assertEqual(cfg["cost_model"]["slippage_bps"], 0.0)


if __name__ == "__main__":
    unittest.main()
