"""Zerodha NSE equity cost and slippage estimator (Delivery & Intraday).

Rates reflect Zerodha resident-individual NSE cash-equity charges:
  Delivery:
    - Brokerage: 0%
    - STT: 0.1% on buy and sell turnover (rounded to nearest integer rupee)
    - NSE transaction charge: 0.00307% on both sides (incl. IPFT)
    - SEBI turnover charge: INR 10 per crore (0.0001%) on both sides
    - GST: 18% on (brokerage + NSE transaction charge + SEBI charge)
    - Stamp duty: 0.015% on buy turnover only (rounded to nearest integer rupee)
    - DP charge: INR 15.34 per scrip per day on delivery sell

  Intraday (same-day buy and sell of same equity):
    - Brokerage: 0.03% or INR 20 per executed order, whichever is lower
    - STT: 0.025% on sell turnover only (rounded to nearest integer rupee)
    - NSE transaction charge: 0.00307% on both sides
    - SEBI turnover charge: INR 10 per crore (0.0001%) on both sides
    - GST: 18% on (brokerage + NSE transaction charge + SEBI charge)
    - Stamp duty: 0.003% on buy turnover only (rounded to nearest integer rupee)
    - DP charge: INR 0 (not applicable to intraday)

Slippage is tracked separately from statutory charges and defaults to 0.0 bps.
"""

import copy
import math

COST_RATE_KEYS = (
    "brokerage_pct",
    "brokerage_max_inr",
    "stt_buy_pct",
    "stt_sell_pct",
    "exchange_tx_pct",
    "sebi_pct",
    "stamp_duty_buy_pct",
    "gst_pct",
    "dp_charge_sell_inr",
)

ZERODHA_INTRADAY_RATES = {
    "brokerage_pct": 0.03,
    "brokerage_max_inr": 20.0,
    "stt_buy_pct": 0.0,
    "stt_sell_pct": 0.025,
    "exchange_tx_pct": 0.00307,
    "sebi_pct": 0.0001,
    "stamp_duty_buy_pct": 0.003,
    "gst_pct": 18.0,
    "dp_charge_sell_inr": 0.0,
}

ZERODHA_NSE_COST_MODEL = {
    "enabled": True,
    "provider": "zerodha_nse",
    "slippage_bps": 0.0,
    "stt_round_rupee": True,
    "stamp_round_rupee": True,
    "brokerage_pct": 0.0,
    "brokerage_max_inr": 0.0,
    "stt_buy_pct": 0.1,
    "stt_sell_pct": 0.1,
    "exchange_tx_pct": 0.00307,
    "sebi_pct": 0.0001,
    "stamp_duty_buy_pct": 0.015,
    "gst_pct": 18.0,
    "dp_charge_sell_inr": 15.34,
    "intraday": dict(ZERODHA_INTRADAY_RATES),
}

DEFAULT_COST_MODEL = {
    "enabled": False,
    "provider": "custom",
    "slippage_bps": 0.0,
    "stt_round_rupee": True,
    "stamp_round_rupee": True,
    "brokerage_pct": 0.0,
    "brokerage_max_inr": 0.0,
    "stt_buy_pct": 0.0,
    "stt_sell_pct": 0.0,
    "exchange_tx_pct": 0.0,
    "sebi_pct": 0.0,
    "stamp_duty_buy_pct": 0.0,
    "gst_pct": 0.0,
    "dp_charge_sell_inr": 0.0,
    "intraday": None,
}


class CostModelError(Exception):
    """Raised when cost_model configuration contains invalid or negative rates."""


def _nonneg(val, label):
    if isinstance(val, bool) or val is None:
        raise CostModelError("%s must be a non-negative number" % label)
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        raise CostModelError("%s must be a non-negative number" % label)
    if not math.isfinite(num) or num < 0:
        raise CostModelError("%s must be finite and >= 0" % label)
    return num


def _round_half_up_rupee(val):
    """Round to nearest integer rupee (>= 0.50 rounds up), matching STT/Zerodha rules."""
    return float(int(math.floor(float(val) + 0.5 + 1e-9)))


def _round_paise(val):
    return round(float(val) + 1e-12, 2)


