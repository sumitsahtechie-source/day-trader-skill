# Release validation report

Validation date: 2026-12-28 (Dual-Market Release Audit)

## India NSE Paper Trading System

### Exact startup command

```bash
python3 -m trader.india
```

Additional India CLI commands:
- `python3 -m trader.india scan` (run one manual watchlist scan)
- `python3 -m trader.india portfolio` (view virtual INR portfolio and daily risk)
- `python3 -m trader.india history` (view immutable `PAPER / SIMULATED` trade history)
- `python3 -m trader.india signals` (view today's signals and pending approval tickets)
- `python3 -m trader.india approve` / `reject` (decide pending tickets)
- `python3 -m trader.india status` (check IST clock, NSE session state, and scanner status)
- `python3 -m trader.india stop` (stop the scanner cleanly)

### Files created and modified

- `trader/india/__init__.py` (created: India package exports)
- `trader/india/__main__.py` (created: `python3 -m trader.india` entrypoint)
- `trader/india/config.py` (created: config loader, `IndiaPaths`, permanent `assert_paper_only` guard)
- `trader/india/calendar_nse.py` (created: IST timezone, 2026-2027 NSE holiday calendar, 09:15-15:30 IST hours, completed 1-hour candle grid)
- `trader/india/market_data.py` (created: `MarketDataProvider` interface, `YahooIndiaProvider` for `*.NS`, `OfflineIndiaProvider`)
- `trader/india/portfolio.py` (created: atomic file-locked virtual INR portfolio, FIFO lot tracking, same-day intraday vs overnight delivery classification, Zerodha cost/slippage deduction, immutable `trade_history`)
- `trader/india/costs.py` (created: Zerodha resident-individual NSE Equity Delivery & Intraday statutory/brokerage calculator with separate slippage tracking)
- `trader/india/risk.py` (created: independent 10-point India NSE risk engine, dynamic candle-age validation, INR 250 max risk position sizing, rule-only disclaimer)
- `trader/india/analyst.py` (created: 1-hour technical signal evaluator returning `BUY` / `SELL` / `NO TRADE` with freshness and risk status)
- `trader/india/approval.py` (created: terminal approval tickets, strict YES/NO validation, single-use `paper_engine.execute` integration)
- `trader/india/ai_reviewer.py` (created: optional Gemini/OpenAI advisory reviewer; disabled unless enabled + API key set; read-only)
- `trader/india/notifier.py` (created: Telegram Bot API & SMTP TLS Email alerts with independent per-channel deduplication)
- `trader/india/telegram_bot.py` (created: outbound `getUpdates` poller with strict chat_id + user_id checks and stale-ticket expiration)
- `trader/india/Dockerfile`, `trader/india/docker-compose.yml`, `trader/india/.env.example`, `trader/india/OCI_DEPLOY.md` (created: OCI Always Free container runtime & deployment guide)
- `trader/india/scanner.py` (updated: `--cloud` headless loop, `scan_grace_seconds`, Telegram/Email notification dispatch, EOD & outage notices)
- `trader/india/cli.py` (updated: `--cloud`, `--notify`, corrupt-portfolio overwrite protection)
- `trader/india/config.py`, `trader/india/config.example.json` (updated: `INDIA_DATA_DIR`, `scan_grace_seconds`, `notifications`, `ai_review`)
- `trader/india/calendar_nse.py` (updated: `grace_seconds` support on `:15` completed-candle slots)
- `trader/india/market_data.py` (updated: HTTP 403/429 handling)
- `.gitignore` (updated: tracks cloud deployment templates while keeping `.env`, `cloud_data/`, `backups/`, `config.json`, `portfolio.json`, `state/` local)
- `tests/test_india_trading.py` (35 tests) and `tests/test_india_cloud.py` (10 tests): 45 automated India & cloud tests covering IST/NSE sessions, holidays, completed 1h candle grid, risk rules, Zerodha delivery/intraday charges, Telegram/Email alerts, mobile commands (`/start`, `/status`, `/portfolio`, `/signals`, `/history`, `/pause`, `/resume`), unauthorized callback rejection, YES/NO/expired/duplicate approvals, AI fallback, restart recovery, lifecycle/position notices, and live-mode rejection.
- `README.md` (updated: India NSE installation, startup, hourly scanning, approval, portfolio commands, risk rules, troubleshooting, stop instructions, and paper-only statement)
- `VALIDATION_REPORT.md` (updated: India system validation summary)

### Features implemented

- **Permanent paper-only safety**: `paper=True`, `live_enabled=False`, `allow_margin=False`, `allow_options=False`, `allow_short=False`, `manual_approval_required=True` enforced across config, risk, approval, portfolio, and `paper_engine.execute`. No Zerodha or Kite Connect API code or credentials exist.
- **Independent India NSE risk engine**: Validates IST date/time, NSE hours (`09:15-15:30 IST`), weekends/holidays, NSE cash equity watchlist (`RELIANCE`, `TCS`, `INFY`, `HDFCBANK`), stop/target geometry, INR 250 (0.5% of INR 50,000) max planned risk, cash/buffer/position caps, duplicate trade and INR 500 daily risk limits, data freshness, candle sufficiency, and min reward:risk (`1.5`).
- **Automated hourly 1-hour scanner**: Starts at `09:15 IST`, evaluates completed 1-hour NSE candles (`09:15`, `10:15`, `11:15`, `12:15`, `13:15`, `14:15` bars), repeats hourly while NSE is open, stops after `15:30 IST` or on weekends/holidays, prevents duplicate slots/signals, logs every scan, and supports crash/restart recovery.
- **Mandatory manual approval**: Displays a readable `PAPER TRADE APPROVAL TICKET`; `YES` consumes the `approval_id` once via `trader.common.paper_engine.execute` and updates the atomic locked portfolio; `NO` records rejection without modifying the portfolio.
- **Virtual INR portfolio**: Tracks INR 50,000 initial capital, cash, open positions, weighted-average entry price, realized P&L, unrealized P&L, exposure, daily risk utilization, and immutable `PAPER / SIMULATED` trade history.

### Data provider used

- Primary online adapter: `YahooIndiaProvider` (`trader/india/market_data.py`), querying Yahoo Finance v8 1-hour charts (`<SYMBOL>.NS`, verified live on `RELIANCE.NS`, `TCS.NS`, `INFY.NS`, `HDFCBANK.NS` with `exchangeName=NSI`, `currency=INR`).
- Offline adapter: `OfflineIndiaProvider` (`trader/india/market_data.py`), reading saved Yahoo v8 JSON/gzip fixtures for deterministic offline tests and replay.
- Zero price fabrication: provider errors, HTTP failures, wrong exchange/currency, and incomplete candles are filtered or flagged (`MISSING`/`STALE`) and result in `NO TRADE`.

### Remaining limitations

- Yahoo Finance v8 is an unofficial, delayed public endpoint; rate limits, temporary outages, or delayed candle publication can affect live scans.
- `NSE_HOLIDAYS` covers 2026 (confirmed) and 2027 (projected); NSE special sessions (such as Muhurat trading) or future year calendars require adding dates to `extra_holidays` in `config.json` or updating `calendar_nse.py`.
- Local paper simulation uses Zerodha NSE Delivery & Intraday statutory/brokerage charges (`cost_model.enabled: true`, `slippage_bps: 0.0`) at completed 1-hour candle close prices. Partial fills, market impact, and intrabar tick slippage are not simulated unless `slippage_bps` is explicitly configured.
- No live broker connection or intraday real-time tick stop-order execution exists (exits trigger only on completed 1-hour candle evaluations or manual `approve` / `scan`).

## Dual-Market Web Dashboard, US Equities & Render/Neon Deployment

- `trader/common/database.py`: Added `PostgresStore` (Neon-compatible SSL enforcement, cold-wake retry, `FOR UPDATE` single-use approval locking, atomic `save_portfolio(..., only_if_absent=True)`, exception credential redaction) and `SQLiteStore`, plus idempotent `migrate_local_json_to_store(...)`.
- `trader/us/paper_runner.py`: Added NYSE/NASDAQ DST/early-close calendar, 1h completed candle parser (`YahooUSProvider` with bounded exponential backoff, `OfflineUSProvider`), USD risk limits (`$53.74` virtual capital, `$0.50` max loss/trade, `$1.07` daily cap, no shorting), `scan_us_once`, and `execute_us_decision`.
- `trader/web/` (`__main__.py`, `server.py`, `service.py`, `ui.py`): Added non-blocking `ThreadingHTTPServer`, `POST /login` / `POST /logout` + Sign Out UI, `/healthz` DB startup gate, separate India (`INR`) and US (`USD`) mobile views with Today's Signals, Recent Scans, delayed/offline data-source indicators, fail-closed `TELEGRAM_WEBHOOK_SECRET` verification, `CRON_SECRET` single-pass cron ticks, and per-channel notification retry tracking (`trader/india/notifier.py`).
- `trader/render/` (`Dockerfile`, `render.yaml`, `requirements.txt`, `.env.example`, `RENDER_DEPLOY.md`): Added free-tier Render + Neon deployment manifests kept separate from OCI Always Free docs (`trader/india/OCI_DEPLOY.md`).
- `.github/workflows/ci.yml`: Added CI workflow running `compileall`, `unittest`, `pytest`, and paper-only invariant assertions across Python 3.12 and 3.13.

## Software checks (Current)

- `python3 -m compileall -q trader tests`: exit `0`.
- `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q`: **395 passed, 0 failed**.
- `PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -o cache_dir=/tmp/day_trader_pytest_cache -q`: **401 passed, 16 subtests passed, 0 failed**.
- All existing India CLI/cloud tests and US/NYSE skill tests (`trader-risk/check.py`, `trader-broker/ticket.py`, `trader/common/paper_engine.py`, `tests/test_repo.py`) remain intact and passing.
- The paper executor is local-only. It does not connect to Alpaca, Zerodha,
  Interactive Brokers, or another brokerage; the result-tracking command is
  disabled.
- US `trader-risk/check.py` and `trader-broker/ticket.py` remain validated for
  US/NYSE only; Indian NSE trading uses the dedicated independent engine in
  `trader/india/`.

## Historical fixture diagnostic

The bundled TSLA example plan (2026-10-19; opening-range breakout) was replayed
against the included 59-session, 5-minute historical fixture. This is a test
fixture diagnostic, not a live signal or recommendation.

| Measure | Result |
| --- | ---: |
| Historical sessions | 59 |
| Triggered historical trades | 33 |
| Chronological in-sample trades | 23 |
| Latest chronological holdout trades | 10 |
| All historical trades: average return | -0.062R |
| All historical trades: profit factor | 0.87 |
| Holdout: average return | -0.253R |
| Holdout: profit factor | 0.52 |
| Holdout: maximum drawdown | 3.53R |
| Holdout wins / losses | 3 / 7 |
| Monte Carlo average R (reported separately) | +0.034R |

The historical sample and Monte Carlo replay do not agree. The latest
chronological holdout is negative before transaction costs. This fixture does
**not** support a claim of a profitable or consistent strategy. The report
keeps Monte Carlo statistics separate from historical trade outcomes.

Transaction costs were not supplied for this fixture, so net expectancy is
not calculated. To model costs for your own data, rerun the audit with your
estimated round-trip cost basis points and/or per-share fees. Estimated costs
are only as accurate as those assumptions.

## Operating limits

- Keep `paper: true` and `live_enabled: false`.
- A local simulation record is not an exchange order, verified fill, or
  broker paper-trading execution.
- Manual fill prices and quantities are user-entered assumptions.
- Slippage, spread, market impact, queue position, partial fills, fees,
  halts, and broker rejections are not simulated by the broker module.
- No historical or software test can guarantee future results.

## Release packaging

The distributable archive omits private runtime `config.json`,
`portfolio.json`, state/news logs, credentials, environment files, caches,
backups, and generated ledgers. Copy the example templates only when setting
up a fresh local installation; do not overwrite an existing private config
or portfolio with an example file.
