"""因果、可复用的技术指标函数。

本模块只做离线技术指标计算，所有输出与输入共享同一索引；滚动窗口在热身期内
保持 NaN，不向前看、不 bfill、不使用 center=True。输入统一转为 float64，
但不修改调用方传入的对象。
"""

import numpy as np
import pandas as pd

__all__ = [
    "sma",
    "ema",
    "roc",
    "rsi",
    "macd",
    "bollinger_bands",
    "true_range",
    "atr",
    "obv",
]


def _as_series(values, name):
    """把输入标准化为 float64 的 pandas Series，并做基本类型校验。"""
    if isinstance(values, pd.DataFrame):
        if values.shape[1] != 1:
            raise ValueError(f"{name} 必须是单列数据，当前为 {values.shape[1]} 列")
        values = values.iloc[:, 0]
    if not isinstance(values, pd.Series):
        values = pd.Series(values)
    if values.empty:
        raise ValueError(f"{name} 不能为空")
    if pd.api.types.is_bool_dtype(values.dtype):
        raise TypeError(f"{name} 不能是布尔类型")
    if not pd.api.types.is_numeric_dtype(values.dtype):
        raise TypeError(f"{name} 必须是数值类型")
    return values.astype("float64")


def _validate_period(value, name, minimum=1):
    """校验窗口/周期参数必须是整数，且不小于 minimum。"""
    if isinstance(value, (bool, np.bool_)):
        raise TypeError(f"{name} 必须是整数")
    if not isinstance(value, (int, np.integer)):
        raise TypeError(f"{name} 必须是整数，当前为 {type(value).__name__}")
    period = int(value)
    if period < minimum:
        raise ValueError(f"{name} 必须大于等于 {minimum}，当前为 {period}")
    return period


def _validate_positive_float(value, name):
    """校验参数必须是有限且大于 0 的数值。"""
    if isinstance(value, (bool, np.bool_)):
        raise TypeError(f"{name} 必须是数值")
    if not isinstance(value, (int, float, np.integer, np.floating)):
        raise TypeError(f"{name} 必须是数值，当前为 {type(value).__name__}")
    number = float(value)
    if not np.isfinite(number) or number <= 0:
        raise ValueError(f"{name} 必须是有限且大于 0 的数值，当前为 {value}")
    return number


def _require_aligned(*series):
    """校验多个 Series 共享同一索引，避免按索引对齐带来的隐式重排。"""
    if not series:
        return
    base = series[0].index
    for other in series[1:]:
        if not other.index.equals(base):
            raise ValueError("输入的 Series 必须共享同一索引")


def _name(series, label):
    """给输出 Series 设置易读的名称并返回。"""
    series.name = label
    return series


def sma(values, window):
    """简单移动平均。

    window：窗口长度，必须是大于等于 1 的整数。前 window-1 根为 NaN。
    """
    values = _as_series(values, "values")
    window = _validate_period(window, "window")
    result = values.rolling(window, min_periods=window).mean()
    return _name(result, f"sma_{window}")


def ema(values, span, min_periods=None):
    """指数移动平均。

    span：平滑跨度，必须是大于等于 1 的整数。
    min_periods：要求的最小观测数，必须是大于等于 0 的整数。默认等于 span，
    与项目趋势 EMA 语义一致（前 span-1 根为 NaN）；传入 0 时与 adjust=False 的
    默认 min_periods=0 语义一致，从首根即输出值。
    """
    values = _as_series(values, "values")
    span = _validate_period(span, "span")
    if min_periods is None:
        min_periods = span
    else:
        min_periods = _validate_period(min_periods, "min_periods", minimum=0)
    result = values.ewm(span=span, adjust=False, min_periods=min_periods).mean()
    return _name(result, f"ema_{span}")


def roc(values, period=1):
    """变化率（百分比）。

    period：回看根数，必须是大于等于 1 的整数。roc = (close[t] /
    close[t-period] - 1) * 100，前 period 根为 NaN。
    """
    values = _as_series(values, "values")
    period = _validate_period(period, "period")
    result = values.pct_change(periods=period, fill_method=None) * 100.0
    return _name(result, f"roc_{period}")


