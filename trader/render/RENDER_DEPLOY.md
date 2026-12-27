# Render Free + Neon Dual-Market Paper Deployment Guide

This setup runs the unified India NSE (`INR`) + US Equities (`USD`) paper-trading dashboard, API, and Telegram webhook on **Render Free** backed by **Neon Free PostgreSQL** (`$0.00/month`, `paper=True`, `live_enabled=False`).

## Important Render Free Constraints
- **Persistent storage:** Render Free has zero Persistent Disks; set `DATABASE_URL` to a Neon Free PostgreSQL database so portfolios, orders, approvals, and scan slots never reset on spin-down.
- **Email transport:** Render Free blocks outbound SMTP ports `25`, `465`, and `587`. Configure `RESEND_API_KEY` or `BREVO_API_KEY` (Port 443 HTTPS) rather than SMTP.
- **15-minute idle spin-down:** Inbound browser hits, Telegram webhooks (`/telegram/webhook`), and optional external cron hits (`POST /api/cron/scan` with `CRON_SECRET`) wake the service cleanly from sleep.

## Persistent Worker & Storage Comparison (Honest Free vs Paid)
| Option | Hourly Automation & Sleep | Persistent Storage | Cost | Key Tradeoff |
|---|---|---|---|---|
| **Render Free Web + Neon Free + External Cron** | Sleeps after 15m idle; external cron wakes `/api/cron/scan` | Neon Free PostgreSQL (`sslmode=require`) | **$0/mo** | Depends on external scheduler & cold-start wake delay |
| **OCI Always Free VM + Docker Compose** (`trader/india/OCI_DEPLOY.md`) | Always-on worker container (no sleep) | Persistent Docker volume / Neon DB | **$0/mo** | Subject to Oracle Always Free ARM capacity & region limits |
| **Render Background Worker + Persistent Disk** | Always-on worker loop (no sleep) | Render Managed Disk / Postgres | **Paid ($7+/mo)** | Requires billing upgrade; unnecessary for dev/paper evaluation |

## Local Run (Web Dashboard + SQLite)
```bash
# Optional: create local SQLite copy migrated non-destructively from existing JSONs
ALLOW_INSECURE_LOCAL=true python3 -m trader.web --sqlite /tmp/dual_market_local.db --migrate-local --port 8000
# Open http://127.0.0.1:8000 (or set DASHBOARD_PASSWORD=... without ALLOW_INSECURE_LOCAL)
```

## Render Blueprint Details
- **Dockerfile:** `trader/render/Dockerfile` (Docker context `.`)
- **Health check:** `GET /healthz`
- **Start command:** `python3 -m trader.web --host 0.0.0.0 --port ${PORT:-8000}`

## Neon PostgreSQL Backup & Recovery
- **Automated Point-in-Time / Snapshot Backups:** Neon Free retains branch history automatically (configure snapshots/restore from the Neon Console without upgrading billing).
- **Logical Export (`pg_dump`):**
  ```bash
  pg_dump "$DATABASE_URL" --format=custom --file="neon_paper_backup_$(date +%Y%m%d_%H%M%S).dump"
  ```
- **Restore (`pg_restore` into clean Neon DB):**
  ```bash
  pg_restore --no-owner --clean --if-exists --dbname="$DATABASE_URL" neon_paper_backup_YYYYMMDD_HHMMSS.dump
  ```
- **Initial Idempotent Migration (Local JSON -> Neon Postgres, preserves local files):**
  ```bash
  python3 -c "from trader.common.database import build_store_from_env, migrate_local_json_to_store; print(migrate_local_json_to_store(build_store_from_env(), india_base_dir='trader/india', us_base_dir='trader/us', root_trader_dir='trader'))"
  ```
