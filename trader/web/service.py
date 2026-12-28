"""Unified dual-market coordinator (India NSE INR + US Equities USD, paper-only).

Safely coordinates:
- Independent India NSE & US engines, calendars, risk caps, and currencies.
- Transactional DualMarketStore (Neon Postgres / SQLite) OR local JSON files.
- Single-pass non-blocking scans (Manual Scan & external Cron ticks).
- Mandatory manual YES/NO approval & authenticated Telegram webhook commands.
"""

import copy
import datetime
import hmac
import json
import os
import tempfile
import threading
from pathlib import Path

from trader.india.approval import ApprovalError, execute_decision
from trader.india.calendar_nse import (
    NSE_CLOSE,
    current_due_scan_slot,
    ensure_utc,
    is_market_open,
    is_trading_day,
    ist_date_str,
    ist_iso,
    next_scan_time_ist,
    to_ist,
    utc_now,
)
from trader.india.config import DEFAULT_CONFIG as INDIA_DEFAULT_CONFIG, IndiaPaths, assert_paper_only, load_config
from trader.india.market_data import YahooIndiaProvider
from trader.india.notifier import (
    broadcast_notice,
    dispatch_lifecycle_notice,
    dispatch_ticket_notifications,
    json_notice_callbacks,
    notify_decision_confirmation,
    send_telegram_message,
    telegram_settings,
)
from trader.india.telegram_bot import _clear_buttons, _tg_post
from trader.india.portfolio import atomic_write_json, default_portfolio, load_portfolio, portfolio_summary, read_json_safe, with_file_lock
from trader.india.scanner import scan_once as india_scan_once
from trader.us.paper_runner import (
    DEFAULT_US_CONFIG,
    USApprovalError,
    USPaths,
    YahooUSProvider,
    assert_us_paper_only,
    current_due_us_scan_slot,
    et_date_str,
    et_iso,
    execute_us_decision,
    is_us_market_open,
    is_us_trading_day,
    load_us_config,
    load_us_portfolio,
    scan_us_once,
    to_eastern,
    us_close_time_for_date,
    us_portfolio_summary,
)


