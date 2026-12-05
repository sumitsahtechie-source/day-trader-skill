import json
import tempfile
import unittest
from pathlib import Path

from trader.common.paper_engine import (
    execute, PaperExecutionError
)


class PaperEngineTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.json"
        self.ledger = self.root / "orders.json"

        self.config.write_text(json.dumps({
            "market": "india",
            "broker": "zerodha",
            "currency": "INR",
            "paper": True,
            "live_enabled": False
        }))

        self.order = {
            "approval_id": "TEST-001",
            "symbol": "RELIANCE",
            "side": "buy",
            "qty": 1
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_order(self, **gates):
        return execute(
            self.config, self.ledger, self.order, **gates
        )

    def test_valid_order_is_simulated(self):
        result = self.run_order(
            risk_passed_today=True,
            explicit_yes=True,
            allow_once=True
        )
        self.assertEqual(result["status"], "SIMULATED")

    def test_each_gate_is_mandatory(self):
        for missing in (
            "risk_passed_today",
            "explicit_yes",
            "allow_once"
        ):
            gates = {
                "risk_passed_today": True,
                "explicit_yes": True,
                "allow_once": True
            }
            gates[missing] = False

            with self.subTest(gate=missing):
                with self.assertRaises(PaperExecutionError):
                    self.run_order(**gates)

    def test_duplicate_approval_rejected(self):
        gates = dict(
            risk_passed_today=True,
            explicit_yes=True,
            allow_once=True
        )
        self.run_order(**gates)

        with self.assertRaises(PaperExecutionError):
            self.run_order(**gates)

    def test_live_mode_rejected(self):
        cfg = json.loads(self.config.read_text())
        cfg["paper"] = False
        self.config.write_text(json.dumps(cfg))

        with self.assertRaises(PaperExecutionError):
            self.run_order(
                risk_passed_today=True,
                explicit_yes=True,
                allow_once=True
            )

    def test_invalid_quantity_rejected(self):
        self.order["qty"] = -1

        with self.assertRaises(PaperExecutionError):
            self.run_order(
                risk_passed_today=True,
                explicit_yes=True,
                allow_once=True
            )

    def test_only_one_order_recorded(self):
        self.run_order(
            risk_passed_today=True,
            explicit_yes=True,
            allow_once=True
        )
        data = json.loads(self.ledger.read_text())
        self.assertEqual(len(data["orders"]), 1)


if __name__ == "__main__":
    unittest.main()
