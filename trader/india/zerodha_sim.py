"""Local paper-simulation adapter for India (no Zerodha or Kite Connect API calls)."""

from trader.common.paper_engine import execute
from trader.india.config import assert_paper_only, load_config

CONFIG = "trader/india/config.json"
LEDGER = "trader/india/simulated_orders.json"


def simulate_order(
    order,
    *,
    risk_passed_today,
    explicit_yes,
    allow_once,
    config_path=CONFIG,
    ledger_path=LEDGER
):
    """Record one local paper simulation in `simulated_orders.json` after safety checks."""
    cfg = load_config(config_path)
    assert_paper_only(cfg)
    return execute(
        config_path,
        ledger_path,
        order,
        risk_passed_today=risk_passed_today,
        explicit_yes=explicit_yes,
        allow_once=allow_once,
    )
