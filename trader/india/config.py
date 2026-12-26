"""Configuration, path layout, and permanent paper-only safety guards for India NSE trading."""

import copy
import json
import os
from pathlib import Path

from trader.india.costs import (
    CostModelError,
    DEFAULT_COST_MODEL,
    ZERODHA_NSE_COST_MODEL,
    normalize_cost_model,
)

DEFAULT_WATCHLIST = ("RELIANCE", "TCS", "INFY", "HDFCBANK")

DEFAULT_CONFIG = {
    "market": "india",
    "exchange": "NSE",
    "exchanges": ["NSE"],
    "segment": "CASH_EQUITY",
    "currency": "INR",
    "broker": "paper_india",
    "mode": "simulation",
    "paper": True,
    "live_enabled": False,
    "allow_options": False,
    "allow_margin": False,
    "allow_short": False,
    "manual_approval_required": True,
    "virtual_capital": 50000.0,
    "timeframe": "1h",
    "risk_per_trade_pct": 0.5,
    "risk_per_trade_inr": 250.0,
    "max_daily_risk_inr": 500.0,
    "max_trades_per_day": 2,
    "max_orders_per_day": 6,
    "min_reward_risk": 1.5,
    "cash_buffer_pct": 5.0,
    "max_position_pct": 50.0,
    "require_stop": True,
    "no_entries_before": "09:15",
    "no_entries_after": "15:15",
    "flat_by": "15:25",
    "max_candle_age_minutes": 90,
    "min_candles": 20,
    "scan_grace_seconds": 20,
    "watchlist": list(DEFAULT_WATCHLIST),
    "extra_holidays": {},
    "cost_model": copy.deepcopy(ZERODHA_NSE_COST_MODEL),
    "notifications": {
        "telegram_enabled": True,
        "email_enabled": True,
        "startup_notify": True,
        "lifecycle_notify": True,
        "position_updates_notify": True,
        "eod_summary_notify": True,
        "outage_notify": True,
        "poll_interval_seconds": 3,
        "bot_long_poll_timeout": 20,
    },
    "ai_review": {
        "enabled": False,
        "provider": "gemini",
        "model": "gemini-2.5-flash",
        "timeout_seconds": 10,
    },
}


class IndiaConfigError(Exception):
    """Raised when India trading configuration is invalid or violates paper-only safety."""


class IndiaPaths(object):
    """Filesystem paths for the India paper-trading runtime."""

    def __init__(self, base_dir=None):
        env_dir = os.environ.get("INDIA_DATA_DIR", "").strip()
        if base_dir is not None:
            root = Path(base_dir)
        elif env_dir:
            root = Path(env_dir)
        else:
            root = Path(__file__).resolve().parent
        self.base_dir = root
        self.state_dir = root / "state"
        self.config_path = root / "config.json"
        self.portfolio_path = root / "portfolio.json"
        self.watchlist_path = root / "watchlist.json"
        self.ledger_path = root / "simulated_orders.json"
        self.scans_path = self.state_dir / "scans.json"
        self.signals_path = self.state_dir / "signals.json"
        self.risk_path = self.state_dir / "risk.json"
        self.decisions_path = self.state_dir / "decisions.json"
        self.telegram_state_path = self.state_dir / "telegram_state.json"
        self.pid_path = self.state_dir / "scanner.pid"
        self.status_path = self.state_dir / "scanner.status.json"
        self.stop_sentinel_path = self.state_dir / "scanner.stop"
        self.log_path = self.state_dir / "india.log"

    def ensure_state_dir(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)


