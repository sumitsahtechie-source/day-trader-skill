#!/usr/bin/env python3
"""Audit historical trade outcomes from trader-timemachine.

This is a descriptive validation tool, not a strategy optimizer or a broker.
It keeps chronological order, reserves the latest observations as a holdout,
reports R-multiple drawdown, and optionally models estimated round-trip costs.
It never authorizes live trading.

Example:
    python3 trader/common/consistency.py \
        --input trader/timemachine.json \
        --round-trip-cost-bps 12 \
        --fee-per-share-side 0.005 \
        --write trader/state/consistency.json
"""

import argparse
import datetime
import json
import math
import os
import statistics
import sys
import tempfile


class ConsistencyError(Exception):
    """Invalid input or analysis settings."""


def _number(value, label, positive=False):
    if isinstance(value, bool):
        raise ConsistencyError("%s must be a finite number" % label)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ConsistencyError("%s must be a finite number" % label)
    if not math.isfinite(number):
        raise ConsistencyError("%s must be a finite number" % label)
    if positive and number <= 0:
        raise ConsistencyError("%s must be greater than zero" % label)
    return number


def _validate_and_normalize(document):
    if not isinstance(document, dict):
        raise ConsistencyError("input must be a trader-timemachine JSON object")
    history = document.get("history")
    if not isinstance(history, dict):
        raise ConsistencyError("input has no valid history section")
    raw_trades = history.get("trades")
    if not isinstance(raw_trades, list):
        raise ConsistencyError("history.trades must be a list")

    trades = []
    previous_date = None
    seen_dates = set()
    for index, raw in enumerate(raw_trades, 1):
        label = "history.trades[%d]" % (index - 1)
        if not isinstance(raw, dict):
            raise ConsistencyError("%s must be an object" % label)
        date_text = str(raw.get("date") or "")
        try:
            date_value = datetime.date.fromisoformat(date_text)
        except ValueError:
            raise ConsistencyError("%s.date must be YYYY-MM-DD" % label)
        if date_text in seen_dates:
            raise ConsistencyError("duplicate historical trade date: %s" % date_text)
        if previous_date is not None and date_value < previous_date:
            raise ConsistencyError("historical trades must already be in chronological order")
        seen_dates.add(date_text)
        previous_date = date_value

        outcome = str(raw.get("outcome") or "").lower()
        if outcome not in ("target", "stop", "close"):
            raise ConsistencyError("%s.outcome must be target, stop, or close" % label)
        entry = _number(raw.get("entry"), label + ".entry", positive=True)
        stop = _number(raw.get("stop"), label + ".stop", positive=True)
        risk_per_share = abs(entry - stop)
        if risk_per_share <= 0:
            raise ConsistencyError("%s must have non-zero entry-to-stop risk" % label)
        gross_r = _number(raw.get("R"), label + ".R")
        trades.append({
            "date": date_text,
            "time": str(raw.get("time") or ""),
            "outcome": outcome,
            "entry": entry,
            "stop": stop,
            "target": _number(raw.get("target"), label + ".target", positive=True),
            "risk_per_share": risk_per_share,
            "gross_R": gross_r,
        })

    if history.get("triggered") is not None:
        triggered = history.get("triggered")
        if isinstance(triggered, bool) or not isinstance(triggered, int) or triggered != len(trades):
            raise ConsistencyError("history.triggered does not match the number of history.trades")
    return history, trades


def _max_drawdown(values):
    """Largest peak-to-trough decline in a cumulative R-multiple curve."""
    cumulative = 0.0
    peak = 0.0
    worst = 0.0
    for value in values:
        cumulative += value
        if cumulative > peak:
            peak = cumulative
        drawdown = peak - cumulative
        if drawdown > worst:
            worst = drawdown
    return worst


def summarize(trades, result_key):
    values = [trade[result_key] for trade in trades]
    if not values:
        return {
            "trades": 0, "wins": 0, "losses": 0, "breakeven": 0,
            "win_rate": None, "total_R": 0.0, "avg_R": None,
            "median_R": None, "profit_factor": None,
            "max_drawdown_R": 0.0, "max_consecutive_losses": 0,
            "months": 0, "positive_months": None,
        }

    wins = [value for value in values if value > 0]
    losses = [value for value in values if value < 0]
    gross_profit = math.fsum(wins)
    gross_loss = abs(math.fsum(losses))
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else None

    current_losses = 0
    max_losses = 0
    monthly = {}
    for trade, value in zip(trades, values):
        current_losses = current_losses + 1 if value < 0 else 0
        max_losses = max(max_losses, current_losses)
        monthly.setdefault(trade["date"][:7], []).append(value)

    positive_months = sum(1 for monthly_values in monthly.values()
                          if math.fsum(monthly_values) > 0)
    return {
        "trades": len(values),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": len(values) - len(wins) - len(losses),
        "win_rate": round(len(wins) / float(len(values)), 6),
        "total_R": round(math.fsum(values), 6),
        "avg_R": round(statistics.mean(values), 6),
        "median_R": round(statistics.median(values), 6),
        "profit_factor": round(profit_factor, 6) if profit_factor is not None else None,
        "max_drawdown_R": round(_max_drawdown(values), 6),
        "max_consecutive_losses": max_losses,
        "months": len(monthly),
        "positive_months": round(positive_months / float(len(monthly)), 6),
    }


