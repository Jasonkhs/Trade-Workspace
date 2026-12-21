"""Close-only trend indicators."""


def ema_pair(close, fast, slow):
    fast_ema = close.ewm(span=fast, adjust=False, min_periods=fast).mean()
    slow_ema = close.ewm(span=slow, adjust=False, min_periods=slow).mean()
    return fast_ema, slow_ema


def trailing_daily_sma(daily_close, regime_days):
    return daily_close.rolling(regime_days, min_periods=regime_days).mean()
