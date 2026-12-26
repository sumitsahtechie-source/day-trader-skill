"""India NSE 1-hour paper-trading system (simulated only; live trading disabled)."""

from trader.india.config import DEFAULT_CONFIG, DEFAULT_WATCHLIST, IndiaPaths, assert_paper_only, load_config

__all__ = [
    "DEFAULT_CONFIG",
    "DEFAULT_WATCHLIST",
    "IndiaPaths",
    "assert_paper_only",
    "load_config",
]
