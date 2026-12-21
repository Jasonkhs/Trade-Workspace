"""多因子策略的纯决策闸门；不访问交易所，也不提交订单。"""

from dataclasses import dataclass
from math import isfinite
from numbers import Real


@dataclass(frozen=True)
class FactorOrderPlan:
    """单步订单意图；开仓前还需原风控、合约精度和 OMS 核验。"""

    action: str
    side: str | None
    reason: str
    estimated_edge: float | None = None


def _nonnegative(value, name):
    """返回有限且非负的成本或缓冲值。"""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite nonnegative number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite nonnegative number") from exc
    if not isfinite(number) or number < 0:
        raise ValueError(f"{name} must be a finite nonnegative number")
    return number


def plan_factor_order(desired_direction, current_direction, *, research_approved=False,
                      risk_approved=False, expected_directional_return=None,
                      fee_per_side=0.0005, slippage_per_side=0.0002,
                      conservative_funding_cost=None, edge_buffer=0.0):
    """生成一次决策周期的 hold/close/open 意图。

    反向信号仅返回平仓意图；平仓核验后下一周期才可重新申请开仓。
    开仓要求独立验证的预测收益、资金费上界、研究准入和风控准入。
    `expected_directional_return` 为目标方向持有期的预期毛收益小数。
    """
    if (type(desired_direction) is not int or desired_direction not in (-1, 0, 1)
            or type(current_direction) is not int or current_direction not in (-1, 0, 1)):
        raise ValueError("directions must be integers in {-1, 0, 1}")
    if type(research_approved) is not bool or type(risk_approved) is not bool:
        raise ValueError("approval flags must be bool")
    fee = _nonnegative(fee_per_side, "fee_per_side")
    slippage = _nonnegative(slippage_per_side, "slippage_per_side")
    buffer = _nonnegative(edge_buffer, "edge_buffer")
    if current_direction and desired_direction != current_direction:
        side = "sell" if current_direction > 0 else "buy"
        return FactorOrderPlan("close", side, "close_before_new_entry")
    if current_direction:
        return FactorOrderPlan("hold", None, "existing_direction")
    if desired_direction == 0:
        return FactorOrderPlan("hold", None, "no_signal")
    if not research_approved:
        return FactorOrderPlan("hold", None, "research_not_approved")
    if not risk_approved:
        return FactorOrderPlan("hold", None, "risk_not_approved")
    if conservative_funding_cost is None or expected_directional_return is None:
        return FactorOrderPlan("hold", None, "missing_cost_or_forecast")
    funding = _nonnegative(conservative_funding_cost, "conservative_funding_cost")
    if isinstance(expected_directional_return, bool) or not isinstance(
            expected_directional_return, Real):
        raise ValueError("expected_directional_return must be finite")
    forecast = float(expected_directional_return)
    if not isfinite(forecast):
        raise ValueError("expected_directional_return must be finite")
    edge = forecast - 2 * (fee + slippage) - funding - buffer
    if edge <= 0:
        return FactorOrderPlan("hold", None, "insufficient_after_cost_edge", edge)
    side = "buy" if desired_direction > 0 else "sell"
    return FactorOrderPlan("open", side, "approved_positive_edge", edge)
