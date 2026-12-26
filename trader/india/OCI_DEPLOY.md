# OCI Always Free Cloud Deployment Guide (India NSE Paper Trading)

This guide deploys `python3 -m trader.india --cloud` on an **Oracle Cloud Infrastructure (OCI) Always Free** VM using Docker and a persistent host volume. It uses **outbound HTTPS and SMTP only** (zero inbound application ports required) and keeps live trading permanently disabled.

## 1. OCI Always Free Eligibility & Billing Guardrails

To remain at **$0.00/month** on OCI Always Free:
- Use **only** shapes marked `Always Free-eligible`:
  - `VM.Standard.E2.1.Micro` (1 OCPU, 1 GB RAM, x86_64), **or**
  - `VM.Standard.A1.Flex` (Ampere ARM64, e.g., 1 OCPU, 1-2 GB RAM, within the 3,000 OCPU-hour / 18,000 GB-hour monthly Always Free quota).
- Keep total Boot Volume + Block Storage <= 200 GB (default 47 GB Ubuntu boot volume is Always Free-eligible).
- **Do not** upgrade to a paid-only shape, add a paid Load Balancer, or attach a reserved paid public IP beyond Always Free limits.
- Set an OCI **Budget Alert** at `$1.00/month` before provisioning so you are notified immediately if anything non-free is ever selected.

## 2. Create the VM & Install Docker (External Step - Gate C/E)

1. Sign in to the OCI Console in your Home Region: **India South (Hyderabad) (`ap-hyderabad-1`)**.
2. Keep your account on **Free Tier / Always Free** (never upgrade to Pay As You Go).
3. Create a Compute Instance (Always Free eligible only, subject to regional capacity):
   - Image: **Ubuntu 24.04 Minimal** (or 22.04 LTS)
   - Shape: `VM.Standard.A1.Flex` (Ampere ARM64, 1 OCPU, 1-2 GB RAM, within the 3,000 OCPU-hour / 18,000 GB-hour monthly Always Free quota) **or** `VM.Standard.E2.1.Micro` (x86_64, 1 OCPU, 1 GB RAM)
   - VCN / Security List & UFW Firewall: Allow **only** inbound SSH (TCP port 22) **from your MacBook's public IP (`/32`) only**. Block all other inbound ports. Outbound HTTPS (443) and SMTP (587/465) only.
4. Generate an SSH key pair locally on MacBook (`ssh-keygen -t ed25519 -f ~/.ssh/oci_india_paper`), attach the `.pub` file in OCI Console, SSH into the VM (`ssh ubuntu@<VM_PUBLIC_IP>`), and install Docker + UFW:
   ```bash
   sudo apt-get update
   sudo apt-get install -y docker.io docker-compose-v2 git ufw
   sudo ufw default deny incoming
   sudo ufw default allow outgoing
   sudo ufw allow from <YOUR_MAC_IP> to any port 22 proto tcp
   sudo ufw --force enable
   sudo usermod -aG docker $USER
   newgrp docker
   ```

## 3. Prepare Credentials (Telegram, Email, Optional AI)

1. **Telegram Bot:**
   - Message `@BotFather` on Telegram -> `/newbot` -> copy the bot token (`TELEGRAM_BOT_TOKEN`).
   - Message `@userinfobot` (or check `getUpdates`) -> copy your numeric `Id` for both `TELEGRAM_CHAT_ID` and `TELEGRAM_USER_ID`.
   - Open your new bot chat and tap **Start** (Telegram bots cannot message you until you initiate `/start`).
2. **Email (Gmail App Password SMTP):**
   - Enable 2-Step Verification on Google Account -> create a 16-character **App Password** for Mail (`SMTP_PASS`).
3. **Optional Gemini AI Advisory (disabled unless key is set):**
   - Create a Gemini API key in Google AI Studio (`GEMINI_API_KEY`) if you want plain-English + headline caution notes on qualifying signals.

## 4. Deploy the Paper-Trading Container

