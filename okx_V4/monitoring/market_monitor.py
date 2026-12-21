"""Market data sanity checks."""
def validate_ohlcv_bar(bar):
    required = ["open", "high", "low", "close", "volume"]
    try:
        values = {k: float(bar[k]) for k in required}
    except (KeyError, TypeError, ValueError):
        return False, "missing_or_non_numeric_field"
    if any(v <= 0 for k, v in values.items() if k != "volume") or values["volume"] < 0:
        return False, "non_positive_price_or_negative_volume"
    if values["high"] < max(values["open"], values["close"], values["low"]):
        return False, "invalid_high"
    if values["low"] > min(values["open"], values["close"], values["high"]):
        return False, "invalid_low"
    return True, "ok"