def assert_paper_only(cfg):
    """Permanently block live trading, margin, options, short selling, or auto-execution."""
    if not isinstance(cfg, dict):
        raise IndiaConfigError("Configuration must be a JSON object")
    if str(cfg.get("market", "")).strip().lower() != "india":
        raise IndiaConfigError("India engine requires market='india'")
    if str(cfg.get("currency", "")).strip().upper() != "INR":
        raise IndiaConfigError("India engine requires currency='INR'")
    if cfg.get("paper") is not True:
        raise IndiaConfigError("LIVE TRADING DISABLED: config 'paper' must be true")
    if cfg.get("live_enabled") is not False:
        raise IndiaConfigError("LIVE TRADING DISABLED: config 'live_enabled' must be false")
    if cfg.get("allow_margin") is not False:
        raise IndiaConfigError("Margin/leverage is permanently disabled (allow_margin must be false)")
    if cfg.get("allow_options") is not False:
        raise IndiaConfigError("Options/derivatives are permanently disabled (allow_options must be false)")
    if cfg.get("allow_short") is not False:
        raise IndiaConfigError("Short selling is permanently disabled (allow_short must be false)")
    if cfg.get("manual_approval_required") is not True:
        raise IndiaConfigError("Manual approval is mandatory (manual_approval_required must be true)")


def load_config(path=None, overrides=None):
    """Load and validate India configuration, enforcing permanent paper-only invariants."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if path is not None:
        p = Path(path)
        if not p.exists():
            raise IndiaConfigError("Configuration file not found: %s" % p)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise IndiaConfigError("Cannot parse configuration %s: %s" % (p, exc))
        if not isinstance(raw, dict):
            raise IndiaConfigError("Configuration must be a JSON object: %s" % p)
        cfg.update(raw)

    if overrides:
        cfg.update(overrides)

    # Normalize watchlist to uppercase unique list preserving order
    raw_wl = cfg.get("watchlist")
    if not isinstance(raw_wl, list) or not raw_wl:
        raise IndiaConfigError("Configuration watchlist must be a non-empty list")
    watchlist = []
    for sym in raw_wl:
        s = str(sym).strip().upper()
        if s and s not in watchlist:
            watchlist.append(s)
    if not watchlist:
        raise IndiaConfigError("Configuration watchlist cannot be empty")
    cfg["watchlist"] = watchlist

    # Enforce NSE cash equity only
    cfg["exchange"] = "NSE"
    cfg["exchanges"] = ["NSE"]
    cfg["segment"] = "CASH_EQUITY"

    if str(cfg.get("timeframe", "")).strip().lower() != "1h":
        raise IndiaConfigError("India scanner requires timeframe='1h'")
    cfg["timeframe"] = "1h"

    cap = cfg.get("virtual_capital")
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or float(cap) <= 0:
        raise IndiaConfigError("virtual_capital must be a positive number")
    cfg["virtual_capital"] = float(cap)

    risk_inr = cfg.get("risk_per_trade_inr")
    if isinstance(risk_inr, bool) or not isinstance(risk_inr, (int, float)) or float(risk_inr) <= 0:
        raise IndiaConfigError("risk_per_trade_inr must be a positive number")
    cfg["risk_per_trade_inr"] = float(risk_inr)

    risk_pct = cfg.get("risk_per_trade_pct")
    if isinstance(risk_pct, bool) or not isinstance(risk_pct, (int, float)) or float(risk_pct) <= 0:
        raise IndiaConfigError("risk_per_trade_pct must be a positive number")
    cfg["risk_per_trade_pct"] = float(risk_pct)

    grace = cfg.get("scan_grace_seconds", 20)
    if isinstance(grace, bool) or not isinstance(grace, (int, float)) or float(grace) < 0:
        raise IndiaConfigError("scan_grace_seconds must be a non-negative number")
    cfg["scan_grace_seconds"] = float(grace)

    # Merge nested optional sections without dropping defaults
    notif = copy.deepcopy(DEFAULT_CONFIG["notifications"])
    if isinstance(cfg.get("notifications"), dict):
        notif.update(cfg["notifications"])
    cfg["notifications"] = notif

    ai_rev = copy.deepcopy(DEFAULT_CONFIG["ai_review"])
    if isinstance(cfg.get("ai_review"), dict):
        ai_rev.update(cfg["ai_review"])
    cfg["ai_review"] = ai_rev

    try:
        cfg["cost_model"] = normalize_cost_model(cfg.get("cost_model"))
    except CostModelError as exc:
        raise IndiaConfigError(str(exc)) from exc

    assert_paper_only(cfg)
    return cfg
