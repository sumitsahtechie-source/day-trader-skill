import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

ticket = load("trader-broker", "ticket")
check = load("trader-risk", "check")

CFG_PATH = os.path.join(ROOT, "trader-budget", "config.example.json")
ORDERS_PATH = os.path.join(FIX, "trader-risk", "orders-tsla.json")
PLAN_PATH = os.path.join(FIX, "trader-budget", "plan-tsla.json")
NOW = "2026-10-19 10:15"
TODAY = "2026-10-19"
AAPL = {"symbol": "AAPL", "side": "buy", "notional": "1250", "type": "market", "time_in_force": "day"}
BATCH = ["AAPL", "AXP", "GOOGL", "KO", "BAC"]
TSLA_CALL = {"symbol": "TSLA", "side": "buy", "qty": "8", "type": "market", "time_in_force": "day",
             "order_class": "bracket", "take_profit_limit_price": "370.04", "stop_loss_stop_price": "358.32"}
TSLA_PLAIN = ("BUY 8 TSLA, market, good for today / stop-loss 358.32 / take-profit 370.04 / max loss about "
              "$46.88 if the stop fills at 358.32 (it can fill worse in a fast market)")


def tsla(**over):
    with open(ORDERS_PATH) as fh:
        o = json.load(fh)["orders"][0]
    o.update(over)
    return o


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ticket.main(argv)
    return code, out.getvalue(), err.getvalue()


class ExplicitYes(unittest.TestCase):
    def yes(self, reply, order=AAPL, batch=BATCH):
        return ticket.parse_yes(reply, order, batch)[0]

    def test_plain_yes_counts(self):
        for r in ("yes", "Yes.", "YES", "y", "yes place it", "Yes, buy it", "yes AAPL", "yes $1,250 of AAPL",
                  "yes 1250"):
            self.assertTrue(self.yes(r), r)

    def test_anything_else_does_not(self):
        for r in ("", "sure", "ok", "okay", "go", "do it", "yeah", "yep", "absolutely", "send it",
                  "yes to all", "yes, all of them", "yes to the rest", "yes both",
                  "yes AXP", "yes 1000", "yes but make it 1000", "yes?", "no", "not yes",
                  "yes, wait", "yes if it is under 340"):
            self.assertFalse(self.yes(r), r)

    def test_amount_must_match_this_order(self):
        sell = {"symbol": "KO", "side": "sell", "qty": "3", "type": "market", "time_in_force": "day"}
        self.assertTrue(self.yes("yes sell 3 KO", sell))
        self.assertFalse(self.yes("yes sell 4", sell))

    def test_a_bracket_yes(self):
        o = tsla()
        for r in ("yes", "yes 8 TSLA", "yes 358.32", "yes max loss 46.88", "yes target 370.04"):
            self.assertTrue(self.yes(r, o, ["TSLA"]), r)
        for r in ("yes 9", "yes 10 TSLA", "yes but stop at 357", "yes, stop 358.32", "yes AAPL", "sure"):
            self.assertFalse(self.yes(r, o, ["TSLA", "AAPL"]), r)


class TicketShape(unittest.TestCase):
    def test_order_payload_is_normalized_for_local_simulation(self):
        o = dict(AAPL, why="from a list")
        self.assertEqual(ticket.tool_input(o), AAPL)
        self.assertEqual(ticket.tool_input({"symbol": "KO", "side": "buy", "qty": 3, "type": "limit",
                                            "limit_price": 89.5, "time_in_force": "day"}),
                         {"symbol": "KO", "side": "buy", "qty": "3", "type": "limit", "limit_price": "89.5",
                          "time_in_force": "day"})

    def test_the_bracket_call_leaves_out_why_and_plan(self):
        self.assertEqual(ticket.tool_input(tsla()), TSLA_CALL)
        self.assertEqual(ticket.fingerprint(tsla()), ticket.fingerprint(TSLA_CALL))

    def test_plain_english(self):
        self.assertEqual(ticket.plain(AAPL), "BUY $1,250 of AAPL, market order, good for today")
        self.assertEqual(ticket.plain({"symbol": "KO", "side": "sell", "qty": "1", "type": "limit",
                                       "limit_price": "95", "time_in_force": "gtc"}),
                         "SELL 1 share of KO, limit order at $95, good until canceled")
        self.assertEqual(ticket.plain(tsla()), TSLA_PLAIN)
        lim = tsla(type="limit", limit_price="364.00")
        self.assertEqual(ticket.plain(lim).split(" / ")[0], "BUY 8 TSLA, limit 364.00, good for today")
        self.assertEqual(ticket.max_loss(lim), (45.44, 358.32))
        no_plan = dict(TSLA_CALL)
        self.assertEqual(ticket.max_loss(no_plan), (None, 358.32))



