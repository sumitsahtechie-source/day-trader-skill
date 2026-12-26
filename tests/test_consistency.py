import contextlib
import gzip
import io
import json
import os
import tempfile
import unittest

from _load import FIX, load

consistency = load("trader/common", "consistency")
timemachine = load("trader-timemachine", "timemachine")


def sample_document():
    rows = [
        ("2026-01-02", 1.0, "target"),
        ("2026-01-05", -1.0, "stop"),
        ("2026-01-06", 1.2, "target"),
        ("2026-01-07", -1.0, "stop"),
        ("2026-01-08", 2.0, "target"),
        ("2026-01-09", -0.5, "close"),
    ]
    trades = [{
        "date": date,
        "time": "10:00 AM",
        "entry": 100.0,
        "stop": 99.0,
        "target": 102.0,
        "outcome": outcome,
        "R": value,
    } for date, value, outcome in rows]
    return {
        "created_by": "trader-timemachine",
        "source": "offline",
        "plan": {"symbol": "TEST", "side": "buy", "setup": "orb", "date": "2026-01-10"},
        "mc": {"avg_R": 0.25},
        "history": {"sessions": 20, "triggered": len(trades), "trades": trades},
    }


class ValidationTests(unittest.TestCase):
    def test_valid_document_is_split_chronologically(self):
        result = consistency.analyze(sample_document(), holdout_pct=0.34,
                                     min_trades=4, min_holdout_trades=2,
                                     round_trip_cost_bps=10)
        self.assertEqual(result["sample"]["in_sample_trades"], 3)
        self.assertEqual(result["sample"]["holdout_trades"], 3)
        self.assertEqual(result["sample"]["in_sample_last_date"], "2026-01-06")
        self.assertEqual(result["sample"]["holdout_first_date"], "2026-01-07")
        self.assertFalse(result["classification"]["live_eligible"])
        self.assertTrue(result["classification"]["paper_only"])

    def test_explicit_costs_reduce_each_trade_return(self):
        result = consistency.analyze(sample_document(), holdout_pct=0.34,
                                     round_trip_cost_bps=10, fee_per_share_side=0.005,
                                     min_trades=4, min_holdout_trades=2)
        first = result["trade_results"][0]
        self.assertAlmostEqual(first["cost_R"], 0.11, places=7)
        self.assertAlmostEqual(first["net_R"], 0.89, places=7)
        self.assertLess(result["net"]["overall"]["avg_R"], result["gross"]["overall"]["avg_R"])
        self.assertTrue(result["method"]["costs_modeled"])

    def test_missing_costs_are_not_silently_treated_as_zero(self):
        result = consistency.analyze(sample_document(), holdout_pct=0.34,
                                     min_trades=4, min_holdout_trades=2)
        self.assertIsNone(result["net"])
        self.assertEqual(result["classification"]["status"], "COSTS_NOT_MODELED")
        self.assertFalse(result["method"]["costs_modeled"])

    def test_negative_net_holdout_is_not_positive(self):
        doc = sample_document()
        for row in doc["history"]["trades"][-3:]:
            row["R"] = 0.01
        result = consistency.analyze(doc, holdout_pct=0.34,
                                     round_trip_cost_bps=1000,
                                     min_trades=4, min_holdout_trades=2)
        self.assertEqual(result["classification"]["status"], "NO_POSITIVE_NET_HOLDOUT_EDGE")

    def test_insufficient_sample_is_reported(self):
        result = consistency.analyze(sample_document(), holdout_pct=0.34,
                                     round_trip_cost_bps=10,
                                     min_trades=30, min_holdout_trades=10)
        self.assertEqual(result["classification"]["status"], "INSUFFICIENT_SAMPLE")

    def test_cost_inputs_must_be_non_negative(self):
        for kwargs in ({"round_trip_cost_bps": -1}, {"fee_per_share_side": -0.01}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(consistency.ConsistencyError):
                    consistency.analyze(sample_document(), **kwargs)

    def test_holdout_fraction_is_bounded(self):
        for value in (0.0, 0.09, 0.51, 1.0):
            with self.subTest(value=value):
                with self.assertRaises(consistency.ConsistencyError):
                    consistency.analyze(sample_document(), holdout_pct=value)

    def test_trade_dates_must_be_unique_and_chronological(self):
        duplicate = sample_document()
        duplicate["history"]["trades"][1]["date"] = duplicate["history"]["trades"][0]["date"]
        with self.assertRaises(consistency.ConsistencyError):
            consistency.analyze(duplicate)

        unordered = sample_document()
        unordered["history"]["trades"][0], unordered["history"]["trades"][1] = (
            unordered["history"]["trades"][1], unordered["history"]["trades"][0])
        with self.assertRaises(consistency.ConsistencyError):
            consistency.analyze(unordered)

    def test_invalid_numbers_and_outcomes_are_rejected(self):
        mutations = [
            lambda row: row.update({"R": float("nan")}),
            lambda row: row.update({"entry": True}),
            lambda row: row.update({"stop": 100.0}),
            lambda row: row.update({"outcome": "unknown"}),
        ]
        for mutate in mutations:
            doc = sample_document()
            mutate(doc["history"]["trades"][0])
            with self.subTest(mutation=mutate):
                with self.assertRaises(consistency.ConsistencyError):
                    consistency.analyze(doc)

    def test_triggered_count_must_match_trade_rows(self):
        doc = sample_document()
        doc["history"]["triggered"] += 1
        with self.assertRaises(consistency.ConsistencyError):
            consistency.analyze(doc)


class FixtureIntegrationTests(unittest.TestCase):
    def test_bundled_tsla_fixture_uses_historical_trades_not_monte_carlo_as_holdout(self):
        fixture = os.path.join(FIX, "trader-timemachine", "TSLA-60d5m.json.gz")
        with gzip.open(fixture, "rt", encoding="utf-8") as handle:
            chart_text = handle.read()
        plan = timemachine.normalize_plan({
            "created_by": "trader-exit", "symbol": "TSLA", "side": "buy",
            "date": "2026-10-19", "setup": "orb", "entry": 364.18,
            "entry_time": "10:15 AM", "entry_bar": 8,
            "opening_range": {"high": 362.18, "low": 354.47, "minutes": 15},
            "stop": 358.32, "stop_rule": "or_mid", "target": 370.04,
            "target_r": 1.0, "flat_by": "15:55",
        })
        replay = timemachine.time_machine(
            chart_text, plan, timemachine.parse_now("2026-10-19 10:50"), replays=1,
            seed=19, source="offline")
        result = consistency.analyze(replay)
        self.assertEqual(result["sample"]["historical_trades"], 33)
        self.assertEqual(result["sample"]["holdout_trades"], 10)
        self.assertAlmostEqual(result["gross"]["overall"]["avg_R"], -0.062, places=3)
        self.assertAlmostEqual(result["gross"]["holdout"]["avg_R"], -0.253, places=3)
        self.assertEqual(result["input"]["monte_carlo_avg_R_reported_separately"], replay["mc"]["avg_R"])
        self.assertEqual(result["classification"]["status"], "COSTS_NOT_MODELED")
        self.assertFalse(result["classification"]["live_eligible"])


class MetricsTests(unittest.TestCase):
    def test_drawdown_and_profit_factor_are_measured_in_r(self):
        trades = [
            {"date": "2026-01-01", "gross_R": 1.0},
            {"date": "2026-01-02", "gross_R": -1.0},
            {"date": "2026-01-03", "gross_R": 1.2},
            {"date": "2026-01-04", "gross_R": -1.0},
        ]
        result = consistency.summarize(trades, "gross_R")
        self.assertEqual(result["trades"], 4)
        self.assertEqual(result["wins"], 2)
        self.assertEqual(result["losses"], 2)
        self.assertAlmostEqual(result["profit_factor"], 1.1)
        self.assertAlmostEqual(result["max_drawdown_R"], 1.0)
        self.assertEqual(result["max_consecutive_losses"], 1)

    def test_empty_summary_has_json_safe_nulls(self):
        result = consistency.summarize([], "gross_R")
        self.assertEqual(result["trades"], 0)
        self.assertIsNone(result["avg_R"])
        self.assertIsNone(result["profit_factor"])


class CommandTests(unittest.TestCase):
    def test_cli_reads_writes_and_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            input_path = os.path.join(directory, "timemachine.json")
            output_path = os.path.join(directory, "consistency.json")
            with open(input_path, "w", encoding="utf-8") as handle:
                json.dump(sample_document(), handle)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = consistency.main([
                    "--input", input_path,
                    "--write", output_path,
                    "--round-trip-cost-bps", "10",
                    "--holdout-pct", "0.34",
                    "--min-trades", "4",
                    "--min-holdout-trades", "2",
                ])
            self.assertEqual(code, 0)
            self.assertIn("CONSISTENCY AUDIT", stdout.getvalue())
            self.assertIn("PAPER ONLY", stdout.getvalue())
            with open(output_path, encoding="utf-8") as handle:
                saved = json.load(handle)
            self.assertEqual(saved["created_by"], "trader-consistency")
            self.assertFalse(saved["classification"]["live_eligible"])

    def test_write_is_valid_json_and_atomic_path_created(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "nested", "audit.json")
            document = consistency.analyze(sample_document())
            consistency.write_json(path, document)
            with open(path, encoding="utf-8") as handle:
                parsed = json.load(handle)
            self.assertEqual(parsed["schema_version"], 1)


if __name__ == "__main__":
    unittest.main()
