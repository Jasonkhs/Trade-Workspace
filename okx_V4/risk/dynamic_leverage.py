"""Trend/volatility leverage proposal, always bounded by an explicit runtime cap.

The default runtime cap is 2x. Higher tiers (up to 50x) require the caller to
explicitly raise runtime_cap after independent risk approval and validation.
"""
def leverage_cap(trend_strength, annualized_volatility,
                 exchange_max=50, runtime_cap=2):
    exchange_max = max(1, min(50, int(exchange_max)))
    runtime_cap = max(1, min(exchange_max, int(runtime_cap)))
    trend = max(0.0, min(1.0, float(trend_strength)))
    vol = max(0.0, float(annualized_volatility))

    if vol >= 1.50 or trend < 0.35:
        proposed = 1
    elif vol >= 1.00 or trend < 0.55:
        proposed = 2
    elif vol >= 0.70 or trend < 0.68:
        proposed = 3
    elif vol >= 0.45 or trend < 0.78:
        proposed = 5
    elif vol >= 0.30 or trend < 0.88:
        proposed = 10
    elif vol >= 0.20 or trend < 0.95:
        proposed = 20
    else:
        proposed = 50
    return min(proposed, exchange_max, runtime_cap)