class Flow(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.orders = os.path.join(self.d, "orders.json")
        shutil.copy(ORDERS_PATH, self.orders)
        self.cfg = os.path.join(self.d, "config.json")
        shutil.copy(CFG_PATH, self.cfg)
        self.risk = os.path.join(self.d, "state", "risk.json")
        self.state = os.path.join(self.d, "state", "broker.json")
        self.pf = os.path.join(self.d, "portfolio.json")
        self.none = os.path.join(self.d, "none")
        self.paper_cfg = os.path.join(self.d, "paper-us-config.json")
        self.paper_ledger = os.path.join(self.d, "simulated_orders.json")
        shutil.copy(os.path.join(ROOT, "trader", "us", "config.example.json"), self.paper_cfg)

    def tearDown(self):
        shutil.rmtree(self.d)

    def args(self, *extra, **kw):
        return list(extra) + ["--orders", self.orders, "--config", self.cfg, "--risk", self.risk,
                              "--state", self.state, "--now", kw.get("now", NOW)]

    def paper_approve(self, reply="yes", now=NOW, market="us"):
        return self.args(
            "approve", "--index", "1", "--reply", reply,
            "--allow-once", "--market", market,
            "--paper-config", self.paper_cfg,
            "--paper-ledger", self.paper_ledger,
            now=now
        )

    def run_risk(self, now=NOW):
        with redirect_stdout(io.StringIO()):
            return check.main(["--orders", self.orders, "--config", self.cfg, "--portfolio", self.pf,
                               "--prices", self.none, "--state", self.state, "--now", now, "--out", self.risk])

    def state_doc(self):
        with open(self.state) as fh:
            return json.load(fh)

    def test_nothing_is_ready_before_the_risk_check(self):
        code, text, _ = run(self.args("show"))
        self.assertEqual(code, 1)
        self.assertIn("NOT READY", text)
        self.assertNotIn("Reply \"yes\"", text)
        code, _, err = run(self.args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 1)
        self.assertIn("not ready", err)

    def test_the_full_two_yes_flow(self):
        self.assertEqual(self.run_risk(), 0)

        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(code, 0)
        self.assertIn("ORDER 1 of 1 | PAPER SIMULATION ONLY", text)
        for part in TSLA_PLAIN.split(" / "):
            self.assertIn("  " + part + "\n", text)
        self.assertIn("READY: trader-risk PASS", text)
        self.assertIn('"order_class": "bracket"', text)
        self.assertIn('"stop_loss_stop_price": "358.32"', text)
        self.assertNotIn('"plan"', text)
        self.assertNotIn('"why"', text)
        self.assertIn("Local simulation payload (not sent to any broker)", text)
        self.assertIn("local paper simulation", text)
        self.assertNotIn("place_stock_order", text)
        self.assertNotIn("Allow once", text)

        code, text, _ = run(self.args("approve", "--index", "1", "--reply", "sure"))
        self.assertEqual(code, 1)
        self.assertIn("Not recorded", text)
        self.assertFalse(os.path.exists(self.state))

        code, text, err = run(self.paper_approve())
        self.assertEqual((code, err), (0, ""))
        self.assertIn("PAPER SIMULATION RECORDED", text)
        self.assertIn("No broker was contacted", text)

        with open(self.paper_ledger) as fh:
            ledger = json.load(fh)
        self.assertEqual(len(ledger["orders"]), 1)
        simulated = ledger["orders"][0]
        self.assertEqual(simulated["status"], "SIMULATED")
        self.assertTrue(simulated["paper"])
        self.assertEqual((simulated["symbol"], simulated["side"], simulated["qty"]),
                         ("TSLA", "buy", 8.0))

        state = self.state_doc()
        self.assertEqual([r["status"] for r in state["orders"]], ["simulated"])
        self.assertTrue(state["orders"][0]["paper"])

        # A second use of the same approval must not consume another ledger entry.
        code, _, err = run(self.paper_approve())
        self.assertEqual(code, 1)
        with open(self.paper_ledger) as fh:
            self.assertEqual(len(json.load(fh)["orders"]), 1)

        # A simulated order must never be reported as broker-placed.
        code, _, err = run(self.args(
            "result", "--index", "1", "--status", "placed",
            "--broker-id", "fake-id", "--filled-qty", "8",
            "--filled-price", "364.20", "--portfolio", self.pf
        ))
        self.assertEqual(code, 1)
        self.assertIn("paper-simulation-only", err)
        self.assertIn("live order placement are disabled", err)
        self.assertFalse(os.path.exists(self.pf))

        code, text, _ = run(["log", "--state", self.state, "--now", NOW])
        self.assertIn("1 local simulation(s) today", text)
        self.assertIn("No broker orders were placed", text)

    def test_flatten_by_the_close(self):
        with open(self.pf, "w") as fh:
            json.dump({"cash": 5000.0, "positions": [
                {"ticker": "TSLA", "shares": 8}
            ]}, fh)

        self.assertEqual(self.run_risk(), 0)
        late = "2026-10-19 15:55"
        code, text, _ = run([
            "flatten", "--symbol", "TSLA", "--orders", self.orders,
            "--portfolio", self.pf, "--plan", PLAN_PATH,
            "--config", self.cfg, "--now", late
        ])
        self.assertEqual(code, 0)
        self.assertIn("SELL 8 shares of TSLA", text)

        with open(self.orders) as fh:
            doc = json.load(fh)
        self.assertEqual(ticket.tool_input(doc["orders"][0]), {
            "symbol": "TSLA", "side": "sell", "qty": "8",
            "type": "market", "time_in_force": "day"
        })

        self.assertEqual(self.run_risk(now=late), 0)
        with open(self.risk) as fh:
            self.assertEqual(json.load(fh)["results"][0]["kind"], "exit")

        code, text, _ = run(self.args("show", now=late))
        self.assertEqual(code, 0)
        self.assertIn("READY", text)

        code, text, err = run(self.paper_approve("yes sell 8 TSLA", now=late))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("PAPER SIMULATION RECORDED", text)

        with open(self.paper_ledger) as fh:
            ledger = json.load(fh)
        self.assertEqual(len(ledger["orders"]), 1)
        self.assertEqual(
            (ledger["orders"][0]["symbol"], ledger["orders"][0]["side"],
             ledger["orders"][0]["qty"], ledger["orders"][0]["status"]),
            ("TSLA", "sell", 8.0, "SIMULATED")
        )

        # Simulation is not a fill: the paper portfolio remains unchanged.
        with open(self.pf) as fh:
            portfolio = json.load(fh)
        self.assertEqual(portfolio["positions"][0]["shares"], 8)

    def test_flatten_with_the_broker_qty(self):
        code, text, _ = run(["flatten", "--symbol", "tsla", "--qty", "8", "--orders", self.orders,
                             "--portfolio", self.none, "--plan", self.none, "--config", self.cfg, "--now", NOW])
        self.assertEqual(code, 0)
        self.assertNotIn("Check it against get_open_position", text)
        self.assertEqual(run(["flatten", "--symbol", "TSLA", "--qty", "0", "--orders", self.orders])[0], 1)

    def test_an_edited_order_is_not_ready(self):
        self.run_risk()
        with open(self.orders) as fh:
            doc = json.load(fh)
        doc["orders"][0]["qty"] = "9"
        with open(self.orders, "w") as fh:
            json.dump(doc, fh)
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(code, 1)
        self.assertIn("was not in the last risk check", text)

    def test_yesterdays_check_does_not_count(self):
        self.run_risk(now="2026-10-16 10:15")
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertIn("not today", text)

    def test_india_approval_is_blocked_until_india_risk_rules_exist(self):
        self.run_risk()
        code, _, err = run(self.paper_approve(market="india"))
        self.assertEqual(code, 1)
        self.assertIn("validated for US/NYSE sessions only", err)
        self.assertFalse(os.path.exists(self.paper_ledger))

    def test_non_paper_config_blocks_both_text_and_json_tickets(self):
        self.run_risk()
        with open(self.cfg) as fh:
            cfg = json.load(fh)
        cfg["paper"] = False
        with open(self.cfg, "w") as fh:
            json.dump(cfg, fh)
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(code, 1)
        self.assertIn("BLOCKED: local simulation requires paper=true", text)
        code, payload, _ = run(self.args("show", "--index", "1", "--json"))
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(payload)["ready"])
        self.assertEqual(json.loads(payload)["execution"], "local_simulation_only")

    def test_blocked_orders_are_never_ready(self):
        self.assertEqual(self.run_risk(now="2026-10-19 09:40"), 1)
        code, text, _ = run(self.args("show", "--index", "1", now="2026-10-19 09:40"))
        self.assertIn("BLOCKED by trader-risk: window: no new entries before 09:45", text)
        code, _, _ = run(self.args("approve", "--index", "1", "--reply", "yes", now="2026-10-19 09:40"))
        self.assertEqual(code, 1)

    def test_broker_result_tracking_is_disabled_and_declines_are_logged(self):
        self.run_risk()
        code, _, err = run(self.args("result", "--index", "1", "--status", "placed"))
        self.assertEqual(code, 1)
        self.assertIn("paper-simulation-only", err)
        self.assertIn("live order placement are disabled", err)
        code, text, _ = run(self.args("decline", "--index", "1", "--reply", "no thanks"))
        self.assertEqual(code, 0)
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertIn("DONE: declined", text)

    def test_broker_profile_never_enables_real_execution(self):
        with open(self.cfg) as fh:
            c = json.load(fh)
        c["broker"] = "ibkr"
        with open(self.cfg, "w") as fh:
            json.dump(c, fh)
        self.run_risk()
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertIn("PAPER SIMULATION ONLY", text)
        self.assertIn("profile: ibkr", text)
        self.assertIn("not sent to any broker", text)
        self.assertNotIn("Interactive Brokers", text)
        self.assertNotIn("place_stock_order", text)

    def test_fill_sell_relieves_the_oldest_lot(self):
        pf = {"cash": 0, "positions": [{"ticker": "KO", "shares": 3, "lots": [
            {"id": "KO-1", "date": "2025-01-02", "shares": 2, "cost": 120.0},
            {"id": "KO-2", "date": "2026-01-02", "shares": 1, "cost": 70.0}]}]}
        with open(self.pf, "w") as fh:
            json.dump(pf, fh)
        code, text, _ = run(["fill", "--symbol", "KO", "--side", "sell", "--qty", "2.5", "--price", "90",
                             "--date", TODAY, "--portfolio", self.pf, "--config", self.cfg, "--state", self.state])
        self.assertEqual(code, 0)
        with open(self.pf) as fh:
            pf = json.load(fh)
        self.assertEqual(pf["cash"], 225.0)
        lots = pf["positions"][0]["lots"]
        self.assertEqual([l["id"] for l in lots], ["KO-2"])
        self.assertEqual(lots[0]["shares"], 0.5)
        self.assertEqual(lots[0]["cost"], 35.0)
        self.assertEqual(self.state_doc()["orders"][-1]["status"], "filled")
        code, _, err = run(["fill", "--symbol", "KO", "--side", "sell", "--qty", "5", "--price", "90",
                            "--portfolio", self.pf, "--config", self.cfg, "--state", self.state])
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
