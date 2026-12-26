---
name: trader-broker
description: >-
  Local Paper Simulator. Reviews the exact proposed order, requires a fresh
  trader-risk PASS, checks the user's explicit yes for that one ticket, and
  records one local simulated order only after --allow-once. Tracks manual
  paper fills in the local portfolio and can draft a local paper exit ticket.
  It does not connect to a broker and cannot place, cancel, or modify real
  orders. Use after /trader-risk or when reviewing a paper order.
argument-hint: "[order number]"
---

# trader-broker

This skill is a **local paper simulator**, not a broker integration. It never
contacts Alpaca, Zerodha, Interactive Brokers, or any other brokerage. It
cannot submit, cancel, replace, or close a real order. No API keys or broker
connectors are required.

A simulated order is recorded only when all three local gates pass:

1. **trader-risk passed this exact order today**, matched by its fingerprint.
2. **The user typed an explicit yes for this one order** in the chat. The
   parser rejects batch approvals, vague replies, conditions, and mismatched
   symbols or amounts.
3. **The command includes `--allow-once`**, which authorizes one local
   simulation only.

These gates do not cause a real execution. The ledger entry is a simulated
record; it does not mean an order was routed or filled at a market price.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

## Commands

```bash
python3 "${CLAUDE_SKILL_DIR}/ticket.py" show
python3 "${CLAUDE_SKILL_DIR}/ticket.py" show --index 1 --json
python3 "${CLAUDE_SKILL_DIR}/ticket.py" approve --index 1 --reply "yes" --market us --allow-once
python3 "${CLAUDE_SKILL_DIR}/ticket.py" decline --index 1 --reply "no"
python3 "${CLAUDE_SKILL_DIR}/ticket.py" fill --symbol TSLA --side buy --qty 1 --price 100
python3 "${CLAUDE_SKILL_DIR}/ticket.py" flatten --symbol TSLA
python3 "${CLAUDE_SKILL_DIR}/ticket.py" log
```

`approve` requires `--market us` for an executable simulation. The India
profile files are retained as templates, but approval is deliberately blocked
because this release's Risk Manager validates US/NYSE sessions only. The US
profile must keep `"paper": true` and `"live_enabled": false`. A second
attempt to consume the same approval ID is rejected.

The `result` command is intentionally disabled in this build. In particular,
a local simulation cannot be marked as broker-placed. The `fill` command is a
manual paper-ledger entry only; it updates `trader/portfolio.json` and records
what the user says happened in their paper exercise. It does not query a broker
or verify an exchange fill.

## What it reads and writes

| file | purpose |
| --- | --- |
| `trader/orders.json` | proposed orders from trader-budget or a local flatten ticket |
| `trader/config.json` | user-defined risk limits and paper-mode preference |
| `trader/state/risk.json` | today's risk verdicts; only a PASS for this fingerprint is READY |
| `trader/state/broker.json` | local yes/no and simulation decision history |
| `trader/us/config.json` | US paper-simulation profile |
| `trader/us/simulated_orders.json` | US local simulation ledger |
| `trader/india/config.json` | reserved India profile template; approval disabled pending India-specific risk/session validation |
| `trader/india/simulated_orders.json` | reserved, unused India ledger path |
| `trader/portfolio.json` | manually maintained paper cash, shares, and cost lots |
| `trader/plan.json` | optional flat-by time for a local exit proposal |

## Steps: record one paper simulation

1. Run `trader-risk/check.py`. If any order is blocked, do not try to bypass
   the block. Fix the source data or skip the trade.
2. Run `ticket.py show`. It prints the exact order proposal and states that
   the payload is local only. It does not call a broker tool.
3. Show one ticket and ask the user for an explicit yes or no. Never combine
   multiple tickets into one approval.
4. After an exact yes, run `ticket.py approve --index N --reply "<exact reply>"
   --market us --allow-once`. The local simulator checks the risk fingerprint
   again and records one simulated order. India approval is blocked.
5. Confirm the output says `PAPER SIMULATION RECORDED` and `No broker was
   contacted. No real order was placed.` Do not describe it as an order sent,
   submitted, accepted, or filled.

A changed order needs a new risk check and a new yes. Yesterday's risk check
never authorizes today's ticket. A yes for one ticket never approves a batch.

## Manual paper fills and exit tickets

`ticket.py fill` manually adjusts the local paper portfolio. The user must
supply the side, quantity, and assumed fill price. The tool does not retrieve
or validate those values. Do not present a manual paper fill as a broker fill.

`ticket.py flatten` writes a proposed local sell ticket based on the paper
portfolio, or on a manually supplied `--qty`. It does not close a position.
Run trader-risk and the local approval flow before recording the exit
simulation. The local portfolio changes only when a manual `fill` is entered.

## Rules and limits

- A PASS is only a configured risk check, not a recommendation or prediction.
- A simulated order is not a broker order, a real fill, or proof that a stop
  or target could have been executed at the modeled price.
- The local simulator does not model queue position, partial fills, market
  impact, slippage, spread, fees, halts, or rejected broker orders.
- Never say an order was placed, accepted, or filled based only on a local
  simulation record.
- Never request, read, store, or repeat API keys or passwords. They are not
  needed by this paper-only build.
- Do not change `paper` to false or `live_enabled` to true. This software is
  not tested or enabled for live execution.
- Keep options, margin, short selling, and leverage disabled.
- Do not infer future profitability from historical tests, Monte Carlo
  simulations, or a passing software test suite.

**Not financial advice.** This is educational software, not a recommendation
to trade. Day trading can cause rapid losses, including losses larger than an
expected stop amount.