```bash
git clone https://github.com/sumitsahtechie-source/day-trader-skill.git
cd day-trader-skill

mkdir -p trader/india/cloud_data/state
chmod 700 trader/india/cloud_data
```

Copy your existing validated config & portfolio (or start from the templates if fresh; **never overwrite an existing `portfolio.json`**):

```bash
cp trader/india/config.example.json trader/india/cloud_data/config.json
cp trader/india/portfolio.example.json trader/india/cloud_data/portfolio.json
```

If migrating from your Mac, securely transfer your existing `config.json`, `portfolio.json`, `watchlist.json`, `simulated_orders.json` (if present), and persistent state JSONs into `trader/india/cloud_data/` on the VM instead of overwriting them. **Exclude ephemeral runtime locks/PIDs (`scanner.pid`, `scanner.status.json`, `scanner.stop`, `*.lock`)** so the container never mistakes a Mac PID for a live container process:

```bash
rsync -avz --exclude 'scanner.pid' --exclude 'scanner.status.json' --exclude 'scanner.stop' --exclude '*.lock' \
  trader/india/config.json trader/india/portfolio.json trader/india/watchlist.json trader/india/state \
  ubuntu@<VM_PUBLIC_IP>:~/day-trader-skill/trader/india/cloud_data/
# And if present:
# scp trader/india/simulated_orders.json ubuntu@<VM_PUBLIC_IP>:~/day-trader-skill/trader/india/cloud_data/
# Ensure container user `trader` (UID 1000, matching default Ubuntu UID 1000) owns cloud_data:
# sudo chown -R 1000:1000 ~/day-trader-skill/trader/india/cloud_data
```

Mobile Telegram commands supported once running (strictly authenticated to `TELEGRAM_CHAT_ID` + `TELEGRAM_USER_ID`):
- `/start`: welcome & command list
- `/status`: IST clock, NSE session state, running/paused state, last scan, next scan IST
- `/portfolio`: virtual INR capital, cash, open positions, SL/target, unrealized & net realized P&L
- `/signals`: today's 1h signals & active pending approval tickets
- `/history`: recent `PAPER / SIMULATED` trades
- `/pause` & `/resume`: persistently pause/resume scheduled hourly scans while keeping mobile controls active
- `/approve <ID>`, `/reject <ID>`, and `APPROVE YES` / `REJECT NO` inline buttons

Create your private `.env` file (never commit to Git):

```bash
cp trader/india/.env.example trader/india/.env
chmod 600 trader/india/.env
nano trader/india/.env
```

Start the cloud scanner:

```bash
docker compose -f trader/india/docker-compose.yml up -d --build
```

## 5. Operations: Start, Stop, Inspect, Backup, Rollback

- **View live logs:**
  ```bash
  docker compose -f trader/india/docker-compose.yml logs -f --tail=100
  ```
- **Check container health & scanner status:**
  ```bash
  docker ps
  docker exec india-nse-paper-trader python3 -m trader.india status
  docker exec india-nse-paper-trader python3 -m trader.india portfolio
  docker exec india-nse-paper-trader python3 -m trader.india history
  ```
- **Stop scanner cleanly:**
  ```bash
  docker exec india-nse-paper-trader python3 -m trader.india stop
  docker compose -f trader/india/docker-compose.yml down
  ```
- **Backup persistent trading data (`cloud_data`):**
  ```bash
  tar -czf ~/india_paper_backup_$(date +%Y%m%d_%H%M%S).tar.gz -C trader/india cloud_data
  ```
- **Restore from backup (container stopped):**
  ```bash
  docker compose -f trader/india/docker-compose.yml down
  tar -xzf ~/india_paper_backup_YYYYMMDD_HHMMSS.tar.gz -C trader/india
  docker compose -f trader/india/docker-compose.yml up -d
  ```
- **Rollback code version:**
  ```bash
  docker compose -f trader/india/docker-compose.yml down
  git checkout <previous-commit-or-tag>
  docker compose -f trader/india/docker-compose.yml up -d --build
  ```