def analyze(document, holdout_pct=0.30, round_trip_cost_bps=None,
            fee_per_share_side=None, min_trades=30, min_holdout_trades=10):
    """Create a chronological holdout report from a Time Machine JSON document.

    round_trip_cost_bps is the estimated all-in round-trip cost as basis points
    of entry notional. fee_per_share_side is an additional per-share fee charged
    on each side (entry and exit). Costs are omitted unless at least one input
    is explicitly supplied; no zero-cost assumption is silently made.
    """
    history, trades = _validate_and_normalize(document)
    holdout_pct = _number(holdout_pct, "holdout_pct")
    if not 0.10 <= holdout_pct <= 0.50:
        raise ConsistencyError("holdout_pct must be between 0.10 and 0.50")
    if isinstance(min_trades, bool) or not isinstance(min_trades, int) or min_trades < 2:
        raise ConsistencyError("min_trades must be an integer of at least 2")
    if (isinstance(min_holdout_trades, bool) or not isinstance(min_holdout_trades, int)
            or min_holdout_trades < 1):
        raise ConsistencyError("min_holdout_trades must be a positive integer")

    costs_modeled = round_trip_cost_bps is not None or fee_per_share_side is not None
    bps = _number(round_trip_cost_bps, "round_trip_cost_bps") if round_trip_cost_bps is not None else 0.0
    fee = _number(fee_per_share_side, "fee_per_share_side") if fee_per_share_side is not None else 0.0
    if bps < 0 or fee < 0:
        raise ConsistencyError("cost assumptions cannot be negative")

    enriched = []
    for trade in trades:
        row = dict(trade)
        if costs_modeled:
            cost_per_share = trade["entry"] * bps / 10000.0 + 2.0 * fee
            cost_r = cost_per_share / trade["risk_per_share"]
            row["estimated_round_trip_cost_per_share"] = round(cost_per_share, 8)
            row["cost_R"] = round(cost_r, 8)
            row["net_R"] = round(trade["gross_R"] - cost_r, 8)
        enriched.append(row)

    count = len(enriched)
    if count >= 2:
        split_at = int(count * (1.0 - holdout_pct))
        split_at = max(1, min(count - 1, split_at))
    else:
        split_at = count
    in_sample = enriched[:split_at]
    holdout = enriched[split_at:]

    result_key = "net_R" if costs_modeled else "gross_R"
    gross_sections = {
        "overall": summarize(enriched, "gross_R"),
        "in_sample": summarize(in_sample, "gross_R"),
        "holdout": summarize(holdout, "gross_R"),
    }
    net_sections = None
    if costs_modeled:
        net_sections = {
            "overall": summarize(enriched, "net_R"),
            "in_sample": summarize(in_sample, "net_R"),
            "holdout": summarize(holdout, "net_R"),
        }

    if count < min_trades or len(holdout) < min_holdout_trades:
        status = "INSUFFICIENT_SAMPLE"
        reason = ("Need at least %d historical trades and %d chronological holdout trades; found %d and %d."
                  % (min_trades, min_holdout_trades, count, len(holdout)))
    elif not costs_modeled:
        status = "COSTS_NOT_MODELED"
        reason = "Sample size is adequate for a preliminary review, but transaction costs were not supplied."
    else:
        holdout_metrics = net_sections["holdout"]
        if holdout_metrics["avg_R"] is None or holdout_metrics["avg_R"] <= 0:
            status = "NO_POSITIVE_NET_HOLDOUT_EDGE"
            reason = "The chronological holdout has non-positive average R after the supplied cost assumptions."
        elif holdout_metrics["profit_factor"] is not None and holdout_metrics["profit_factor"] <= 1.0:
            status = "NO_POSITIVE_NET_HOLDOUT_EDGE"
            reason = "The chronological holdout profit factor is not above 1 after the supplied cost assumptions."
        else:
            status = "POSITIVE_HOLDOUT_SIGNAL_ONLY"
            reason = "The chronological holdout is positive after modeled costs; forward paper validation is still required."

    plan = document.get("plan") if isinstance(document.get("plan"), dict) else {}
    mc = document.get("mc") if isinstance(document.get("mc"), dict) else {}
    return {
        "created_by": "trader-consistency",
        "schema_version": 1,
        "input": {
            "source": document.get("source"),
            "symbol": plan.get("symbol"),
            "side": plan.get("side"),
            "setup": plan.get("setup"),
            "plan_date": plan.get("date"),
            "historical_sessions": history.get("sessions"),
            "monte_carlo_avg_R_reported_separately": mc.get("avg_R"),
        },
        "method": {
            "split": "chronological_holdout",
            "holdout_fraction": holdout_pct,
            "costs_modeled": costs_modeled,
            "round_trip_cost_bps": bps if costs_modeled else None,
            "fee_per_share_side": fee if costs_modeled else None,
            "metrics_used_for_classification": result_key,
            "minimum_total_trades": min_trades,
            "minimum_holdout_trades": min_holdout_trades,
            "caveats": [
                "A chronological holdout is a diagnostic, not a true forward test if the strategy was tuned on this history.",
                "The supplied Time Machine history is historical replay, not a live fill record.",
                "Cost results are estimates based only on the assumptions supplied by the user.",
                "Monte Carlo replay statistics are shown separately and are not counted as observed trades.",
            ],
        },
        "sample": {
            "historical_sessions": history.get("sessions"),
            "historical_trades": count,
            "in_sample_trades": len(in_sample),
            "holdout_trades": len(holdout),
            "in_sample_last_date": in_sample[-1]["date"] if in_sample else None,
            "holdout_first_date": holdout[0]["date"] if holdout else None,
            "holdout_last_date": holdout[-1]["date"] if holdout else None,
        },
        "gross": gross_sections,
        "net": net_sections,
        "classification": {
            "status": status,
            "reason": reason,
            "paper_only": True,
            "live_eligible": False,
        },
        "trade_results": enriched,
    }


