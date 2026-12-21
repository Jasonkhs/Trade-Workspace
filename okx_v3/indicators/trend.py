"""Close-only trend indicators."""

from .technical import ema, sma


def ema_pair(close, fast, slow):
    if close.empty:
        return (
            close.ewm(span=fast, adjust=False, min_periods=fast).mean(),
            close.ewm(span=slow, adjust=False, min_periods=slow).mean(),
        )
    fast_ema = ema(close, fast).rename(close.name)
    slow_ema = ema(close, slow).rename(close.name)
    return fast_ema, slow_ema


def trailing_daily_sma(daily_close, regime_days):
    if daily_close.empty:
        return daily_close.rolling(regime_days, min_periods=regime_days).mean()
    return sma(daily_close, regime_days).rename(daily_close.name)
