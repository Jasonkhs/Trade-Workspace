"""Risk-budget sizing in quote notional; exchange lot checks are mandatory."""
from dataclasses import dataclass

@dataclass
class SizingResult:
    notional: float
    margin_required: float
    risk_budget: float
    reason: str

def calculate_notional(equity, stop_distance_pct, round_trip_cost_pct,
                       risk_pct=0.0025, max_instrument_pct=0.15,
                       leverage_cap=2, min_notional=0.0):
    equity = float(equity)
    risk_budget = max(0.0, equity * risk_pct)
    total_loss_pct = float(stop_distance_pct) + float(round_trip_cost_pct)
    if equity <= 0 or total_loss_pct <= 0:
        return SizingResult(0, 0, risk_budget, "invalid equity or cost/stop estimate")
    risk_notional = risk_budget / total_loss_pct
    cap_notional = equity * max_instrument_pct
    notional = min(risk_notional, cap_notional, equity * max(1, leverage_cap))
    if notional < min_notional:
        return SizingResult(0, 0, risk_budget, "minimum lot exceeds risk budget; skip")
    return SizingResult(notional, notional / max(1, leverage_cap), risk_budget, "ok")
