"""Transparent proportional trading-cost model; calibrate with actual OKX fills."""
def round_trip_cost_pct(taker_fee_rate, slippage_entry, slippage_exit, funding_cost_pct=0.0):
    return 2.0 * float(taker_fee_rate) + float(slippage_entry) + float(slippage_exit) + float(funding_cost_pct)

def net_return(gross_return, cost_pct):
    return float(gross_return) - float(cost_pct)
