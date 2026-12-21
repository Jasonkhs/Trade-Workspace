"""附录 E 的截面预测指标、换手和多样性。所有分数均按原方向计算。"""

from __future__ import annotations

from collections.abc import Iterable
from numbers import Integral, Real

import numpy as np
import pandas as pd

_MIN_PAIRS = 3
# IC 的量级不超过 1，避免浮点舍入把近乎常数的序列变成巨大信息比。
_ZERO_STD = 8 * np.finfo(float).eps


def _check_panel(frame: pd.DataFrame) -> None:
    if not isinstance(frame, pd.DataFrame) or not frame.columns.is_unique:
        raise ValueError("输入应为列名不重复的日期×股票表")
    if not frame.index.is_unique or not frame.index.is_monotonic_increasing:
        raise ValueError("输入日期必须唯一且严格升序")


def _paired(
    left: pd.DataFrame, right: pd.DataFrame
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    _check_panel(left)
    _check_panel(right)
    if not left.index.equals(right.index) or not left.columns.equals(right.columns):
        raise ValueError("参与相关计算的日期和股票必须按相同顺序对齐")
    first = left.to_numpy(dtype=float, na_value=np.nan)
    second = right.to_numpy(dtype=float, na_value=np.nan)
    valid = np.isfinite(first) & np.isfinite(second)
    # 先在同一截面筛选成对可用值，再做排名。单边缺失不能改变另一边的名次。
    return np.where(valid, first, np.nan), np.where(valid, second, np.nan), valid


def _rank(values: np.ndarray) -> np.ndarray:
    return pd.DataFrame(values).rank(axis=1, method="average").to_numpy()


def _centered(values: np.ndarray, valid: np.ndarray, counts: np.ndarray) -> np.ndarray:
    # 每个截面可独立正比例缩放。避免对数量级悬殊的因子求平方时溢出。
    clean = np.where(valid, values, 0.0)
    scale = np.abs(clean).max(axis=1, keepdims=True, initial=0.0)
    clean /= np.where(scale > 0, scale, 1.0)
    mean = clean.sum(axis=1, keepdims=True) / np.maximum(counts[:, None], 1)
    return np.where(valid, clean - mean, 0.0)


def _correlation(left: np.ndarray, right: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """逐行 Pearson 相关。常数截面或过少配对无定义，不能记成零。"""
    counts = valid.sum(axis=1)
    first = _centered(left, valid, counts)
    second = _centered(right, valid, counts)
    product = np.sum(first * second, axis=1)
    denominator = np.sqrt(np.sum(first**2, axis=1) * np.sum(second**2, axis=1))
    result = np.full(len(left), np.nan)
    np.divide(
        product,
        denominator,
        out=result,
        where=(counts >= _MIN_PAIRS) & (denominator > 0),
    )
    return result.clip(-1.0, 1.0)


def daily_ic(signal: pd.DataFrame, returns: pd.DataFrame) -> pd.DataFrame:
    """公式 11、13，每个交易日分别计算原值相关和平均秩相关。"""
    first, second, valid = _paired(signal, returns)
    return pd.DataFrame(
        {
            "ic": _correlation(first, second, valid),
            "rank_ic": _correlation(_rank(first), _rank(second), valid),
        },
        index=signal.index,
    )


def summarize_ic(daily: pd.DataFrame) -> dict[str, float]:
    """公式 12、14 至 16。信息比用每日相关的样本标准差，不做年化。"""
    result = {}
    for column in ("ic", "rank_ic"):
        if column not in daily:
            raise ValueError(f"每日相关表缺少 {column} 列")
        values = daily[column].to_numpy(dtype=float, na_value=np.nan)
        values = values[np.isfinite(values)]
        mean = float(values.mean()) if len(values) else np.nan
        deviation = float(values.std(ddof=1)) if len(values) >= 2 else np.nan
        result[column] = mean
        result[column + "ir"] = mean / deviation if deviation > _ZERO_STD else np.nan
    return result


def turnover(signal: pd.DataFrame, top_fraction: float = 0.1) -> float:
    """公式 20，两日持仓集合的对称差大小除以当日 k，不再除以二。"""
    _check_panel(signal)
    if (
        isinstance(top_fraction, bool)
        or not isinstance(top_fraction, Real)
        or not 0 < top_fraction <= 1
    ):
        raise ValueError("top_fraction 应在 (0,1] 内")
    if len(signal) < 2 or not len(signal.columns):
        return np.nan
    # 并列时按代码升序，避免 CSV 行顺序影响换手。不能过滤未来收益缺失的股票。
    sorted_signal = signal.sort_index(axis=1)
    scores = sorted_signal.where(np.isfinite(sorted_signal))
    counts = scores.count(axis=1).to_numpy()
    k = np.maximum(1, np.floor(counts * top_fraction)).astype(int)
    ranks = scores.rank(axis=1, method="first", ascending=False).to_numpy()
    chosen = ranks <= k[:, None]
    consecutive = (counts[1:] > 0) & (counts[:-1] > 0)
    if not consecutive.any():
        return np.nan
    changes = np.count_nonzero(chosen[1:] != chosen[:-1], axis=1)
    return float(np.mean(changes[consecutive] / k[1:][consecutive]))


def diversity(
    signal: pd.DataFrame, references: Iterable[pd.DataFrame], top_k: int = 1
) -> float:
    """公式 21，先对每对因子取跨日平均秩相关，再对绝对值最大的 k 项取均值。

    空池无相似因子，约定多样性为 1。非空池若存在不可比较的因子，不把
    没有共同有效截面视为两者不相关。
    """
    _check_panel(signal)
    if isinstance(top_k, bool) or not isinstance(top_k, Integral) or top_k < 1:
        raise ValueError("多样性 top_k 必须为正整数")
    similarities = []
    for reference in references:
        first, second, valid = _paired(signal, reference)
        daily = _correlation(_rank(first), _rank(second), valid)
        finite = daily[np.isfinite(daily)]
        if not len(finite):
            return np.nan
        similarities.append(abs(float(finite.mean())))
    if not similarities:
        return 1.0
    closest = sorted(similarities, reverse=True)[:top_k]
    return 1.0 - float(np.mean(closest))


def score_factor(
    signal: pd.DataFrame,
    returns: pd.DataFrame,
    references: Iterable[pd.DataFrame],
    *,
    top_fraction: float = 0.1,
    diversity_k: int = 1,
) -> dict[str, float | int]:
    """第 4.1 节。收益标签只参与预测力评估，换手及多样性仅依据已知信号。"""
    daily = daily_ic(signal, returns)
    return {
        **summarize_ic(daily),
        "turnover": turnover(signal, top_fraction),
        "diversity": diversity(signal, references, diversity_k),
        "valid_days": int(daily["rank_ic"].count()),
    }
