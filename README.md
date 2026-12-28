# The Day Trader skill

11 Claude skills for day trading: scan thousands of charts, track breaking news, time every entry and exit, and replay every outcome before you risk a dollar.

Free, MIT, no signup, no API key. The tools are plain Python that read free
public data: Yahoo Finance charts, Nasdaq Trader's symbol lists, SEC EDGAR
and the House Clerk. The included order workflow is a **local paper simulator**:
it does not connect to a broker or submit real orders.

One scans thousands of charts for setups. Another tracks breaking news on
every stock you watch. One watches a setup bar by bar and tells you the moment
to get in, and another sets your stop and your target before you do. And the
craziest one is the Time Machine: before you risk a dollar, it replays the
rest of the session 10,000 times from the stock's own recent bars, plus every
past day the same setup fired, and tells you the honest odds.

And no trade goes through until you say yes. Nothing in this pack can place
an order on its own. Paper trading is the default.

> **Looking for the original Trader skill?** Copy an investor's 13F, the
> stock screener, tax lots and rebalancing live in
> [github.com/Jakeschincariol/trader-skill](https://github.com/Jakeschincariol/trader-skill).
> This repo is its day-trading sequel: the Trader skill v2.

## Install

Paste this into Claude:

```
https://github.com/Jakeschincariol/day-trader-skill

install skill
```

Or as a plugin, in Claude Code:

```
/plugin marketplace add Jakeschincariol/day-trader-skill
/plugin install day-trader-skill@day-trader-skill
```

Claude Code namespaces plugin skills, so installed as a plugin they show up as
`/day-trader-skill:trader-scanner` and so on. Copy the folders instead if you want
plain `/trader-scanner`:

```bash
git clone https://github.com/Jakeschincariol/day-trader-skill.git
cp -r day-trader-skill/trader-* ~/.claude/skills/
```

Project-local instead of global: copy the same folders into your repo's
`.claude/skills/`. No Claude Code at all? Paste any single `SKILL.md` at the
top of a chat and it runs as a mode. You lose the Python tools, but the method
works.

The tools need Python 3.8 or newer. Nothing to pip install. Before the first
run, create your private runtime configs from the templates and edit the
budget and limits for your own account:

```bash
cp trader/config.example.json trader/config.json
cp trader/us/config.example.json trader/us/config.json
```

Use `trader/us/` for the US skill pipeline, or `python3 -m trader.india` for the
dedicated India NSE cash-equity 1-hour paper-trading system (see
[India NSE Paper Trading System](#india-nse-paper-trading-system)). The US
`trader-risk` tool remains US/NYSE-only; India validation runs independently
inside `trader/india/`. Keep `"paper": true` and `"live_enabled": false`.
Runtime configs, portfolios, API credentials, and state/cache files are local
data and are excluded from the shareable release.
The SEC tools (news filings, the analyst) need a contact string: set
`"sec_user_agent": "Your Name you@example.com"` in your private config or
use the `SEC_USER_AGENT` environment variable.

## The eleven

| command | job | what it does |
| --- | --- | --- |
| `/trader-scanner` | Chart Scanner | Scans thousands of charts for setups: opening-range breakouts, flags, oversold bounces. |
| `/trader-news` | News Monitor | Tracks breaking news on every stock you watch and flags what moves it. |
| `/trader-entry` | Entry Timer | Watches a setup bar by bar and tells you the moment to get in. |
| `/trader-exit` | Exit Planner | Sets your stop and your target before you enter, so you know when to get out. |
| `/trader-timemachine` | Time Machine | Replays every possible outcome of a trade before you risk a dollar: 10,000 simulated sessions plus every past time the setup fired. |
| `/trader-risk` | Risk Manager | Checks every trade against your limits and stops anything over them. |
| `/trader-budget` | Budget Manager | Sizes every position to your budget and your max loss per trade. |
| `/trader-broker` | Paper Simulator | Checks risk and an explicit one-order yes, then records a local simulation only. No broker connection. |
| `/trader-alerts` | Price Alerts | Rings when a price, a stop or the opening bell hits. |
| `/trader-analyst` | Earnings Analyst | Reads earnings reports and sums up what changed. |
| `/trader-pelosi` | Pelosi Tracker | Reads Congress's stock-trade disclosures the minute they are filed. |

## How to use it

Everything lands in a `trader/` folder in your project, and each skill reads
what the last one wrote:

```
scanner -> news -> entry -> exit -> timemachine -> consistency -> budget -> risk -> broker (local paper simulation)
alerts: stop, target, flat by the close                                       (while it is open)
news / analyst / pelosi                                                        (on a schedule)
```

An example, the trade in the reel: Tesla, Monday October 19 2026, real data.

1. **`/trader-scanner`** at 10:15 AM ET: of the 231 charts in the reel's
   scan, 42 had closed above their 15-minute opening range. TSLA is one: range 354.47 to 362.18,
   the 10:10 candle closed at 364.18, 0.55 % over the top.
2. **`/trader-news`**: the morning's TSLA headlines, in New York time
   ("Tesla-SpaceX Merger Mania Strikes Wall Street Ahead of Earnings", 8:04,
   tagged earnings and deal). Tesla reports this week: a day trade is out
   before the close, so it is not exposed to the report.
3. **`/trader-entry`** watched TSLA bar by bar. At 10:12 it said waiting (the
   10:10 bar was still forming). At 10:15 it said triggered: the first
   5-minute close above the range, 364.18.
4. **`/trader-exit`** set the plan before the entry: stop at the range's
   midpoint, 358.32, so 5.86 a share at risk; target one times that risk,
   370.04; flat by 3:55 PM either way.
5. **`/trader-timemachine`** replayed the rest of the day 10,000 times, each
   5-minute candle drawn from TSLA's own candles at that time of day over the
   previous 59 sessions (seed 19, so anyone can repeat it): target first
   29.4 %, stop first 25.5 %, still open at the close 45.1 %. It also re-ran
   the same rule on those 59 real sessions: it fired 33 times, 13 hit the
   target, 15 the stop, 5 neither. Its verdict: close to a coin flip. That is
   the point of looking before you risk a dollar.
6. **`/trader-budget`** with a $5,000 account and a $50 max loss per trade:
   50 / 5.86 = 8 shares ($2,913.44). If the stop fills at 358.32, the loss is
   $46.88. It writes one bracket order: buy 8 TSLA, stop-loss 358.32,
   take-profit 370.04.
7. **`/trader-risk`** checks it against your limits: the max loss, the daily
   loss limit, trades per day, reward to risk, the entry window, position
   size and cash. PASS or BLOCK, with the reason.
8. **`/trader-broker`** shows the ticket in plain words. You type yes for
   that exact order, then the local simulator requires `--allow-once` and
   records one simulated order. It does not call Alpaca, Zerodha, IBKR, or any
   other broker. It does not model a real fill.
9. **`/trader-alerts`** rings on the stop, the target and at 3:55 PM to
   flatten whatever is still open.

## The tools

All standard-library Python. The data tools read public endpoints and are
polite about it.

```bash
python3 trader-scanner/scan.py universe                                # ~5,900 US stocks, Nasdaq Trader
python3 trader-scanner/scan.py daily                                   # pre-market setups, whole universe
python3 trader-scanner/scan.py orb --at 10:15                          # opening-range breakouts so far
python3 trader-news/news.py --tickers TSLA --hours 12                  # headlines, 8-Ks, today's move
python3 trader-entry/entry.py check TSLA --setup orb                   # waiting / triggered / expired
python3 trader-entry/entry.py watch TSLA --every 30                    # bar by bar until it triggers
python3 trader-exit/exit.py plan --stop or-mid --target 1R --write     # -> trader/plan.json
python3 trader-timemachine/timemachine.py run --write                  # 10,000 replays + the history
python3 trader/common/consistency.py --input trader/timemachine.json     # chronological holdout + drawdown
python3 trader-budget/size.py --write                                  # -> trader/orders.json
python3 trader-risk/check.py                                           # PASS / BLOCK per order
python3 trader-broker/ticket.py show                                   # the tickets, READY or not
python3 trader-alerts/alerts.py add --from-plan                        # stop, target, flat by close
python3 trader-alerts/alerts.py check                                  # rings what hit, once
python3 trader-analyst/facts.py TSLA                                   # quarters, growth, EPS
python3 trader-pelosi/ptr.py index --member pelosi                     # her PTRs this year
```

```bash
python3 -m unittest discover -s tests -v
```

The tests run offline, on fixtures cut from real data: TSLA's 5-minute bars
for the 60 days to October 19 2026, the 10:15 AM opening-range scan, Yahoo's
TSLA headlines that morning, the House Clerk's 2026 index, real PTR text and
real XBRL facts. They reproduce every number in the example above.

## Fine print

**Not financial advice.** This is software that reads public data and does
arithmetic. It does not know your situation and it cannot see the future.
Most people who day trade lose money. You can lose money. Decide for
yourself, and talk to a licensed professional if you need advice.

**Local paper simulation only.** `/trader-broker` checks that
`/trader-risk` passed the exact order today, requires the user's explicit yes
for that one order, and requires `--allow-once` before recording a simulation.
This project build does not connect to a brokerage, place orders, cancel orders,
or verify fills. The `result` command is disabled. `trader-risk/check.py` and
`trader-broker/ticket.py` remain US/NYSE-only, while `trader/india/` implements
an independent NSE cash-equity paper-trading engine with IST hours, exchange
holidays, and INR 250 max planned risk per trade. No options, margin, short
selling or leverage are enabled.

**A simulation is not broker paper trading.** It is a local record only. It
does not model queue position, partial fills, market impact, slippage, spreads,
fees, halts, or broker rejections. A manually entered fill is an assumption,
not a verified execution. No API keys or broker connectors are needed.

**Consistency before confidence.** The consistency audit reserves the latest
historical trades as a chronological holdout and reports R-multiple expectancy,
profit factor, drawdown, and optionally estimated costs. See
[`VALIDATION_REPORT.md`](VALIDATION_REPORT.md) for this release's fixture results. It never optimizes the
strategy or authorizes live trading. A positive historical holdout is still
only a reason to continue forward paper observation, not proof of an edge.

**The Time Machine is a simulation, not a prediction.** It is built from the
stock's own last 60 days of 5-minute bars. The future can do things those 60
days never did: an earnings report, a halt, a headline. Treat its odds as a
reality check, never as a promise.

**A stop is a plan, not a guarantee.** In a fast market or across a gap, a
stop order can fill well past its price. The max loss shown is the loss at
the stop price.

**The data is free and unofficial.** Yahoo Finance's chart endpoint is not an
official API: it can lag, change or rate-limit you. The scanner and the entry
timer read 1-minute or 5-minute bars, not every tick. Check anything that
matters against your broker before you act on it.

**Day-trading rules.** FINRA removed the $25,000 pattern-day-trader minimum
on June 4, 2026 (Regulatory Notice 26-10), and brokers may phase the change
in until October 20, 2027, so yours may still apply the old rule. If it does,
set `"pdt_guard": true` and `/trader-risk` counts your day trades.

**Congress's trades are public, not inside information.** Members must disclose
trades over $1,000 within 45 days (the STOCK Act). The Pelosi skill reads those
public filings the minute they post.

**Taxes.** Day-trading gains are short-term gains, and frequent trading makes
wash sales likely. Nothing here is tax advice.

## India NSE Paper Trading System

**NEVER PLACES REAL ORDERS.** This subsystem is permanently restricted to local
paper simulation only. There is no Zerodha API connection, no Kite Connect order
placement, no live-trading fallback, no margin, no leverage, no options, and no
short selling. Every simulated order and trade history record is explicitly
marked `PAPER / SIMULATED`.

### 1. Installation

Requires Python 3.8 or newer with standard library only (no `pip install` needed):

```bash
git clone https://github.com/Jakeschincariol/day-trader-skill.git
cd day-trader-skill
```

Optional: copy the example templates if you want to customize settings before
the first run (otherwise `python3 -m trader.india` initializes defaults
automatically on startup without overwriting existing private files):

```bash
cp trader/india/config.example.json trader/india/config.json
cp trader/india/portfolio.example.json trader/india/portfolio.json
```

### 2. Starting the system

Run the entire India paper-trading workflow with one command:

```bash
python3 -m trader.india
```

This single command starts the scanner, performs scheduled hourly 1h analysis,
runs India risk checks, displays approval tickets only when valid signals
exist, waits for your explicit `YES` or `NO`, updates the virtual INR
portfolio, and prints your portfolio and daily scan status.

### 3. How hourly scanning works

- **Watchlist**: `RELIANCE`, `TCS`, `INFY`, `HDFCBANK` (NSE cash equity only).
- **Session hours**: Starts monitoring at `09:15 IST`, runs the first scan at
  `10:15 IST` (+ `scan_grace_seconds` delay) after the `09:15-10:15` candle closes,
  repeats hourly (`10:15`, `11:15`, `12:15`, `13:15`, `14:15`, `15:15`), and
  stops automatically after NSE close at `15:30 IST`.
- **Holidays and weekends**: Does not scan on Saturdays, Sundays, or NSE
  exchange holidays (2026-2027 holiday calendar in `trader/india/calendar_nse.py`).
- **Completed 1-hour candles only**: Evaluates completed 60-minute NSE candles
  (`09:15`, `10:15`, `11:15`, `12:15`, `13:15`, `14:15` starts); partial/live
  candles and the `15:15` 15-minute bar are excluded.
- **Data provider**: Reads `*.NS` 1h charts from Yahoo Finance via
  `YahooIndiaProvider` (or deterministic local files via `--offline`). Missing
  data or outages are logged and produce `NO TRADE`; prices are never fabricated.
- **Deduplication**: Tracks scanned hourly slots and emitted `(symbol, action,
  candle_timestamp)` keys so restarts never generate duplicate scans or tickets.

### 4. How to approve a paper trade

When a completed 1-hour candle triggers a valid `BUY` or `SELL` setup and passes
every India risk rule, a readable `PAPER TRADE APPROVAL TICKET` is printed with
Entry, Stop-Loss, Target, Quantity, Planned Risk (<= INR 250), Risk/Reward,
Candle Timestamp, Freshness, and Risk Verdict.

- Type `YES` (or `yes <SYMBOL>`) to simulate that single order once via
  `trader.common.paper_engine.execute`, update `trader/india/portfolio.json`,
  and append a `PAPER / SIMULATED` entry to `trader/india/simulated_orders.json`.
- Type `NO` to reject the ticket; the rejection is logged and the portfolio is
  not modified.
- Ambiguous replies (`ok`, `sure`, `yes all`, `yes?`) are rejected. No order is
  ever executed unattended.

If you ran a scan non-interactively (`--no-prompt`), approve or reject pending
tickets later with:

```bash
python3 -m trader.india signals
python3 -m trader.india approve
python3 -m trader.india reject --id <APPROVAL_ID>
```

### 5. Portfolio and operational commands

```bash
python3 -m trader.india                 # Start automated daily scanner + approval loop
python3 -m trader.india scan            # Run one manual watchlist scan immediately
python3 -m trader.india portfolio       # View virtual capital, cash, positions, P&L, daily risk
python3 -m trader.india history         # View immutable PAPER / SIMULATED trade history
python3 -m trader.india signals         # View today's signals and pending approval tickets
python3 -m trader.india status          # Check IST market clock, scanner state, and portfolio
python3 -m trader.india stop            # Stop a running scanner cleanly
```

### 6. Risk rules

- **Initial virtual capital**: INR 50,000.
- **Maximum planned risk per trade**: 0.5% = INR 250 (`qty * (entry - stop_loss) <= 250`).
- **Timeframe & exchange**: 1h completed candles, NSE cash equity only (`RELIANCE`, `TCS`, `INFY`, `HDFCBANK`).
- **Daily limits**: Maximum INR 500 daily planned risk and maximum 2 BUY entries per IST day; duplicate same-day/same-candle trades are blocked.
- **Cash & positions**: Full cash coverage required (5% cash buffer, 50% max single-stock exposure, whole-share NSE quantities, no margin, no short selling).
- **Data & geometry**: Blocks stale/missing/insufficient candles, invalid stop/target ordering, and risk/reward below `min_reward_risk` (`1.5`).
- **Transaction costs & slippage**: Zerodha NSE Equity Delivery and Intraday charges (`cost_model.enabled: true`, `provider: "zerodha_nse"`) are enabled in `trader/india/config.json` (same-day round trips use intraday rates; overnight holds use delivery rates with INR 15.34 per-scrip-per-day DP fee on sell). `slippage_bps` defaults to `0.0` and is tracked separately when configured.
- Passing risk checks verifies rule compliance only; it never guarantees a trade is safe or profitable.

### 7. Troubleshooting

- **Scanner says market closed**: Verify IST clock and NSE holiday calendar with
  `python3 -m trader.india status`. On weekends/holidays the scanner exits cleanly.
- **Provider outage / missing data**: Yahoo Finance may rate-limit or return no
  data outside network access. Check `trader/india/state/india.log` or test
  offline fixtures with `python3 -m trader.india scan --offline <DIR> --allow-closed`.
- **Pending tickets after restart**: Re-run `python3 -m trader.india`; crash
  recovery surfaces undecided tickets from today without duplicating completed slots.
- **"Scanner is already running"**: Run `python3 -m trader.india stop` to remove
  a live PID cleanly before restarting.

### 8. How to stop the system

Press `Ctrl+C` in the terminal running `python3 -m trader.india`, or run from
another terminal:

```bash
python3 -m trader.india stop
```

### 9. Cloud Automation (OCI Always Free + Telegram & Email)

To run automated hourly NSE paper scanning when your Mac is off:

1. Configure `trader/india/.env` from [trader/india/.env.example](trader/india/.env.example) with your `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_USER_ID`, SMTP TLS credentials, and optional `GEMINI_API_KEY`.
2. Deploy with Docker on an OCI Always Free VM using [trader/india/OCI_DEPLOY.md](trader/india/OCI_DEPLOY.md) and [trader/india/docker-compose.yml](trader/india/docker-compose.yml):
   ```bash
   docker compose -f trader/india/docker-compose.yml up -d --build
   ```
3. Trade alerts arrive on **Telegram** (with `APPROVE YES` / `REJECT NO` inline buttons verified strictly against your chat ID and user ID, plus mobile commands `/start`, `/status`, `/portfolio`, `/signals`, `/history`, `/pause`, `/resume`) and **Email**. Advisory AI (disabled until an API key is set) never alters trade prices, risk, or approvals.

### 10. Dual-Market Web Dashboard, US Equities & Render + Neon Deployment

The repository also includes a unified mobile-friendly dual-market web UI
(`trader/web/`) supporting both **India NSE (`INR`)** and **US Equities (`USD`)**
in strict paper mode (`paper: true`, `live_enabled: false`):

- **Shared persistence ([trader/common/database.py](trader/common/database.py))**:
  Neon-compatible PostgreSQL (`DATABASE_URL` with `sslmode=require`) and local
  SQLite (`--sqlite`), with independent `india` (`INR`) and `us` (`USD`)
  portfolios, single-use approvals, duplicate scan-slot constraints, and
  additive `migrate_local_json_to_store(...)` JSON import.
- **US Equities 1-hour runner ([trader/us/paper_runner.py](trader/us/paper_runner.py))**:
  NYSE/NASDAQ calendar with DST and half-day support, completed 1h candle
  validation, USD risk/position limits, short selling disabled, and single-use
  `trader.common.paper_engine.execute` execution.
- **Authenticated Dashboard (`python3 -m trader.web`)**: `POST /login` /
  `POST /logout`, HMAC session cookies, `/healthz`, separate India (`INR`) and
  US (`USD`) views (balances, delayed/offline data-source status, today's
  signals, recent scans, pending tickets, trade histories), manual scan
  controls, fail-closed `TELEGRAM_WEBHOOK_SECRET` webhook handling, and
  port-443 HTTPS email via Resend/Brevo.
- **Render Free + Neon Free guide**: See
  [trader/render/RENDER_DEPLOY.md](trader/render/RENDER_DEPLOY.md) and
  [trader/render/render.yaml](trader/render/render.yaml) (kept separate from the
  OCI Always Free VM guide in [trader/india/OCI_DEPLOY.md](trader/india/OCI_DEPLOY.md)).
  On Render Free (15m idle spin-down, ephemeral disk), use manual dashboard
  scans or an explicit authenticated cron trigger (`POST /api/cron/scan`) rather
  than relying on continuous background loops.

### 11. Paper-only guarantee

Both `trader/india/` and `trader/us/` (`trader/web/`) permanently disable live
trading (`paper: true`, `live_enabled: false`, `allow_margin: false`,
`allow_options: false`, `allow_short: false`, `manual_approval_required: true`).
Any attempt to enable live execution raises `IndiaConfigError`, `USConfigError`,
or `PaperExecutionError` and is blocked.

## Files

```
trader-scanner/     SKILL.md, scan.py
trader-news/        SKILL.md, news.py
trader-entry/       SKILL.md, entry.py
trader-exit/        SKILL.md, exit.py
trader-timemachine/ SKILL.md, timemachine.py
trader-risk/        SKILL.md, check.py
trader-budget/      SKILL.md, size.py, config.example.json, targets.example.json
trader-broker/      SKILL.md, ticket.py
trader-alerts/      SKILL.md, alerts.py, alerts.example.json
trader-analyst/     SKILL.md, facts.py, metrics.example.json
trader-pelosi/      SKILL.md, ptr.py
trader/common/      paper_engine.py, consistency.py, database.py
trader/             config.example.json, portfolio.example.json
trader/us/          __init__.py, paper_runner.py, alpaca_paper.py,
                    config.example.json, portfolio.example.json
trader/india/       __main__.py, cli.py, scanner.py, analyst.py, risk.py,
                    approval.py, portfolio.py, costs.py, market_data.py,
                    calendar_nse.py, config.py, ai_reviewer.py, notifier.py,
                    telegram_bot.py, zerodha_sim.py, Dockerfile,
                    docker-compose.yml, .env.example, OCI_DEPLOY.md,
                    config.example.json, portfolio.example.json
trader/web/         __main__.py, server.py, service.py, ui.py
trader/render/      Dockerfile, render.yaml, requirements.txt, .env.example,
                    RENDER_DEPLOY.md
tests/              unittest & pytest suite + offline fixtures
.github/workflows/  ci.yml
```

MIT. Made by [Jake Schincariol](https://opusjake.ai).
