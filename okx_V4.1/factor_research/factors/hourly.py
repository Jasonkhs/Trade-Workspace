"""日频公开数据五因子的小时级实验版；公式方向固定，不沿用日频绩效结论。"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from data.okx_hourly import HOUR_MS

FACTOR_DIRECTIONS = {
    "momentum_30d": 1,
    "reversal_3d": -1,
    "max_30d": -1,
    "amihud_illiq_30d": 1,
    "funding_rate_7d": -1,
}
LOOKBACK_HOURS = 30 * 24
SKIP_HOURS = 3 * 24
FUNDING_WINDOW_MS = 7 * 24 * HOUR_MS


def raw_factors(
    candles: pd.DataFrame, funding: pd.DataFrame, signal_end_ms: int
) -> dict[str, float]:
    """只使用已完成且结束时刻不晚于 signal_end_ms 的 K 线与资金费。"""

    frame = candles.loc[candles["ts_ms"] + HOUR_MS <= signal_end_ms].sort_values(
        "ts_ms"
    )
    if len(frame) < LOOKBACK_HOURS + 1:
        raise ValueError("小时 K 线不足 721 根")
    frame = frame.tail(LOOKBACK_HOURS + 1)
    stamps = frame["ts_ms"].to_numpy(dtype="int64")
    if not np.all(np.diff(stamps) == HOUR_MS):
        raise ValueError("小时 K 线存在缺口")
    close = frame["close"].to_numpy(dtype="float64")
    volume = frame["volume_usd"].to_numpy(dtype="float64")
    if not np.isfinite(close).all() or np.any(close <= 0):
        raise ValueError("价格必须有限且为正")
    if not np.isfinite(volume).all() or np.any(volume < 0):
        raise ValueError("成交额必须有限且非负")
    hourly_return = close[1:] / close[:-1] - 1.0
    valid_volume = np.where(volume[1:] > 0, volume[1:], np.nan)
    illiquidity = np.abs(hourly_return) / valid_volume * 1.0e9
    if np.isfinite(illiquidity).sum() < LOOKBACK_HOURS // 2:
        raise ValueError("有效成交额不足")

    recent_funding = funding.loc[
        (funding["ts_ms"] > signal_end_ms - FUNDING_WINDOW_MS)
        & (funding["ts_ms"] <= signal_end_ms)
    ]
    if len(recent_funding) < 9:
        raise ValueError("近 7 日已结算资金费事件不足 9 次")
    rates = recent_funding["rate"].to_numpy(dtype="float64")
    if not np.isfinite(rates).all():
        raise ValueError("资金费率必须有限")
    # 用 720 个小时收益代替原来的 30 个日收益；这是新实验，不与日频结果等价。
    values = {
        "momentum_30d": close[-1 - SKIP_HOURS] / close[-1 - LOOKBACK_HOURS] - 1.0,
        "reversal_3d": close[-1] / close[-1 - SKIP_HOURS] - 1.0,
        "max_30d": float(np.max(hourly_return)),
        "amihud_illiq_30d": float(np.nanmean(illiquidity)),
        "funding_rate_7d": float(np.mean(rates)),
    }
    if not all(math.isfinite(value) for value in values.values()):
        raise ValueError("因子计算得到非有限值")
    return values


def cross_sectional_scores(
    candles_by_symbol: dict[str, pd.DataFrame],
    funding_by_symbol: dict[str, pd.DataFrame],
    signal_end_ms: int,
) -> pd.DataFrame:
    """五个方向调整后的因子在当时币池标准化，再等权合成。"""

    if len(candles_by_symbol) < 5 or set(candles_by_symbol) != set(funding_by_symbol):
        raise ValueError("小时实验需要至少五个相同的标的及其资金费")
    rows = {
        symbol: raw_factors(
            candles_by_symbol[symbol], funding_by_symbol[symbol], signal_end_ms
        )
        for symbol in sorted(candles_by_symbol)
    }
    raw = pd.DataFrame.from_dict(rows, orient="index")
    directed = raw.mul(pd.Series(FACTOR_DIRECTIONS), axis="columns")
    zscore = pd.DataFrame(index=directed.index)
    for factor in FACTOR_DIRECTIONS:
        column = directed[factor]
        lower, upper = column.quantile([0.01, 0.99])
        clipped = column.clip(lower=lower, upper=upper)
        spread = float(clipped.std(ddof=0))
        zscore[factor] = (clipped - clipped.mean()) / spread if spread > 0 else 0.0
    zscore["score"] = zscore.mean(axis=1)
    return zscore.sort_values("score", ascending=False)