class DualMarketService(object):
    """Thread-safe service coordinating India NSE and US paper trading without blocking HTTP."""

    def __init__(
        self,
        *,
        store=None,
        india_paths=None,
        us_paths=None,
        india_cfg=None,
        us_cfg=None,
        india_provider=None,
        us_provider=None,
        ai_urlopen_fn=None,
        notify_urlopen_fn=None,
        smtp_cls=None
    ):
        self._lock = threading.RLock()
        self.store = store
        self.india_paths = india_paths or IndiaPaths()
        self.us_paths = us_paths or USPaths()
        self.india_cfg = (
            copy.deepcopy(india_cfg)
            if india_cfg is not None
            else (load_config(self.india_paths.config_path) if self.india_paths.config_path.exists() else copy.deepcopy(INDIA_DEFAULT_CONFIG))
        )
        assert_paper_only(self.india_cfg)
        self.us_cfg = (
            copy.deepcopy(us_cfg)
            if us_cfg is not None
            else load_us_config(self.us_paths.config_path if self.us_paths.config_path.exists() else None)
        )
        assert_us_paper_only(self.us_cfg)
        self.india_provider = india_provider or YahooIndiaProvider()
        self.us_provider = us_provider or YahooUSProvider()
        self.ai_urlopen_fn = ai_urlopen_fn
        self.notify_urlopen_fn = notify_urlopen_fn
        self.smtp_cls = smtp_cls

        if self.store is not None:
            self.store.ensure_schema()
            self._ensure_store_defaults()

    def _ensure_store_defaults(self):
        if self.store.load_portfolio("india") is None:
            self.store.save_portfolio("india", default_portfolio(self.india_cfg["virtual_capital"]), only_if_absent=True)
        if self.store.load_portfolio("us") is None:
            from trader.us.paper_runner import default_us_portfolio
            self.store.save_portfolio("us", default_us_portfolio(self.us_cfg["virtual_capital"]), only_if_absent=True)

    def _get_paused(self, market):
        key = "%s:pause_state" % market
        if self.store is not None:
            st = self.store.get_runtime_state(key, default={"paused": False}) or {"paused": False}
            return bool(st.get("paused", False))
        if market == "india":
            st = read_json_safe(self.india_paths.telegram_state_path, default={"paused": False}) or {}
            return bool(st.get("paused", False))
        st = read_json_safe(self.us_paths.state_dir / "pause.json", default={"paused": False}) or {}
        return bool(st.get("paused", False))

    def set_paused(self, market, paused, *, now_utc=None):
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        with self._lock:
            targets = ["india", "us"] if market == "all" else [market]
            for m in targets:
                doc = {"paused": bool(paused), "updated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
                if self.store is not None:
                    self.store.set_runtime_state("%s:pause_state" % m, doc)
                elif m == "india":
                    cur = read_json_safe(self.india_paths.telegram_state_path, default={}) or {}
                    cur["paused"] = bool(paused)
                    cur["paused_at_ist"] = ist_iso(now) if paused else None
                    self.india_paths.ensure_state_dir()
                    atomic_write_json(self.india_paths.telegram_state_path, cur)
                else:
                    self.us_paths.ensure_state_dir()
                    atomic_write_json(self.us_paths.state_dir / "pause.json", doc)
            return {"ok": True, "market": market, "paused": bool(paused)}

    def _load_india_state(self):
        if self.store is not None:
            pf = self.store.load_portfolio("india") or default_portfolio(self.india_cfg["virtual_capital"])
            scans = self.store.load_scans("india")
            signals = self.store.load_signals("india")
            tickets = self.store.load_tickets("india")
            decisions = self.store.load_decisions("india")
            prices = self.store.get_runtime_state("india:latest_prices", default={}) or {}
            orders = self.store.load_orders("india")
        else:
            pf = load_portfolio(self.india_paths.portfolio_path, initial_capital=self.india_cfg["virtual_capital"]) if self.india_paths.portfolio_path.exists() else default_portfolio(self.india_cfg["virtual_capital"])
            sc_doc = read_json_safe(self.india_paths.scans_path, default={"scans": [], "latest_prices": {}}) or {}
            sg_doc = read_json_safe(self.india_paths.signals_path, default={"signals": [], "tickets": []}) or {}
            dc_doc = read_json_safe(self.india_paths.decisions_path, default={"decisions": []}) or {}
            ord_doc = read_json_safe(self.india_paths.ledger_path, default={"orders": []}) or {}
            scans = sc_doc.get("scans", [])
            prices = sc_doc.get("latest_prices", {})
            signals = sg_doc.get("signals", [])
            tickets = sg_doc.get("tickets", [])
            decisions = dc_doc.get("decisions", [])
            orders = ord_doc.get("orders", [])
        return {
            "portfolio": pf,
            "scans": scans,
            "latest_prices": prices,
            "signals": signals,
            "tickets": tickets,
            "decisions": decisions,
            "orders": orders,
        }

    def _load_us_state(self):
        if self.store is not None:
            pf = load_us_portfolio(self.us_paths.portfolio_path, initial_capital=self.us_cfg["virtual_capital"], store=self.store)
            scans = self.store.load_scans("us")
            signals = self.store.load_signals("us")
            tickets = self.store.load_tickets("us")
            decisions = self.store.load_decisions("us")
            prices = self.store.get_runtime_state("us:latest_prices", default={}) or {}
            orders = self.store.load_orders("us")
        else:
            pf = load_us_portfolio(self.us_paths.portfolio_path, initial_capital=self.us_cfg["virtual_capital"])
            sc_doc = read_json_safe(self.us_paths.scans_path, default={"scans": [], "latest_prices": {}}) or {}
            sg_doc = read_json_safe(self.us_paths.signals_path, default={"signals": [], "tickets": []}) or {}
            dc_doc = read_json_safe(self.us_paths.decisions_path, default={"decisions": []}) or {}
            ord_doc = read_json_safe(self.us_paths.ledger_path, default={"orders": []}) or {}
            scans = sc_doc.get("scans", [])
            prices = sc_doc.get("latest_prices", {})
            signals = sg_doc.get("signals", [])
            tickets = sg_doc.get("tickets", [])
            decisions = dc_doc.get("decisions", [])
            orders = ord_doc.get("orders", [])
        return {
            "portfolio": pf,
            "scans": scans,
            "latest_prices": prices,
            "signals": signals,
            "tickets": tickets,
            "decisions": decisions,
            "orders": orders,
        }

    def dashboard_snapshot(self, *, now_utc=None):
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        with self._lock:
            assert_paper_only(self.india_cfg)
            assert_us_paper_only(self.us_cfg)

            ind = self._load_india_state()
            today_ist = ist_date_str(now)
            ind_open, ind_why = is_market_open(now, extra_holidays=self.india_cfg.get("extra_holidays"))
            ind_sum = portfolio_summary(
                ind["portfolio"],
                latest_prices=ind["latest_prices"],
                today_ist=today_ist,
                max_daily_risk_inr=float(self.india_cfg.get("max_daily_risk_inr", 500.0)),
            )
            ind_pending = [t for t in ind["tickets"] if t.get("status") == "PENDING_APPROVAL"]
            ind_sigs_today = [s for s in ind["signals"] if s.get("date_ist") == today_ist][-12:]

            us = self._load_us_state()
            today_et = et_date_str(now)
            us_open, us_why = is_us_market_open(now, extra_holidays=self.us_cfg.get("extra_holidays"))
            us_sum = us_portfolio_summary(
                us["portfolio"],
                latest_prices=us["latest_prices"],
                today_et=today_et,
                max_daily_loss_usd=float(self.us_cfg.get("max_daily_loss_usd", 1.07)),
            )
            us_pending = [t for t in us["tickets"] if t.get("status") == "PENDING_APPROVAL"]
            us_sigs_today = [s for s in us["signals"] if s.get("date_et") == today_et][-12:]

            def _data_status(scans_list, provider_obj, ts_key):
                prov_name = getattr(provider_obj, "name", "unknown")
                if not scans_list:
                    is_delayed = "yahoo" in str(prov_name).lower()
                    return {
                        "provider": prov_name,
                        "status": "NO_SCAN_YET",
                        "delayed": is_delayed,
                        "feed_note": (
                            "Delayed / Unofficial Yahoo Finance 1h bars (completed candles only)"
                            if is_delayed
                            else "Deterministic offline fixture provider"
                        ),
                        "last_scan_at": None,
                        "error_count": 0,
                    }
                last = scans_list[-1]
                active_prov = last.get("provider") or prov_name
                is_delayed = "yahoo" in str(active_prov).lower()
                return {
                    "provider": active_prov,
                    "status": last.get("status") or "OK",
                    "delayed": is_delayed,
                    "feed_note": (
                        "Delayed / Unofficial Yahoo Finance 1h bars (completed candles only)"
                        if is_delayed
                        else "Deterministic offline fixture data"
                    ),
                    "last_scan_at": last.get(ts_key),
                    "error_count": len(last.get("errors") or []),
                }

            return {
                "paper": True,
                "live_enabled": False,
                "manual_approval_required": True,
                "storage_backend": self.store.backend_name if self.store is not None else "local_json",
                "generated_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "india": {
                    "market": "india",
                    "currency": "INR",
                    "clock_ist": ist_iso(now),
                    "market_open": ind_open,
                    "market_status": ind_why,
                    "paused": self._get_paused("india"),
                    "data_status": _data_status(ind["scans"], self.india_provider, "timestamp_ist"),
                    "summary": ind_sum,
                    "pending_tickets": ind_pending,
                    "recent_signals": ind_sigs_today,
                    "recent_scans": ind["scans"][-6:],
                    "trade_history": ind["portfolio"].get("trade_history", [])[-15:],
                },
                "us": {
                    "market": "us",
                    "currency": "USD",
                    "clock_et": et_iso(now),
                    "market_open": us_open,
                    "market_status": us_why,
                    "paused": self._get_paused("us"),
                    "data_status": _data_status(us["scans"], self.us_provider, "timestamp_et"),
                    "summary": us_sum,
                    "pending_tickets": us_pending,
                    "recent_signals": us_sigs_today,
                    "recent_scans": us["scans"][-6:],
                    "trade_history": us["portfolio"].get("trade_history", [])[-15:],
                },
            }

    def _run_india_isolated_scan(self, *, slot_label=None, manual=False, allow_closed=False, notify=True, now_utc=None):
        """Execute India scan using DB state hydrated into isolated temp dir, then commit atomically."""
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        if slot_label and not manual and self.store.has_scan_slot("india", slot_label):
            return {"status": "DUPLICATE_SLOT_SKIPPED", "market": "india", "slot_ist": slot_label, "tickets_created": []}

        st = self._load_india_state()
        with tempfile.TemporaryDirectory() as tmp:
            p = IndiaPaths(Path(tmp) / "india_rt")
            p.ensure_state_dir()
            atomic_write_json(p.config_path, self.india_cfg)
            atomic_write_json(p.portfolio_path, st["portfolio"])
            atomic_write_json(p.decisions_path, {"decisions": st["decisions"]})
            atomic_write_json(p.ledger_path, {"orders": st["orders"]})
            emitted = []
            for s in st["signals"]:
                if s.get("action") in ("BUY", "SELL"):
                    emitted.append("%s|%s|%s" % (s.get("symbol", ""), s.get("action", ""), s.get("candle_timestamp", "")))
            atomic_write_json(p.signals_path, {"signals": st["signals"], "tickets": st["tickets"], "emitted_keys": emitted})
            atomic_write_json(p.scans_path, {"scans": st["scans"], "processed_slots": [], "latest_prices": st["latest_prices"]})

            rec = india_scan_once(
                p,
                self.india_provider,
                cfg=self.india_cfg,
                now_utc=now,
                slot_label=slot_label,
                manual=manual,
                allow_closed=allow_closed,
                notify=False,
                ai_urlopen_fn=self.ai_urlopen_fn,
            )
            after_sig = read_json_safe(p.signals_path, default={"tickets": []}) or {"tickets": []}
            new_ids = set(rec.get("tickets_created") or [])
            new_tickets = [t for t in after_sig.get("tickets", []) if t.get("approval_id") in new_ids]
            self.store.save_scan_bundle("india", rec, rec.get("signals") or [], new_tickets, slot_key=slot_label)
            after_scans = read_json_safe(p.scans_path, default={"latest_prices": {}}) or {"latest_prices": {}}
            if after_scans.get("latest_prices"):
                self.store.set_runtime_state("india:latest_prices", after_scans["latest_prices"])

            if notify and new_tickets:
                for t in new_tickets:
                    res = dispatch_ticket_notifications(
                        t, p, self.india_cfg,
                        urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls,
                    )
                    if res.get("telegram") == "sent":
                        self.store.mark_ticket_notified(t["approval_id"], channel="telegram")
                    if res.get("email") == "sent":
                        self.store.mark_ticket_notified(t["approval_id"], channel="email")
            if notify and rec.get("status") == "PROVIDER_OUTAGE":
                today_ist = ist_date_str(now)
                o_key = "%s|%s" % (today_ist, slot_label or rec.get("scan_id"))
                err_lines = "\n".join("- %s: %s" % (e.get("symbol"), e.get("error")) for e in (rec.get("errors") or []))
                self._dispatch_lifecycle_notice(
                    "india", "outage_alerts", o_key,
                    "[INDIA OUTAGE] NSE Market Data Provider Unavailable (%s)" % today_ist,
                    "Scan %s failed for all NSE symbols.\n%s" % (rec.get("scan_id"), err_lines),
                    self.india_cfg,
                )
            return rec

    def _notice_callbacks(self, market, field):
        """Return persistent per-channel read/mark callbacks for store or local JSON."""
        if self.store is not None:
            state_key = "%s:notice_%s" % (market, field)
            return (
                lambda nkey: self.store.get_notice_channels(state_key, nkey),
                lambda nkey, ch: self.store.mark_notice_channel(state_key, nkey, ch),
            )
        base_state = self.india_paths.state_dir if market == "india" else self.us_paths.state_dir
        base_state.mkdir(parents=True, exist_ok=True)
        nf = base_state / "notices.json"
        return json_notice_callbacks(nf, field, with_file_lock, read_json_safe, atomic_write_json)

    def _dispatch_lifecycle_notice(
        self,
        market,
        field,
        key,
        subject,
        body,
        cfg,
        *,
        send_telegram=True,
        send_email=True
    ):
        """Deliver a lifecycle notice with per-channel confirmation tracking and retry safety."""
        with self._lock:
            read_fn, mark_fn = self._notice_callbacks(market, field)
            return dispatch_lifecycle_notice(
                key, subject, body, cfg,
                read_channels_fn=read_fn,
                mark_channel_fn=mark_fn,
                send_telegram=send_telegram,
                send_email=send_email,
                urlopen_fn=self.notify_urlopen_fn,
                smtp_cls=self.smtp_cls,
            )

    def recover_stale_tickets(self, *, now_utc=None):
        """Expire stale undecided pending tickets on startup/recovery across India & US."""
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        expired = []
        with self._lock:
            for market in ("india", "us"):
                cfg = self.us_cfg if market == "us" else self.india_cfg
                max_age = float(cfg.get("max_candle_age_minutes", 90))
                if self.store is not None:
                    tickets = self.store.load_tickets(market, status="PENDING_APPROVAL")
                    for t in tickets:
                        cts = t.get("candle_timestamp")
                        if not cts:
                            continue
                        try:
                            c_utc = ensure_utc(datetime.datetime.fromisoformat(str(cts).replace("Z", "+00:00")))
                            age_min = (now - c_utc).total_seconds() / 60.0
                        except ValueError:
                            continue
                        if age_min > max_age:
                            reason = "Recovered expired ticket (candle %.1f min old > %.1f min)" % (age_min, max_age)
                            if self.store.expire_ticket(t["approval_id"], reason, decided_at_ist=ist_iso(now)):
                                expired.append(t["approval_id"])
                else:
                    sig_path = self.us_paths.signals_path if market == "us" else self.india_paths.signals_path
                    if sig_path.exists():
                        s_doc = read_json_safe(sig_path, default={"signals": [], "tickets": [], "emitted_keys": []}) or {}
                        changed = False
                        for t in s_doc.get("tickets", []):
                            if t.get("status") != "PENDING_APPROVAL" or not t.get("candle_timestamp"):
                                continue
                            try:
                                c_utc = ensure_utc(datetime.datetime.fromisoformat(str(t["candle_timestamp"]).replace("Z", "+00:00")))
                                age_min = (now - c_utc).total_seconds() / 60.0
                            except ValueError:
                                continue
                            if age_min > max_age:
                                t["status"] = "EXPIRED"
                                t["decision_note"] = "Recovered expired ticket (candle %.1f min old > %.1f min)" % (age_min, max_age)
                                expired.append(t["approval_id"])
                                changed = True
                        if changed:
                            atomic_write_json(sig_path, s_doc)
        return expired

    def send_startup_notice(self, *, now_utc=None):
        """Send once-per-UTC-day startup notification with per-channel confirmation."""
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        today_utc = now.date().isoformat()
        snap = self.dashboard_snapshot(now_utc=now)
        ind_s, us_s = snap["india"]["summary"], snap["us"]["summary"]
        body = "\n".join([
            "Dual-Market Paper Trader started cleanly (storage=%s)" % snap["storage_backend"],
            "India NSE: Cash INR %.2f | NetPnL INR %+.2f | Open=%d" % (ind_s["cash"], ind_s["net_realized_pnl"], ind_s["open_positions_count"]),
            "US Equity: Cash USD %.2f | Realized USD %+.2f | Open=%d" % (us_s["cash"], us_s["realized_pnl"], us_s["open_positions_count"]),
            "Mode: PAPER / SIMULATED ONLY (Live trading permanently disabled)",
        ])
        return self._dispatch_lifecycle_notice(
            "dual", "startup_dates", today_utc,
            "[STARTUP] Dual-Market Paper Trader Active (%s)" % today_utc,
            body, self.india_cfg,
        )

    def manual_scan(self, market, *, allow_closed=True, notify=True, now_utc=None):
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        with self._lock:
            if market == "india":
                assert_paper_only(self.india_cfg)
                if self.store is not None:
                    return self._run_india_isolated_scan(manual=True, allow_closed=allow_closed, notify=notify, now_utc=now)
                return india_scan_once(
                    self.india_paths, self.india_provider, cfg=self.india_cfg,
                    now_utc=now, manual=True, allow_closed=allow_closed, notify=notify,
                    ai_urlopen_fn=self.ai_urlopen_fn, notify_urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls,
                )
            if market == "us":
                assert_us_paper_only(self.us_cfg)
                return scan_us_once(
                    self.us_paths, self.us_provider, cfg=self.us_cfg,
                    now_utc=now, manual=True, allow_closed=allow_closed, notify=notify,
                    store=self.store, notify_urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls,
                )
            raise ValueError("Unsupported market: %r" % market)

    def cron_tick(self, *, now_utc=None, notify=True):
        """Evaluate current due completed-hour slots for India NSE and/or US if open & unpaused."""
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        with self._lock:
            out = {"india": {"status": "IDLE"}, "us": {"status": "IDLE"}}

            if not self._get_paused("india"):
                ind_open, why = is_market_open(now, extra_holidays=self.india_cfg.get("extra_holidays"))
                if ind_open:
                    grace = float(self.india_cfg.get("scan_grace_seconds", 20))
                    due = current_due_scan_slot(now, extra_holidays=self.india_cfg.get("extra_holidays"), grace_seconds=grace)
                    if due is not None:
                        slot_lbl = due.strftime("%Y-%m-%d %H:%M")
                        if self.store is not None:
                            out["india"] = self._run_india_isolated_scan(slot_label=slot_lbl, manual=False, notify=notify, now_utc=now)
                        else:
                            out["india"] = india_scan_once(
                                self.india_paths, self.india_provider, cfg=self.india_cfg,
                                now_utc=now, slot_label=slot_lbl, manual=False, notify=notify,
                                ai_urlopen_fn=self.ai_urlopen_fn, notify_urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls,
                            )
                else:
                    ist_dt = to_ist(now)
                    today_ist = ist_dt.date().isoformat()
                    t_ok, _ = is_trading_day(ist_dt.date(), extra_holidays=self.india_cfg.get("extra_holidays"))
                    if notify and t_ok and ist_dt.time() >= NSE_CLOSE:
                        ind_sum = self.dashboard_snapshot(now_utc=now)["india"]["summary"]
                        body = "\n".join([
                            "India NSE Closed (%s)" % today_ist,
                            "Cash: INR %.2f | Exposure: INR %.2f | Equity: INR %.2f" % (ind_sum["cash"], ind_sum["current_exposure"], ind_sum["total_equity"]),
                            "Net Realized PnL: INR %+.2f | Charges: INR %.2f | Open Positions: %d" % (ind_sum["net_realized_pnl"], ind_sum["total_charges_inr"], ind_sum["open_positions_count"]),
                            "Mode: PAPER / SIMULATED ONLY",
                        ])
                        self._dispatch_lifecycle_notice(
                            "india", "eod_summary_dates", today_ist,
                            "[EOD SUMMARY] NSE Paper Trading Closed (%s)" % today_ist,
                            body, self.india_cfg,
                        )
                    out["india"] = {"status": "MARKET_CLOSED", "reason": why}
            else:
                out["india"] = {"status": "PAUSED"}

            if not self._get_paused("us"):
                us_open, why_us = is_us_market_open(now, extra_holidays=self.us_cfg.get("extra_holidays"))
                if us_open:
                    grace_us = float(self.us_cfg.get("scan_grace_seconds", 20))
                    due_us = current_due_us_scan_slot(now, extra_holidays=self.us_cfg.get("extra_holidays"), grace_seconds=grace_us)
                    if due_us is not None:
                        slot_us = due_us.strftime("%Y-%m-%d %H:%M")
                        out["us"] = scan_us_once(
                            self.us_paths, self.us_provider, cfg=self.us_cfg,
                            now_utc=now, slot_label=slot_us, manual=False, notify=notify,
                            store=self.store, notify_urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls,
                        )
                else:
                    et_dt = to_eastern(now)
                    today_et = et_dt.date().isoformat()
                    us_t_ok, _ = is_us_trading_day(et_dt.date(), extra_holidays=self.us_cfg.get("extra_holidays"))
                    if notify and us_t_ok and et_dt.time() >= us_close_time_for_date(et_dt.date()):
                        us_sum = self.dashboard_snapshot(now_utc=now)["us"]["summary"]
                        body = "\n".join([
                            "US Equities Closed (%s)" % today_et,
                            "Cash: USD %.2f | Exposure: USD %.2f | Equity: USD %.2f" % (us_sum["cash"], us_sum["current_exposure"], us_sum["total_equity"]),
                            "Realized PnL: USD %+.2f | Unrealized: USD %+.2f | Open Positions: %d" % (us_sum["realized_pnl"], us_sum["unrealized_pnl"], us_sum["open_positions_count"]),
                            "Mode: PAPER / SIMULATED ONLY",
                        ])
                        self._dispatch_lifecycle_notice(
                            "us", "eod_summary_dates", today_et,
                            "[US EOD SUMMARY] US Paper Trading Closed (%s)" % today_et,
                            body, self.us_cfg,
                        )
                    out["us"] = {"status": "MARKET_CLOSED", "reason": why_us}
            else:
                out["us"] = {"status": "PAUSED"}

            return out

    def _find_ticket(self, approval_id):
        if self.store is not None:
            return self.store.get_ticket(approval_id)
        for market, path in (("india", self.india_paths.signals_path), ("us", self.us_paths.signals_path)):
            doc = read_json_safe(path, default={"tickets": []}) or {"tickets": []}
            for t in doc.get("tickets", []):
                if t.get("approval_id") == approval_id:
                    t_copy = copy.deepcopy(t)
                    t_copy.setdefault("_market", market)
                    return t_copy
        return None

    def decide_ticket(self, approval_id, decision, *, source="Web dashboard", now_utc=None):
        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        dec_norm = str(decision).strip().upper()
        if dec_norm not in ("YES", "NO"):
            return {"status": "INVALID_DECISION", "error": "Decision must be YES or NO"}

        with self._lock:
            ticket = self._find_ticket(approval_id)
            if ticket is None:
                return {"status": "NOT_FOUND", "approval_id": approval_id, "error": "Ticket not found"}
            if ticket.get("status") != "PENDING_APPROVAL":
                return {"status": "ALREADY_DECIDED", "approval_id": approval_id, "error": "Already %s" % ticket.get("status")}

            market = ticket.get("_market") or ("us" if str(approval_id).startswith("US-") else "india")
            cfg = self.us_cfg if market == "us" else self.india_cfg

            # Expiry check on YES
            if dec_norm == "YES":
                max_age = float(cfg.get("max_candle_age_minutes", 90))
                cts = ticket.get("candle_timestamp")
                if cts:
                    c_utc = ensure_utc(datetime.datetime.fromisoformat(str(cts).replace("Z", "+00:00")))
                    age_min = (now - c_utc).total_seconds() / 60.0
                    if age_min > max_age:
                        reason = "Expired (candle %.1f min old > %.1f min)" % (age_min, max_age)
                        if self.store is not None:
                            self.store.expire_ticket(approval_id, reason, decided_at_ist=ist_iso(now))
                        else:
                            sig_path = self.us_paths.signals_path if market == "us" else self.india_paths.signals_path
                            s_doc = read_json_safe(sig_path, default={"signals": [], "tickets": [], "emitted_keys": []}) or {}
                            for t in s_doc.get("tickets", []):
                                if t.get("approval_id") == approval_id and t.get("status") == "PENDING_APPROVAL":
                                    t["status"] = "EXPIRED"
                                    t["decision_note"] = reason
                            atomic_write_json(sig_path, s_doc)
                        return {"status": "EXPIRED", "approval_id": approval_id, "error": reason}

            if market == "us":
                if dec_norm == "NO":
                    res = execute_us_decision(ticket, "NO", self.us_paths, cfg=self.us_cfg, now_utc=now, store=self.store, reply_text="NO (%s)" % source)
                    broadcast_notice(
                        "[US PAPER REJECTED] %s %d %s (%s)" % (ticket["side"], ticket["quantity"], ticket["symbol"], approval_id),
                        "Approval ID %s was rejected. USD paper portfolio unchanged." % approval_id,
                        self.us_cfg, urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls,
                    )
                    return {"status": "REJECTED", "market": "us", "approval_id": approval_id, "result": res}
                try:
                    res = execute_us_decision(ticket, "YES", self.us_paths, cfg=self.us_cfg, now_utc=now, store=self.store, reply_text="YES (%s)" % source)
                    tr = res["trade_record"]
                    pf = res["portfolio"]
                    broadcast_notice(
                        "[US PAPER SIMULATED] %s %d %s @ USD %.2f" % (tr["side"], tr["qty"], tr["symbol"], tr["price"]),
                        "Trade ID: %s\nApproval ID: %s\nCash After: USD %.2f\nStatus: PAPER / SIMULATED ONLY"
                        % (tr["trade_id"], approval_id, pf["cash"]),
                        self.us_cfg, urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls,
                    )
                    return {"status": "APPROVED_SIMULATED", "market": "us", "approval_id": approval_id, "result": res}
                except USApprovalError as exc:
                    return {"status": "BLOCKED", "market": "us", "approval_id": approval_id, "error": str(exc)}

            # India execution path
            if self.store is None:
                try:
                    res = execute_decision(ticket, dec_norm, self.india_paths, cfg=self.india_cfg, now_utc=now, reply_text="%s (%s)" % (dec_norm, source))
                    notify_decision_confirmation(res, ticket, self.india_cfg, urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls)
                    return {"status": res["outcome"], "market": "india", "approval_id": approval_id, "result": res}
                except ApprovalError as exc:
                    return {"status": "BLOCKED", "market": "india", "approval_id": approval_id, "error": str(exc)}

            # Store-backed atomic India execution via hydrated temp workspace
            st = self._load_india_state()
            with tempfile.TemporaryDirectory() as tmp:
                p = IndiaPaths(Path(tmp) / "india_exec")
                p.ensure_state_dir()
                atomic_write_json(p.config_path, self.india_cfg)
                atomic_write_json(p.portfolio_path, st["portfolio"])
                atomic_write_json(p.decisions_path, {"decisions": st["decisions"]})
                atomic_write_json(p.ledger_path, {"orders": st["orders"]})
                atomic_write_json(p.signals_path, {"signals": st["signals"], "tickets": st["tickets"], "emitted_keys": []})
                if dec_norm == "NO":
                    res = execute_decision(ticket, "NO", p, cfg=self.india_cfg, now_utc=now, reply_text="NO (%s)" % source)
                    self.store.record_rejection("india", approval_id, res["decision"], decided_at_ist=ist_iso(now))
                    notify_decision_confirmation(res, ticket, self.india_cfg, urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls)
                    return {"status": "REJECTED", "market": "india", "approval_id": approval_id, "result": res}
                try:
                    res = execute_decision(ticket, "YES", p, cfg=self.india_cfg, now_utc=now, reply_text="YES (%s)" % source)
                except ApprovalError as exc:
                    return {"status": "BLOCKED", "market": "india", "approval_id": approval_id, "error": str(exc)}
                self.store.record_execution("india", res["ledger_record"], res["trade_record"], res["portfolio"], res["decision"])
                notify_decision_confirmation(res, ticket, self.india_cfg, urlopen_fn=self.notify_urlopen_fn, smtp_cls=self.smtp_cls)
                return {"status": "APPROVED_SIMULATED", "market": "india", "approval_id": approval_id, "result": res}

    def handle_telegram_webhook(self, update, *, secret_header="", now_utc=None):
        """Process inbound Telegram webhook update with secret header + chat_id + user_id checks."""
        expected_secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
        is_render = os.environ.get("RENDER", "").strip().lower() in ("1", "true", "yes")
        if is_render and not expected_secret:
            return {"status": "unauthorized_webhook_secret"}
        if expected_secret and not hmac.compare_digest(str(secret_header or ""), expected_secret):
            return {"status": "unauthorized_webhook_secret"}

        tg_on, token, allowed_chat, allowed_user = telegram_settings(self.india_cfg)
        if not tg_on:
            return {"status": "disabled"}

        now = ensure_utc(now_utc) if now_utc is not None else utc_now()
        if "callback_query" in update:
            cb = update["callback_query"] or {}
            cb_id = cb.get("id")
            from_user = str((cb.get("from") or {}).get("id", ""))
            msg = cb.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            msg_id = msg.get("message_id")
            if chat_id != allowed_chat or from_user != allowed_user:
                if cb_id:
                    try:
                        _tg_post(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Unauthorized user.", "show_alert": True}, urlopen_fn=self.notify_urlopen_fn)
                    except Exception:
                        pass
                return {"status": "unauthorized"}
            data = str(cb.get("data") or "").strip()
            if ":" not in data:
                return {"status": "ignored"}
            verb, aid = data.split(":", 1)
            if verb.strip().upper() not in ("APPROVE", "REJECT"):
                return {"status": "ignored"}
            res = self.decide_ticket(aid.strip(), "YES" if verb.strip().upper() == "APPROVE" else "NO", source="Telegram webhook", now_utc=now)
            if cb_id:
                try:
                    _tg_post(token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": str(res.get("status", "DONE"))[:180]}, urlopen_fn=self.notify_urlopen_fn)
                except Exception:
                    pass
            if res.get("status") in ("APPROVED_SIMULATED", "REJECTED", "EXPIRED", "ALREADY_DECIDED"):
                _clear_buttons(token, allowed_chat, msg_id, self.notify_urlopen_fn)
            return res

        if "message" in update:
            msg = update["message"] or {}
            from_user = str((msg.get("from") or {}).get("id", ""))
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            if chat_id != allowed_chat or from_user != allowed_user:
                return {"status": "unauthorized"}
            parts = str(msg.get("text") or "").strip().split()
            if not parts:
                return {"status": "ignored"}
            cmd = parts[0].lower().split("@")[0]

            if cmd in ("/start", "/help"):
                send_telegram_message(
                    token, allowed_chat,
                    "DUAL-MARKET PAPER TRADER (INDIA NSE + US)\n"
                    "Mode: PAPER / SIMULATED ONLY (Live orders permanently disabled)\n"
                    "Commands: /status, /portfolio, /signals, /history, /pause, /resume, /approve <ID>, /reject <ID>",
                    urlopen_fn=self.notify_urlopen_fn,
                )
                return {"status": "info_replied", "command": cmd}
            if cmd in ("/status", "/portfolio"):
                snap = self.dashboard_snapshot(now_utc=now)
                ind, us = snap["india"], snap["us"]
                txt = "\n".join([
                    "DUAL-MARKET STATUS (PAPER ONLY | DB: %s)" % snap["storage_backend"],
                    "INDIA NSE: %s | Paused=%s | Cash=INR %.2f | NetPnL=%+.2f | Pos=%d | Pending=%d"
                    % (ind["market_status"], ind["paused"], ind["summary"]["cash"], ind["summary"]["net_realized_pnl"], ind["summary"]["open_positions_count"], len(ind["pending_tickets"])),
                    "US EQUITY: %s | Paused=%s | Cash=USD %.2f | Realized=%+.2f | Pos=%d | Pending=%d"
                    % (us["market_status"], us["paused"], us["summary"]["cash"], us["summary"]["realized_pnl"], us["summary"]["open_positions_count"], len(us["pending_tickets"])),
                ])
                send_telegram_message(token, allowed_chat, txt, urlopen_fn=self.notify_urlopen_fn)
                return {"status": "info_replied", "command": cmd}
            if cmd == "/signals":
                snap = self.dashboard_snapshot(now_utc=now)
                lines = ["PENDING PAPER TICKETS:"]
                for m_key in ("india", "us"):
                    for t in snap[m_key]["pending_tickets"]:
                        lines.append("- [%s] %s | %s %d %s @ %.2f" % (m_key.upper(), t["approval_id"], t["side"], t["quantity"], t["symbol"], t["entry"]))
                if len(lines) == 1:
                    lines.append("None pending.")
                send_telegram_message(token, allowed_chat, "\n".join(lines), urlopen_fn=self.notify_urlopen_fn)
                return {"status": "info_replied", "command": "/signals"}
            if cmd == "/history":
                snap = self.dashboard_snapshot(now_utc=now)
                lines = ["RECENT PAPER TRADES:"]
                for tr in snap["india"]["trade_history"][-5:]:
                    lines.append("- [INR] %s %s %d %s @ %.2f" % (tr.get("trade_id"), tr.get("side"), tr.get("qty"), tr.get("symbol"), tr.get("price")))
                for tr in snap["us"]["trade_history"][-5:]:
                    lines.append("- [USD] %s %s %d %s @ %.2f" % (tr.get("trade_id"), tr.get("side"), tr.get("qty"), tr.get("symbol"), tr.get("price")))
                if len(lines) == 1:
                    lines.append("No simulated trades recorded yet.")
                send_telegram_message(token, allowed_chat, "\n".join(lines), urlopen_fn=self.notify_urlopen_fn)
                return {"status": "info_replied", "command": "/history"}
            if cmd in ("/pause", "/resume"):
                target = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("india", "us", "all") else "all"
                res = self.set_paused(target, cmd == "/pause", now_utc=now)
                send_telegram_message(token, allowed_chat, "%s %s: paused=%s" % (cmd.upper(), target.upper(), res["paused"]), urlopen_fn=self.notify_urlopen_fn)
                return {"status": "paused" if res["paused"] else "resumed"}
            if cmd in ("/approve", "/reject") and len(parts) >= 2:
                return self.decide_ticket(parts[1].strip(), "YES" if cmd == "/approve" else "NO", source="Telegram command", now_utc=now)
        return {"status": "ignored"}
