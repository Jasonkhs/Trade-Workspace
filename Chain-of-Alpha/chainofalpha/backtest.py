"""附录 D 的 Top-k/drop-n 组合。份额可以分割，收盘调仓、逐日盯市。"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .config import Config

_CASH_TOLERANCE = 1e-12  # 相对调仓前净值的记账舍入容差


def return_metrics(returns: pd.Series, annual_days: int = 252) -> dict[str, float]:
    """公式 18、19。超额指标应传入同日组合净收益减指数收益。"""
    if returns.empty or not np.isfinite(returns).all():
        raise ValueError("收益序列不能为空，也不能跳过缺失的收益")
    annual = float(returns.mean()) * annual_days
    # 先去掉一个常数，避免重复 0.1 之类数值的舍入误差制造极大 IR。
    volatility = float((returns - returns.iloc[0]).std(ddof=1)) * math.sqrt(annual_days)
    return {
        "annualized_return": annual,
        "ir": annual / volatility if volatility > 0 else math.nan,
    }


def _members(
    held: np.ndarray,
    scores: np.ndarray,
    tradable: np.ndarray,
    config: Config,
    first_allocation: bool,
) -> tuple[np.ndarray, np.ndarray, int, int]:
    """限制股票的换入/换出个数，余额不足时优先恢复持仓数量。"""
    eligible = tradable & np.isfinite(scores)
    ranked = np.flatnonzero(eligible)
    # 上游按代码升序排列列，稳定排序保留并列时的代码次序。
    ranked = ranked[np.argsort(-scores[ranked], kind="stable")]
    if not len(ranked):
        # 没有可排名的标的时不能继续享有已退池股票之后的收益。仍有
        # 报价且可交易的已有持仓全部卖出，其余因停牌等原因冻结份额。
        frozen = held & ~tradable
        exits = int((held & tradable).sum())
        return frozen, frozen, 0, exits
    k = max(1, math.floor(config.top_fraction * len(ranked)))
    limit = k if first_allocation else max(1, k // config.horizon)
    desired = ranked[:k]
    selected = held.copy()
    unwanted = held & tradable
    unwanted[desired] = False
    order = np.full(len(scores), len(scores))
    order[ranked] = np.arange(len(ranked))
    possible_sales = np.flatnonzero(unwanted)
    worst_first = possible_sales[np.argsort(-order[possible_sales], kind="stable")]
    # 只有今日可买入的股票才需要名额。先补齐空缺，再用剩余额度换股，
    # 否则 k 增长时会每天买卖同样数量，一直留有缺口。
    possible_buys = desired[~held[desired]][:limit]
    slots_needed = int(held.sum()) + len(possible_buys) - k
    # 退池及无分数的可交易持仓排在卖出队首，仍受每日卖出额度限制。
    # 停牌持仓继续占用名额，不以不可成交的卖单为买单提供资金。
    exits = int((held & tradable & ~eligible).sum())
    sales = min(limit, len(worst_first), max(exits, slots_needed))
    selected[worst_first[:sales]] = False
    buys = max(0, k - int(selected.sum()))
    selected[possible_buys[:buys]] = True
    # 尚未轮到卖出的池外股票既不能补仓，也不能用已退池的信息提前出清。
    frozen = selected & ~eligible
    return selected, frozen, k, limit


def _fund(
    before: np.ndarray,
    selected: np.ndarray,
    frozen: np.ndarray,
    config: Config,
) -> tuple[np.ndarray, float, float, float]:
    """求费用后的等额目标。所有金额均以上一收盘调仓前的净值为单位。"""
    target = np.where(frozen, before, 0.0)
    liquid = selected & ~frozen
    count = int(liquid.sum())
    available = max(0.0, 1.0 - float(target.sum()))
    # 全部持仓冻结时，二分求解及权重归一化的舍入余款不能形成新持仓，
    # 否则复牌后这只股票会绕过每日新增名额。真实现金或有可卖份额时照常交易。
    if count and (available > _CASH_TOLERANCE or (before[~frozen] > 0).any()):
        exited = float(before[~selected].sum())
        # 待定的等额目标为 x。买入费率 b、卖出费率 s，解
        # n*x + b*Σ(x-w)+ + s*Σ(w-x)+ + s*exited = available。
        # 各段的斜率均为正，二分 52 步使资金误差在双精度舍入量级。
        current = before[liquid]
        lower, upper = 0.0, available / count
        for _ in range(52):
            value = (lower + upper) * 0.5
            buys = np.maximum(value - current, 0).sum()
            sells = np.maximum(current - value, 0).sum() + exited
            if (
                count * value + buys * config.open_cost + sells * config.close_cost
                > available
            ):
                upper = value
            else:
                lower = value
        target[liquid] = lower
    buy = float(np.maximum(target - before, 0).sum())
    sell = float(np.maximum(before - target, 0).sum())
    cost = buy * config.open_cost + sell * config.close_cost
    if target.sum() + cost > 1 + _CASH_TOLERANCE:
        raise ArithmeticError("调仓后出现资金透支")
    return target, buy, sell, cost


def backtest(
    scores: pd.DataFrame,
    close: pd.DataFrame,
    config: Config,
    benchmark: pd.Series | None = None,
    volume: pd.DataFrame | None = None,
    universe: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """逐日账本与调仓后权重。索引 t+1 对应 t 收盘交易至 t+1 收盘的持有期。

    当日行情无法交易时冻结已有份额。仅盯市账本延用上一笔报价，信号不填值；
    如测试末仍有持仓没有当日报价，直接终止，不将停牌或退市假定为无损。
    """
    if (
        len(close) < 2
        or not close.index.is_monotonic_increasing
        or not close.index.is_unique
    ):
        raise ValueError("回测需要至少两个互异且按升序排列的交易日")
    if close.columns.empty or not close.columns.is_unique:
        raise ValueError("回测需要唯一股票代码")
    for frame in (scores, volume, universe):
        if frame is not None and not frame.index.equals(close.index):
            raise ValueError("信号、行情及股票池的日期必须一致")
        if frame is not None and not frame.columns.equals(close.columns):
            raise ValueError("信号、行情及股票池的股票代码必须一致")
    if benchmark is not None:
        benchmark = benchmark.reindex(close.index)
        if not (np.isfinite(benchmark) & (benchmark > 0)).all():
            raise ValueError("指数收盘价必须为正并覆盖每个测试交易日")
        bench = benchmark.to_numpy(dtype=float)
    symbols = close.columns.sort_values()
    prices = close[symbols]
    if (prices <= 0).any().any() or np.isinf(prices).any().any():
        raise ValueError("收盘价须为正数，缺测时可以为 NaN")
    quotes = prices.notna()
    tradable = quotes if volume is None else quotes & (volume[symbols] > 0)
    mask = quotes if universe is None else quotes & universe[symbols]
    # 先剔除信号日的池外记录，再确认成交日仍在池且可以成交。
    signals = scores[symbols].where(mask).shift(config.execution_lag).where(mask)
    values = signals.to_numpy(dtype=float)
    valid_quotes = quotes.to_numpy(dtype=bool)
    tradable_values = tradable.to_numpy(dtype=bool)
    marked = prices.ffill().to_numpy(dtype=float)

    nav = 1.0
    before = np.zeros(len(symbols), dtype=float)
    weights = np.zeros((len(close) - 1, len(symbols)), dtype=float)
    rows = []
    first = True
    for position in range(len(close) - 1):
        held = before > 0
        selected, frozen, k, limit = _members(
            held,
            values[position],
            tradable_values[position],
            config,
            first,
        )
        target, buy, sell, cost = _fund(before, selected, frozen, config)
        weights[position] = target / (1 - cost)
        current = target > 0
        first = first and not current.any()
        # 选股、买卖和手续费到此全部确定，此后才使用下一收盘报价。
        end = position + 1
        unpriced = current & ~valid_quotes[end]
        if end == len(close) - 1 and unpriced.any():
            names = ", ".join(symbols[unpriced].astype(str))
            raise ValueError(f"测试末日持仓缺少估值报价，需核对停牌或退市结算：{names}")
        ending = np.zeros_like(before)
        ending[current] = target[current] * (
            marked[end, current] / marked[position, current]
        )
        gross_return = float((ending - target).sum())
        net_return = gross_return - cost
        if not math.isfinite(net_return) or net_return <= -1:
            raise ArithmeticError("组合净值无效，请检查价格尺度及费用")
        nav *= 1 + net_return
        before = ending / (1 + net_return)
        index_return = (
            math.nan if benchmark is None else bench[end] / bench[position] - 1
        )
        rows.append(
            {
                "k": k,
                "limit": limit,
                "held": int(current.sum()),
                "added": int((current & ~held).sum()),
                "removed": int((held & ~current).sum()),
                "cash_exit": limit if k == 0 else 0,
                "frozen": int(frozen.sum()),
                "unpriced": int(unpriced.sum()),
                "buy": buy,
                "sell": sell,
                "cost": cost,
                "gross_return": gross_return,
                "net_return": net_return,
                "nav": nav,
                "benchmark_return": index_return,
                "excess_return": net_return - index_return,
            }
        )
    index = close.index[1:].rename("date")
    daily = pd.DataFrame(rows, index=index)
    if benchmark is not None:
        daily["benchmark_nav"] = bench[1:] / bench[0]
        daily["excess_nav"] = (1 + daily["excess_return"]).cumprod()
    return daily, pd.DataFrame(weights, index=index, columns=symbols)[close.columns]
