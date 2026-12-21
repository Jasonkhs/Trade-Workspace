"""OHLCV factor formulas; callers validate and order bars first."""

import numpy as np

from .technical import ema, sma

EPS = 1e-12


def zscore(s, window=240):
    min_periods = min(window, max(10, window // 4))
    m = s.rolling(window, min_periods=min_periods).mean()
    sd = s.rolling(window, min_periods=min_periods).std()
    return ((s - m) / (sd + EPS)).clip(-4, 4)


def add_factor_columns(x, c, h, l, o, v, *, bars_3h, bars_6h, bars_12h,  # noqa: E741 - 保持现有位置参数接口
                       bars_24h, bars_48h, bars_72h):
    r1 = c.pct_change()
    x["mom_6h"] = c.pct_change(bars_6h)
    x["mom_24h"] = c.pct_change(bars_24h)
    x["mom_72h"] = c.pct_change(bars_72h)
    if c.empty:
        fast_ema = c.ewm(span=bars_12h, adjust=False).mean()
        slow_ema = c.ewm(span=bars_48h, adjust=False).mean()
    else:
        fast_ema = ema(c, bars_12h, min_periods=0)
        slow_ema = ema(c, bars_48h, min_periods=0)
    x["trend_ema"] = (
        fast_ema / (slow_ema + EPS) - 1
    )
    x["reversal_3h"] = -c.pct_change(bars_3h)
    x["vol_24h"] = r1.rolling(bars_24h).std()
    x["vol_adj_mom"] = x["mom_24h"] / (x["vol_24h"] * np.sqrt(bars_24h) + EPS)
    x["close_location"] = ((c-l)-(h-c))/((h-l)+EPS)
    x["candle_body"] = (c-o)/(o+EPS)
    volume_mean = v.rolling(bars_24h).mean() if v.empty else sma(v, bars_24h)
    x["volume_surprise"] = v/(volume_mean+EPS)-1
    x["range_expansion"] = (h-l)/(c.rolling(bars_24h).std()+EPS)