def rsi(values, period=14):
    """相对强弱指数。

    period：平滑周期，必须是大于等于 1 的整数。采用 Wilder 平滑（alpha=1/period、
    adjust=False），前 period 根为 NaN；全程上涨为 100，全程下跌为 0，完全平坦为 50。
    """
    values = _as_series(values, "values")
    period = _validate_period(period, "period")
    delta = values.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss_safe = avg_loss.mask(avg_loss == 0.0)
    rs = avg_gain / avg_loss_safe
    result = 100.0 - (100.0 / (1.0 + rs))
    result = result.mask((avg_loss == 0.0) & (avg_gain > 0.0), 100.0)
    result = result.mask((avg_loss == 0.0) & (avg_gain == 0.0), 50.0)
    return _name(result, f"rsi_{period}")


def macd(values, fast=12, slow=26, signal=9):
    """MACD。

    fast/slow/signal 必须是大于等于 1 的整数，且 slow > fast。返回 DataFrame，
    列为 macd（快慢 EMA 之差）、signal（信号线）、histogram（macd - signal），
    索引与输入一致。
    """
    values = _as_series(values, "values")
    fast = _validate_period(fast, "fast")
    slow = _validate_period(slow, "slow")
    signal = _validate_period(signal, "signal")
    if slow <= fast:
        raise ValueError(f"slow 必须大于 fast，当前 fast={fast}，slow={slow}")
    fast_ema = ema(values, fast)
    slow_ema = ema(values, slow)
    macd_line = fast_ema - slow_ema
    signal_line = macd_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    histogram = macd_line - signal_line
    return pd.DataFrame(
        {"macd": macd_line, "signal": signal_line, "histogram": histogram},
        index=values.index,
    )


def bollinger_bands(values, window=20, num_std=2.0):
    """布林带。

    window 必须是大于等于 1 的整数，num_std 必须是大于 0 的数值。中轨为 SMA，
    标准差使用总体标准差（ddof=0）。返回 DataFrame，列为 middle/upper/lower。
    """
    values = _as_series(values, "values")
    window = _validate_period(window, "window")
    num_std = _validate_positive_float(num_std, "num_std")
    middle = values.rolling(window, min_periods=window).mean()
    std = values.rolling(window, min_periods=window).std(ddof=0)
    upper = middle + num_std * std
    lower = middle - num_std * std
    return pd.DataFrame(
        {"middle": middle, "upper": upper, "lower": lower},
        index=values.index,
    )


def true_range(high, low, close):
    """真实波幅 TR = max(high-low, |high-prev_close|, |low-prev_close|)。

    当前 high/low/close 任一缺失时 TR 为 NaN；首根允许没有 prev_close（此时
    TR = high - low），其余位置若 prev_close 缺失（前收盘缺口）也保持 NaN。
    high/low/close 必须共享同一索引。
    """
    high = _as_series(high, "high")
    low = _as_series(low, "low")
    close = _as_series(close, "close")
    _require_aligned(high, low, close)
    prev_close = close.shift(1)
    ranges = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    )
    tr = ranges.max(axis=1)
    missing_current = high.isna() | low.isna() | close.isna()
    missing_prev = prev_close.isna()
    # 首根允许没有 prev_close；其余位置 prev_close 缺失视为数据缺口
    missing_prev.iloc[0] = False
    return _name(tr.mask(missing_current | missing_prev), "true_range")


def atr(high, low, close, period=14):
    """平均真实波幅，采用 Wilder 平滑（alpha=1/period、adjust=False）。前
    period-1 根为 NaN；TR 缺失处也返回 NaN。high/low/close 必须共享同一索引。
    """
    period = _validate_period(period, "period")
    tr = true_range(high, low, close)
    result = tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    return _name(result.mask(tr.isna()), f"atr_{period}")


def obv(close, volume):
    """能量潮：上涨加成交量、下跌减成交量、平盘不变；首根 OBV 为 0。close 与
    volume 必须共享同一索引。

    仅当首行 close 与 volume 都有效时才把 OBV 起点初始化为 0；否则首行保持 NaN
    并向后传播。其余位置的成交量或前收盘缺失同样保留 NaN，不把缺失当作 0。
    """
    close = _as_series(close, "close")
    volume = _as_series(volume, "volume")
    _require_aligned(close, volume)
    direction = np.sign(close.diff())
    signed_volume = direction * volume
    # 仅当首行 close 与 volume 都有效时才初始化为 0；否则首行保持 NaN 并向后传播
    first_valid = not pd.isna(close.iloc[0]) and not pd.isna(volume.iloc[0])
    if first_valid:
        signed_volume.iloc[0] = 0.0
    return _name(signed_volume.cumsum(skipna=False), "obv")

