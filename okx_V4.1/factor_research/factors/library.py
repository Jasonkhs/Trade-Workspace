"""八个起步因子的向量化实现。

约定：

- 输入 ``FactorContext`` 的面板 index 为历史标签（含 ``close[T]``），输出同 index。
- 只做“T 时点已知信息”的计算，不引用未来行；执行价格与标签收益由下游模块处理。
- 方向 ``direction`` 只描述原始值的经济含义，统一乘方向在 preprocess 一次完成。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .context import FactorContext, factor_params
from .registry import register_factor


def _log_positive(frame: pd.DataFrame) -> pd.DataFrame:
    return np.log(frame.where(frame > 0))


@register_factor(
    name="momentum_30d",
    category="momentum",
    direction=1,
    dependencies=("prices",),
    lookback=30,
    economic_rationale="加密市场动量在 1 个月尺度较稳；剔除最近 3 日避免把短期反转算进动量。",
    leakage_risk="使用 close[T] 与更早收盘，T 收盘后才可得；执行必须用 open[T+1]，不得用 close[T] 成交。",
    version="1.0.0",
    neutralization="market_cap_sector",
)
def momentum_30d(ctx: FactorContext) -> pd.DataFrame:
    """30 日动量，剔除最近 3 日：``close[T-3] / close[T-30] - 1``（27 日区间）。"""

    params = factor_params(ctx.config, "momentum_30d")
    window = int(params.get("window", 30))
    skip = int(params.get("skip_days", 3))
    if window <= 1 or skip < 0 or skip >= window:
        raise ValueError(f"momentum_30d 参数非法：window={window}, skip_days={skip}")
    return ctx.close.shift(skip) / ctx.close.shift(window) - 1.0


@register_factor(
    name="reversal_3d",
    category="reversal",
    direction=-1,
    dependencies=("prices",),
    lookback=3,
    economic_rationale="短期过度反应：最近 3 日涨幅高的币随后倾向回落。",
    leakage_risk="只用 close[T] 及之前数据；不得用当日收盘价成交。",
    version="1.0.0",
    neutralization="market_cap_sector",
)
def reversal_3d(ctx: FactorContext) -> pd.DataFrame:
    """3 日反转：``close[T] / close[T-3] - 1``，方向为负。"""

    window = int(factor_params(ctx.config, "reversal_3d").get("window", 3))
    if window < 1:
        raise ValueError(f"reversal_3d 的 window 必须为正，实际 {window}")
    return ctx.close / ctx.close.shift(window) - 1.0


@register_factor(
    name="size_log_mcap",
    category="size",
    direction=-1,
    dependencies=("market",),
    lookback=1,
    economic_rationale="小市值溢价：流通市值越小，长期期望收益越高（同时流动性更差、归零风险更高）。",
    leakage_risk="市值本身晚发布（默认 date+6h），标签 T 只能用更早一期市值，不能假设当天市值已公布。",
    version="1.0.0",
    neutralization="size_exempt",
)
def size_log_mcap(ctx: FactorContext) -> pd.DataFrame:
    """log 流通市值；preprocess 必须对该因子豁免“对自身市值中性化”。"""

    frame = _log_positive(ctx.mcap)
    return frame.replace([np.inf, -np.inf], np.nan)


@register_factor(
    name="max_30d",
    category="lottery",
    direction=-1,
    dependencies=("prices",),
    lookback=30,
    economic_rationale="彩票偏好：近 30 日出现过的最大单日涨幅越高，未来收益越低。",
    leakage_risk="滚动窗口只含 T 及之前收益；窗口内极值必须在 T 才可知。",
    version="1.0.0",
    neutralization="market_cap_sector",
)
def max_30d(ctx: FactorContext) -> pd.DataFrame:
    """近 30 日最大单日涨幅。"""

    params = factor_params(ctx.config, "max_30d")
    window = int(params.get("window", 30))
    min_periods = int(params.get("min_periods", max(5, window // 2)))
    returns = ctx.close.pct_change(fill_method=None)
    return returns.rolling(window, min_periods=min_periods).max()


@register_factor(
    name="amihud_illiq_30d",
    category="liquidity",
    direction=1,
    dependencies=("prices",),
    lookback=30,
    economic_rationale="Amihud 非流动性：单位成交额推动的价格变动越大，流动性溢价越高。",
    leakage_risk="使用 T 及之前的收益与成交额；成交额若被修订，历史标签只认当时版本。",
    version="1.0.0",
    neutralization="market_cap_sector",
)
def amihud_illiq_30d(ctx: FactorContext) -> pd.DataFrame:
    """30 日平均 Amihud 非流动性（乘以 scale 便于数值展示）。"""

    params = factor_params(ctx.config, "amihud_illiq_30d")
    window = int(params.get("window", 30))
    min_periods = int(params.get("min_periods", max(5, window // 2)))
    scale = float(params.get("scale", 1.0e9))
    returns = ctx.close.pct_change(fill_method=None)
    dollar_volume = ctx.volume.where(ctx.volume > 0)
    illiquidity = returns.abs() / dollar_volume * scale
    return illiquidity.rolling(window, min_periods=min_periods).mean()


@register_factor(
    name="funding_rate_7d",
    category="crowding",
    direction=-1,
    dependencies=("derivs",),
    lookback=7,
    economic_rationale="资金费率极高代表多头拥挤，常是反向信号；费率均值比单次结算更稳。",
    leakage_risk="每个 8 小时事件按真实时刻归属 bar_end 标签，只用 available_at <= T 的结算。",
    version="1.0.0",
    neutralization="market_cap_sector",
)
def funding_rate_7d(ctx: FactorContext) -> pd.DataFrame:
    """近 7 日 8 小时资金费率的均值（按事件加权，事件不足则 NaN）。"""

    params = factor_params(ctx.config, "funding_rate_7d")
    window = int(params.get("window_days", 7))
    min_events = int(params.get("min_events", 9))
    if window < 1:
        raise ValueError(f"funding_rate_7d 的 window_days 必须为正，实际 {window}")
    total = ctx.funding_daily.rolling(window, min_periods=1).sum()
    events = ctx.funding_event_count.rolling(window, min_periods=1).sum()
    denominator = events.where(events >= max(min_events, 1))
    return total / denominator


@register_factor(
    name="oi_mcap_change_7d",
    category="crowding",
    direction=1,
    dependencies=("derivs", "market"),
    lookback=7,
    economic_rationale="持仓量相对市值抬升代表新增杠杆与关注度，短期可能延续，也可能转向拥挤。",
    leakage_risk="OI 与市值均按各自发布延迟取当时可见版本，不得用同日未发布市值。",
    version="1.0.0",
    neutralization="market_cap_sector",
)
def oi_mcap_change_7d(ctx: FactorContext) -> pd.DataFrame:
    """OI/市值 比值的 7 日变化。"""

    window = int(factor_params(ctx.config, "oi_mcap_change_7d").get("window_days", 7))
    ratio = ctx.oi_daily / ctx.mcap.where(ctx.mcap > 0)
    return ratio / ratio.shift(window) - 1.0


@register_factor(
    name="unlock_30d_ratio",
    category="tokenomics",
    direction=-1,
    dependencies=("unlocks",),
    lookback=30,
    economic_rationale="未来 30 日解锁量占流通量比例越高，供给冲击越大，解禁前通常承压。",
    leakage_risk="允许使用未来解锁计划，但只限 available_at <= T 的公告；未公布日程不得出现。",
    version="1.0.0",
    neutralization="market_cap_sector",
)
def unlock_30d_ratio(ctx: FactorContext) -> pd.DataFrame:
    """已公布、落在 (T, T+30] 的解锁量 / 最新已知流通量。"""

    return ctx.unlock_ratio.copy()
