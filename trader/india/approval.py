"""Mandatory manual YES/NO approval workflow and single-use paper execution."""

import hashlib
import json
import re
from pathlib import Path

from trader.common.paper_engine import PaperExecutionError, execute as paper_execute
from trader.india.calendar_nse import ensure_utc, ist_date_str, ist_iso, utc_now
from trader.india.config import IndiaPaths, assert_paper_only, load_config
from trader.india.portfolio import (
    PortfolioError,
    apply_paper_trade,
    atomic_write_json,
    load_portfolio,
    read_json_safe,
    with_file_lock,
)
from trader.india.risk import RISK_DISCLAIMER, validate_trade

NO_WORDS = {"no", "n", "reject", "decline", "skip", "cancel"}
BATCH_WORDS = {"all", "every", "everything", "both", "batch", "remaining", "rest"}
DOUBT_WORDS = {"no", "not", "dont", "don't", "wait", "cancel", "stop", "but", "maybe", "later", "hold", "if", "unless"}


class ApprovalError(Exception):
    """Raised when ticket approval, rejection, or paper execution fails."""


def build_approval_id(signal):
    """Deterministic approval ID for one exact NSE paper signal."""
    core = {
        "symbol": signal["symbol"],
        "exchange": "NSE",
        "side": signal["action"],
        "quantity": int(signal["quantity"]),
        "entry": float(signal["entry"]),
        "stop_loss": signal.get("stop_loss"),
        "target": signal.get("target"),
        "candle_timestamp": signal.get("candle_timestamp"),
    }
    digest = hashlib.sha256(
        json.dumps(core, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12].upper()
    day_compact = str(signal.get("candle_timestamp") or "")[:10].replace("-", "") or "INDIA"
    return "IND-%s-%s-%s-%s" % (day_compact, signal["symbol"], signal["action"], digest)


def create_ticket(signal, now_utc=None):
    """Create a pending approval ticket from a risk-passed signal."""
    if signal.get("action") not in ("BUY", "SELL"):
        raise ApprovalError("Cannot create approval ticket for action %r" % signal.get("action"))
    if signal.get("risk_status") != "PASS":
        raise ApprovalError("Cannot create approval ticket when risk_status is %r" % signal.get("risk_status"))
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    approval_id = build_approval_id(signal)
    qty = int(signal["quantity"])
    entry = float(signal["entry"])
    return {
        "approval_id": approval_id,
        "symbol": signal["symbol"],
        "exchange": "NSE",
        "segment": "CASH_EQUITY",
        "currency": "INR",
        "side": signal["action"],
        "quantity": qty,
        "entry": entry,
        "stop_loss": signal.get("stop_loss"),
        "target": signal.get("target"),
        "order_value_inr": round(qty * entry, 2),
        "planned_risk_inr": round(float(signal.get("planned_risk_inr", 0.0)), 2),
        "risk_reward_ratio": signal.get("risk_reward_ratio"),
        "timeframe": signal.get("timeframe", "1h"),
        "candle_timestamp": signal.get("candle_timestamp"),
        "candle_count": signal.get("candle_count", 0),
        "data_freshness": signal.get("data_freshness"),
        "reason": signal.get("reason", ""),
        "risk_status": "PASS",
        "risk_disclaimer": RISK_DISCLAIMER,
        "created_at_ist": ist_iso(now),
        "date_ist": ist_date_str(now),
        "status": "PENDING_APPROVAL",
        "paper": True,
        "live_enabled": False,
    }


def render_ticket(ticket):
    """Format a readable terminal approval ticket."""
    stop_txt = ("INR %.2f" % ticket["stop_loss"]) if ticket.get("stop_loss") is not None else "N/A"
    tgt_txt = ("INR %.2f" % ticket["target"]) if ticket.get("target") is not None else "N/A"
    rr_txt = ("1 : %.2f" % ticket["risk_reward_ratio"]) if ticket.get("risk_reward_ratio") is not None else "N/A"
    fresh = ticket.get("data_freshness") or {}
    fresh_txt = "%s (age: %s min)" % (fresh.get("status", "?"), fresh.get("age_minutes", "?"))

    lines = [
        "=" * 72,
        "PAPER TRADE APPROVAL TICKET | NSE CASH EQUITY | SIMULATED ONLY",
        "=" * 72,
        "Approval ID     : %s" % ticket["approval_id"],
        "Symbol / Exch   : %s (%s CASH EQUITY)" % (ticket["symbol"], ticket.get("exchange", "NSE")),
        "Action / Qty    : %s %d share(s)" % (ticket["side"], ticket["quantity"]),
        "Entry Price     : INR %.2f  (Order Value: INR %.2f)" % (ticket["entry"], ticket["order_value_inr"]),
        "Stop-Loss       : %s" % stop_txt,
        "Target          : %s" % tgt_txt,
        "Planned Risk    : INR %.2f  (Risk/Reward: %s)" % (ticket["planned_risk_inr"], rr_txt),
        "Timeframe       : %s  | Candle: %s" % (ticket.get("timeframe", "1h"), ticket.get("candle_timestamp")),
        "Data Freshness  : %s" % fresh_txt,
        "Risk Check      : %s  (%s)" % (ticket.get("risk_status"), ticket.get("risk_disclaimer", RISK_DISCLAIMER)),
        "Reason          : %s" % ticket.get("reason", ""),
        "Execution Mode  : PAPER / SIMULATED ONLY (Live trading permanently disabled)",
        "-" * 72,
    ]
    return "\n".join(lines)


def parse_approval_reply(reply, ticket):
    """Strictly parse YES or NO for one ticket. Returns ('YES'|'NO'|'INVALID', message)."""
    raw = (reply or "").strip()
    if not raw:
        return "INVALID", "Empty reply; type YES to simulate or NO to reject"
    if "?" in raw:
        return "INVALID", "Questions do not approve or reject; type YES or NO"

    words = re.findall(r"[a-z']+", raw.lower())
    if not words:
        return "INVALID", "Unrecognized reply; type YES or NO"

    first = words[0]
    if first in NO_WORDS:
        return "NO", "Explicit rejection received"

    if first not in ("yes", "y"):
        return "INVALID", "Only an explicit 'YES' approves (or 'NO' rejects); got %r" % raw

    if BATCH_WORDS & set(words):
        return "INVALID", "Approval must cover one ticket only, not a batch"
    if DOUBT_WORDS & set(words[1:]):
        return "INVALID", "Conditional or hesitant reply does not count as approval"

    sym = str(ticket.get("symbol", "")).upper()
    named = set(re.findall(r"[A-Z]{2,15}", raw.upper())) - {"YES", "Y", "NSE", "BUY", "SELL", "PAPER"}
    if named and sym not in named:
        return "INVALID", "Reply names %s, but ticket is for %s" % (", ".join(sorted(named)), sym)

    return "YES", "Explicit YES confirmed for %s %s %s" % (ticket["side"], ticket["quantity"], sym)


def _load_decisions(decisions_path):
    doc = read_json_safe(decisions_path, default={"decisions": []})
    if not isinstance(doc, dict) or not isinstance(doc.get("decisions"), list):
        return {"decisions": []}
    return doc


def _append_decision(decisions_path, record):
    def _update():
        doc = _load_decisions(decisions_path)
        doc["decisions"].append(record)
        atomic_write_json(decisions_path, doc)
        return record
    return with_file_lock(decisions_path, _update)


def _update_ticket_status(signals_path, approval_id, new_status, note=None, now_utc=None):
    if not signals_path or not Path(signals_path).exists():
        return
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()

    def _update():
        doc = read_json_safe(signals_path, default={})
        if not isinstance(doc, dict):
            return
        for t in doc.get("tickets", []):
            if t.get("approval_id") == approval_id:
                t["status"] = new_status
                t["decided_at_ist"] = ist_iso(now)
                if note:
                    t["decision_note"] = note
        atomic_write_json(signals_path, doc)

    with_file_lock(signals_path, _update)


def execute_decision(
    ticket,
    decision,
    paths,
    *,
    cfg=None,
    now_utc=None,
    reply_text=""
):
    """Execute an explicit YES or NO decision for one approval ticket.

    - YES: re-checks config & India risk rules, executes single-use paper order via
      `trader.common.paper_engine.execute`, updates virtual portfolio & ledger, logs decision.
    - NO: records rejection in decisions log without modifying portfolio or ledger.
    """
    now = ensure_utc(now_utc) if now_utc is not None else utc_now()
    loaded_cfg = cfg if cfg is not None else load_config(paths.config_path)
    assert_paper_only(loaded_cfg)

    approval_id = ticket["approval_id"]
    dec_norm = str(decision).strip().upper()
    if dec_norm not in ("YES", "NO"):
        raise ApprovalError("Decision must be 'YES' or 'NO', got %r" % decision)

    decisions_state = _load_decisions(paths.decisions_path)

    # Check if this approval_id was already decided
    for existing in decisions_state["decisions"]:
        if existing.get("approval_id") == approval_id:
            raise ApprovalError(
                "Approval ID %s was already decided (%s)" % (approval_id, existing.get("status"))
            )

    if dec_norm == "NO":
        record = {
            "approval_id": approval_id,
            "symbol": ticket["symbol"],
            "exchange": "NSE",
            "side": ticket["side"],
            "quantity": ticket["quantity"],
            "entry": ticket["entry"],
            "candle_timestamp": ticket.get("candle_timestamp"),
            "date_ist": ist_date_str(now),
            "decided_at_ist": ist_iso(now),
            "status": "REJECTED",
            "reply": reply_text or "NO",
            "paper": True,
            "live": False,
        }
        _append_decision(paths.decisions_path, record)
        _update_ticket_status(paths.signals_path, approval_id, "REJECTED", note="User rejected", now_utc=now)
        return {"outcome": "REJECTED", "decision": record, "ledger_record": None, "trade_record": None}

    # Serialize risk validation + paper_engine + portfolio write to prevent concurrent approval races
    exec_lock_path = Path(paths.ledger_path).with_suffix(".exec.lock")

    def _atomic_approve_and_record():
        decisions_now = _load_decisions(paths.decisions_path)
        for existing in decisions_now["decisions"]:
            if existing.get("approval_id") == approval_id:
                raise ApprovalError(
                    "Approval ID %s was already decided (%s)" % (approval_id, existing.get("status"))
                )

        portfolio = load_portfolio(paths.portfolio_path, initial_capital=loaded_cfg["virtual_capital"])
        verdict = validate_trade(
            ticket,
            loaded_cfg,
            portfolio,
            decisions_state=decisions_now,
            now_utc=now,
            candle_count=ticket.get("candle_count", loaded_cfg.get("min_candles", 20)),
        )
        if verdict["verdict"] != "PASS":
            raise ApprovalError(
                "Risk validation blocked execution at approval time: %s" % "; ".join(verdict["reasons"])
            )

        # Ensure paper_engine reads a validated config file on disk
        cfg_path = paths.config_path
        if not Path(cfg_path).exists():
            atomic_write_json(cfg_path, loaded_cfg)

        # Pre-check ledger uniqueness before touching simulated_orders.json
        existing_ledger = read_json_safe(paths.ledger_path, default={"orders": []})
        if isinstance(existing_ledger, dict):
            for rec in existing_ledger.get("orders", []):
                if isinstance(rec, dict) and rec.get("approval_id") == approval_id:
                    raise ApprovalError("Approval ID %s already consumed in simulated_orders.json" % approval_id)

        paper_order = {
            "approval_id": approval_id,
            "symbol": ticket["symbol"],
            "side": ticket["side"].lower(),
            "qty": int(ticket["quantity"]),
        }

        try:
            ledger_rec = paper_execute(
                cfg_path,
                paths.ledger_path,
                paper_order,
                risk_passed_today=True,
                explicit_yes=True,
                allow_once=True,
            )
        except PaperExecutionError as exc:
            raise ApprovalError("Paper engine rejected execution: %s" % exc) from exc

        try:
            updated_pf, trade_rec = apply_paper_trade(
                paths.portfolio_path,
                approval_id=approval_id,
                symbol=ticket["symbol"],
                side=ticket["side"],
                qty=ticket["quantity"],
                price=ticket["entry"],
                stop_loss=ticket.get("stop_loss"),
                target=ticket.get("target"),
                planned_risk_inr=ticket.get("planned_risk_inr", 0.0),
                candle_timestamp=ticket.get("candle_timestamp"),
                now_utc=now,
                initial_capital=loaded_cfg["virtual_capital"],
                cost_model=loaded_cfg.get("cost_model"),
            )
        except PortfolioError as exc:
            raise ApprovalError("Portfolio update failed: %s" % exc) from exc

        return ledger_rec, updated_pf, trade_rec

    ledger_rec, updated_pf, trade_rec = with_file_lock(exec_lock_path, _atomic_approve_and_record)

    dec_record = {
        "approval_id": approval_id,
        "symbol": ticket["symbol"],
        "exchange": "NSE",
        "side": ticket["side"],
        "quantity": ticket["quantity"],
        "entry": ticket["entry"],
        "stop_loss": ticket.get("stop_loss"),
        "target": ticket.get("target"),
        "planned_risk_inr": ticket.get("planned_risk_inr", 0.0),
        "candle_timestamp": ticket.get("candle_timestamp"),
        "date_ist": ist_date_str(now),
        "decided_at_ist": ist_iso(now),
        "status": "APPROVED_SIMULATED",
        "execution_mode": "PAPER / SIMULATED",
        "reply": reply_text or "YES",
        "trade_id": trade_rec["trade_id"],
        "paper": True,
        "live": False,
    }
    _append_decision(paths.decisions_path, dec_record)
    _update_ticket_status(paths.signals_path, approval_id, "APPROVED", note=trade_rec["trade_id"], now_utc=now)

    return {
        "outcome": "APPROVED_SIMULATED",
        "decision": dec_record,
        "ledger_record": ledger_rec,
        "trade_record": trade_rec,
        "portfolio": updated_pf,
    }


def notify_ticket(ticket, out_fn=print, bell=False):
    """Terminal alert banner for a newly generated approval ticket."""
    if bell:
        out_fn("\a", end="")
    out_fn("\n[ALERT] New NSE PAPER trade approval ticket ready: %s %d %s @ INR %.2f"
           % (ticket["side"], ticket["quantity"], ticket["symbol"], ticket["entry"]))
    out_fn(render_ticket(ticket))


def prompt_for_tickets(tickets, paths, *, cfg=None, now_utc=None, input_fn=input, out_fn=print, bell=False):
    """Interactively prompt the user YES/NO for each pending ticket in terminal."""
    results = []
    for ticket in tickets:
        if ticket.get("status") != "PENDING_APPROVAL":
            continue
        notify_ticket(ticket, out_fn=out_fn, bell=bell)
        while True:
            try:
                raw = input_fn("Approve this PAPER trade? Type YES to simulate, NO to reject: ")
            except EOFError:
                out_fn("Input closed; leaving ticket %s pending for manual approval." % ticket["approval_id"])
                return results
            kind, msg = parse_approval_reply(raw, ticket)
            if kind == "INVALID":
                out_fn("Invalid response: %s" % msg)
                continue
            try:
                outcome = execute_decision(
                    ticket, kind, paths, cfg=cfg, now_utc=now_utc, reply_text=raw
                )
            except ApprovalError as exc:
                out_fn("Execution blocked: %s" % exc)
                results.append({"approval_id": ticket["approval_id"], "outcome": "BLOCKED", "error": str(exc)})
                break
            if outcome["outcome"] == "APPROVED_SIMULATED":
                tr = outcome["trade_record"]
                out_fn(
                    "[PAPER / SIMULATED] Recorded %s: %s %d %s @ INR %.2f | Cash: INR %.2f"
                    % (tr["trade_id"], tr["side"], tr["qty"], tr["symbol"], tr["price"], outcome["portfolio"]["cash"])
                )
            else:
                out_fn("[REJECTED] Ticket %s declined. Portfolio unchanged." % ticket["approval_id"])
            results.append(outcome)
            break
    return results
