"""离线研究审计。收益均为小数，按 UTC 归日，零无风险利率。"""

from math import e, isfinite, sqrt
from statistics import NormalDist

import numpy as np
import pandas as pd

from backtest.research_report import _daily_block_bootstrap

DAY_MS = 86_400_000
EULER_GAMMA = 0.5772156649015329


def _daily(frame):
    """日末最后可用开盘盯市。首尾不足整日仍计入，不能跳过中间日期。"""
    if frame.empty:
        raise ValueError("审计需要至少一条记录")
    ts = frame["ts"].to_numpy(dtype=float)
    if (
        not np.isfinite(ts).all()
        or (ts % 1 != 0).any()
        or (np.diff(ts) <= 0).any()
        or (np.diff(ts) > DAY_MS).any()
    ):
        raise ValueError("需要严格递增的毫秒时间戳，相邻记录间隔不超过一天")
    equity = frame["equity_curve"].to_numpy(dtype=float)
    if not np.isfinite(equity).all() or (equity <= 0).any():
        raise ValueError("累计净值必须有限且为正")
    days = ts // DAY_MS
    last = np.r_[days[1:] != days[:-1], True]
    values = equity[last]
    return last, values / np.r_[1.0, values[:-1]] - 1


def _sharpe(returns):
    # 防止等比净值序列的舍入噪声被当作波动。
    if len(returns) < 2 or np.std(returns, ddof=1) <= 1e-14:
        return None
    return float(returns.mean() / returns.std(ddof=1))


def daily_sharpe(frame):
    """与审计一致的非年化日夏普，供滚动验证使用。"""
    return _sharpe(_daily(frame)[1])


def _deflation(returns, sharpe, trials):
    """Bailey & López de Prado (2014), 式 (2)。

    https://davidhbailey.com/dhbpapers/deflated-sharpe.pdf#page=8
    各次搜索均用日频未年化夏普。试验间样本标准差用于估计零均值下的最大值。
    偏度和普通峰度用总体中心矩估计，保留正态峰度 3。
    """
    scores = np.asarray([] if trials is None else trials, dtype=float)
    if scores.ndim != 1 or not np.isfinite(scores).all():
        raise ValueError("试验夏普必须为一维有限数列")
    n = len(scores)
    result = {
        "dsr": None,
        "dsr_trials": n,
        "dsr_daily_threshold": None,
        "dsr_assumptions": "按试验独立和日收益独立近似，未校正相关性。少量或相关参数仅作诊断。",
    }
    if n < 2:
        return dict(result, dsr_status="insufficient_trials")
    if len(returns) < 30:
        return dict(result, dsr_status="insufficient_days")
    if sharpe is None:
        return dict(result, dsr_status="constant_returns")
    dispersion = float(scores.std(ddof=1))
    if dispersion <= 1e-14:
        return dict(result, dsr_status="constant_trials")

    normal = NormalDist()
    threshold = dispersion * (
        (1 - EULER_GAMMA) * normal.inv_cdf(1 - 1 / n)
        + EULER_GAMMA * normal.inv_cdf(1 - 1 / (n * e))
    )
    standardized = (returns - returns.mean()) / returns.std()
    skew = float((standardized**3).mean())
    kurtosis = float((standardized**4).mean())
    variance = 1 - skew * sharpe + (kurtosis - 1) * sharpe**2 / 4
    if not isfinite(variance) or variance <= 0:
        return dict(result, dsr_status="degenerate_variance")
    z = (sharpe - threshold) * sqrt((len(returns) - 1) / variance)
    return dict(
        result,
        dsr=normal.cdf(z),
        dsr_status="independence_approximation",
        dsr_daily_threshold=threshold,
        skewness=skew,
        kurtosis=kurtosis,
    )


def audit_metrics(frame, trials=None):
    """按累计净值审计，基准为首根开盘买入、期末持有，不扣费。"""
    last, returns = _daily(frame)
    prices = frame["open"].to_numpy(dtype=float)
    cost = frame["execution_cost"].to_numpy(dtype=float)
    position = frame["position"].to_numpy(dtype=float)
    if (
        not np.isfinite(prices).all()
        or (prices <= 0).any()
        or not np.isfinite(cost).all()
        or (cost < 0).any()
        or not np.isfinite(position).all()
    ):
        raise ValueError("开盘价、执行成本或持仓无效")

    equity = frame["equity_curve"].to_numpy(dtype=float)
    daily_price = prices[last]
    market = daily_price / np.r_[prices[0], daily_price[:-1]] - 1
    alpha = beta = None
    if len(market) >= 3 and market.std() > 1e-14:
        centered = market - market.mean()
        beta = float(centered @ (returns - returns.mean()) / (centered @ centered))
        alpha = float((returns.mean() - beta * market.mean()) * 365)

    # 净值和交易成本均以每期开盘前的基数计量，累计费用按初始本金折算。
    previous = np.r_[1.0, equity[:-1]]
    drawdown = equity / np.maximum.accumulate(np.r_[1.0, equity])[1:] - 1
    daily_equity = equity[last]
    days = pd.to_datetime(frame["ts"].to_numpy()[last], unit="ms", utc=True)
    monthly = pd.Series(daily_equity).groupby(days.strftime("%Y-%m")).last()
    monthly_returns = monthly / monthly.shift(1, fill_value=1.0) - 1
    sharpe = _sharpe(returns)
    uncertainty = _daily_block_bootstrap(returns)
    if "interpretation" in uncertainty:
        uncertainty["interpretation"] = (
            "历史样本日均收益的不确定性，不含选参偏差及市场状态变化。"
        )
    return {
        "daily_observations": len(returns),
        "daily_sharpe": sharpe,
        "annualized_sharpe": None if sharpe is None else sharpe * sqrt(365),
        "total_return": float(equity[-1] - 1),
        "max_drawdown": float(drawdown.min()),
        "max_drawdown_daily": float(
            (
                daily_equity / np.maximum.accumulate(np.r_[1.0, daily_equity])[1:] - 1
            ).min()
        ),
        "monthly_returns": monthly_returns.to_dict(),
        "benchmark_return": float(prices[-1] / prices[0] - 1),
        "beta": beta,
        "alpha_annualized": alpha,
        "execution_cost_initial_capital": float(previous @ cost),
        "turnover": float(np.abs(np.diff(np.r_[0.0, position])).sum()),
        "bootstrap": uncertainty,
        **_deflation(returns, sharpe, trials),
    }
