from trader.common.paper_engine import execute

CONFIG = "trader/india/config.json"
LEDGER = "trader/india/simulated_orders.json"


def simulate_order(order, *, risk_passed_today,
                   explicit_yes, allow_once):
    return execute(
        CONFIG, LEDGER, order,
        risk_passed_today=risk_passed_today,
        explicit_yes=explicit_yes,
        allow_once=allow_once
    )