def normalize_cost_model(raw):
    """Validate and normalize a cost_model config dict."""
    cfg = copy.deepcopy(DEFAULT_COST_MODEL)
    if raw is None:
        return cfg
    if not isinstance(raw, dict):
        raise CostModelError("cost_model must be a JSON object")

    cfg["enabled"] = bool(raw.get("enabled", False))
    if "provider" in raw and raw["provider"] is not None:
        cfg["provider"] = str(raw["provider"]).strip() or "custom"
    if "slippage_bps" in raw and raw["slippage_bps"] is not None:
        cfg["slippage_bps"] = _nonneg(raw["slippage_bps"], "cost_model.slippage_bps")
    if "stt_round_rupee" in raw and raw["stt_round_rupee"] is not None:
        cfg["stt_round_rupee"] = bool(raw["stt_round_rupee"])
    if "stamp_round_rupee" in raw and raw["stamp_round_rupee"] is not None:
        cfg["stamp_round_rupee"] = bool(raw["stamp_round_rupee"])

    for key in COST_RATE_KEYS:
        if key in raw and raw[key] is not None:
            cfg[key] = _nonneg(raw[key], "cost_model." + key)

    if "intraday" in raw and raw["intraday"] is not None:
        intra_raw = raw["intraday"]
        if not isinstance(intra_raw, dict):
            raise CostModelError("cost_model.intraday must be a JSON object")
        intra = {}
        for key in COST_RATE_KEYS:
            val = intra_raw.get(key, cfg[key])
            intra[key] = _nonneg(val, "cost_model.intraday." + key)
        cfg["intraday"] = intra
    return cfg


def apply_slippage(price, side, slippage_bps):
    """Return execution price adjusted adversely by `slippage_bps`."""
    px = float(price)
    bps = float(slippage_bps or 0.0)
    if bps <= 0:
        return round(px, 4)
    factor = bps / 10000.0
    if str(side).strip().upper() == "BUY":
        return round(px * (1.0 + factor), 4)
    return round(px * (1.0 - factor), 4)


def _rates_for_mode(cm, trade_mode):
    mode = str(trade_mode or "DELIVERY").strip().upper()
    if mode == "INTRADAY" and isinstance(cm.get("intraday"), dict):
        return cm["intraday"], "INTRADAY"
    if mode == "INTRADAY":
        return cm, "INTRADAY"
    return cm, "DELIVERY"


def estimate_trade_charges(
    side,
    turnover_inr,
    cost_model,
    *,
    trade_mode="DELIVERY",
    apply_dp=True
):
    """Estimate itemized NSE equity statutory/brokerage charges for one order leg.

    `trade_mode` is 'DELIVERY' or 'INTRADAY'.
    `apply_dp` controls whether the per-scrip-per-day DP fee applies on delivery SELL.
    Slippage is intentionally NOT included here; it is tracked separately.
    """
    cm = normalize_cost_model(cost_model)
    side_u = str(side).strip().upper()
    if not cm["enabled"]:
        return {
            "enabled": False,
            "trade_mode": str(trade_mode or "DELIVERY").upper(),
            "brokerage_inr": 0.0,
            "stt_inr": 0.0,
            "exchange_tx_inr": 0.0,
            "sebi_inr": 0.0,
            "stamp_duty_inr": 0.0,
            "gst_inr": 0.0,
            "dp_charge_inr": 0.0,
            "total_charges_inr": 0.0,
        }

    rates, mode_used = _rates_for_mode(cm, trade_mode)
    val = float(turnover_inr)

    raw_brok = val * rates["brokerage_pct"] / 100.0
    if rates["brokerage_max_inr"] > 0:
        brokerage = _round_paise(min(raw_brok, rates["brokerage_max_inr"]))
    else:
        brokerage = _round_paise(raw_brok)

    stt_pct = rates["stt_buy_pct"] if side_u == "BUY" else rates["stt_sell_pct"]
    raw_stt = val * stt_pct / 100.0
    stt = _round_half_up_rupee(raw_stt) if cm["stt_round_rupee"] else _round_paise(raw_stt)

    exchange_tx = _round_paise(val * rates["exchange_tx_pct"] / 100.0)
    sebi = _round_paise(val * rates["sebi_pct"] / 100.0)

    if side_u == "BUY":
        raw_stamp = val * rates["stamp_duty_buy_pct"] / 100.0
        stamp_duty = _round_half_up_rupee(raw_stamp) if cm["stamp_round_rupee"] else _round_paise(raw_stamp)
    else:
        stamp_duty = 0.0

    gst = _round_paise((brokerage + exchange_tx + sebi) * rates["gst_pct"] / 100.0)

    if side_u == "SELL" and mode_used == "DELIVERY" and apply_dp:
        dp_charge = _round_paise(rates["dp_charge_sell_inr"])
    else:
        dp_charge = 0.0

    total = _round_paise(brokerage + stt + exchange_tx + sebi + stamp_duty + gst + dp_charge)
    return {
        "enabled": True,
        "trade_mode": mode_used,
        "brokerage_inr": brokerage,
        "stt_inr": stt,
        "exchange_tx_inr": exchange_tx,
        "sebi_inr": sebi,
        "stamp_duty_inr": stamp_duty,
        "gst_inr": gst,
        "dp_charge_inr": dp_charge,
        "total_charges_inr": total,
    }