def write_json(path, document):
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        os.makedirs(directory)
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=os.path.basename(path) + ".",
                                         suffix=".tmp", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except (OSError, TypeError, ValueError) as exc:
        raise ConsistencyError("could not write consistency report") from exc
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def report(document):
    classification = document["classification"]
    sample = document["sample"]
    lines = [
        "CONSISTENCY AUDIT | %s %s | %s" % (
            document["input"].get("symbol") or "UNKNOWN",
            document["input"].get("setup") or "setup",
            classification["status"]),
        "Historical trades: %d | chronological holdout: %d (%s to %s)" % (
            sample["historical_trades"], sample["holdout_trades"],
            sample["holdout_first_date"] or "n/a", sample["holdout_last_date"] or "n/a"),
        "",
    ]
    for title, section in (("GROSS", document["gross"]), ("AFTER ESTIMATED COSTS", document["net"])):
        if section is None:
            continue
        lines.append(title)
        for name in ("overall", "in_sample", "holdout"):
            metrics = section[name]
            avg = "n/a" if metrics["avg_R"] is None else "%+.3fR" % metrics["avg_R"]
            pf = "n/a" if metrics["profit_factor"] is None else "%.2f" % metrics["profit_factor"]
            dd = "%.2fR" % metrics["max_drawdown_R"]
            lines.append("  %-10s %2d trades | avg %8s | PF %5s | max DD %s" % (
                name, metrics["trades"], avg, pf, dd))
        lines.append("")
    lines.append(classification["reason"])
    lines.append("PAPER ONLY. This report never authorizes live trading or proves future profitability.")
    if not document["method"]["costs_modeled"]:
        lines.append("Costs not modeled: rerun with your estimated round-trip costs before judging net edge.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Audit historical trade consistency from trader-timemachine.")
    parser.add_argument("--input", default="trader/timemachine.json", help="Time Machine JSON result")
    parser.add_argument("--write", nargs="?", const="trader/state/consistency.json",
                        metavar="PATH", help="write the audit JSON (default trader/state/consistency.json)")
    parser.add_argument("--holdout-pct", type=float, default=0.30,
                        help="fraction of latest trades reserved chronologically (0.10 to 0.50)")
    parser.add_argument("--round-trip-cost-bps", type=float,
                        help="estimated all-in round-trip cost as basis points of entry notional")
    parser.add_argument("--fee-per-share-side", type=float,
                        help="additional estimated fee per share on each side; counted twice")
    parser.add_argument("--min-trades", type=int, default=30)
    parser.add_argument("--min-holdout-trades", type=int, default=10)
    args = parser.parse_args(argv)

    try:
        with open(args.input, encoding="utf-8") as handle:
            source = json.load(handle)
        document = analyze(source, args.holdout_pct, args.round_trip_cost_bps,
                           args.fee_per_share_side, args.min_trades, args.min_holdout_trades)
        print(report(document))
        if args.write:
            write_json(args.write, document)
            print("Wrote %s." % args.write)
        return 0
    except (OSError, ValueError, ConsistencyError) as exc:
        print("consistency.py: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
