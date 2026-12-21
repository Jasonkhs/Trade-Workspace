"""单 BTC 方向的研究基准，输出与执行链路同口径的净敞口参考值。

本模块只做合成研究，不产生订单、不修改固定风险链路，也不构成历史业绩或样本外证据。
真实样本外比较需要另行批准的数据、锁定的配置和执行路径。基准不建模执行成本、保证金、
现金、交易步长和两腿对冲；这些属于执行链路，另行校验。

模型（净敞口以 USDT 计，除以账户权益得到无量纲比例；假设收益与敞口足够小，
复利和强平的非线性可以忽略，此时凯利比例近似为 μ/σ²）：

- 全凯利 ``f = μ / σ²``。μ 与 σ² 取同一期限：μ 是 ``ForecastBundle.expected_return``
  沿信号方向的符号化值，σ² 是 ``RiskSnapshot.volatility`` 的平方。若符号化 μ 非正，
  凯利参考值取 0，不反向下注。
- 普通半凯利 ``0.5 f``。
- 稳健半凯利 ``0.5 · s · max(0, s·μ − z·e) / σ²``，其中 s=+1（多）/ −1（空），
  e 是 ``estimation_error``（与 μ 同单位），z 由调用方显式给出。负号只用于让空头
  目标为负数。
- 约束后值：稳健半凯利的绝对值再取 ``min``，上限来自研究模型上限、配置的总敞口、
  净敞口和方向性 BTC 上限。约束只收紧，不放大，也不改变方向。模型上限默认 1 倍权益，
  理由是本基准不建模杠杆、融资和追加保证金；更高倍数需要另行论证。

同口径参考值：

- 固定风险：``s · 风险比例 · 入场价 / (|入场价 − 止损价| + 入场价 × 成本率)``，
  与 ``pme.planner`` 的固定风险公式一致（成本率为手续费加滑点）。
- 波动目标：``s · 目标波动率 / σ``，目标波动率必须与预测、波动率同一期限。

这两个参考值不加约束，便于与凯利参考值直接比较；约束只施加在稳健半凯利上。

边界规则：缺失、未来、过期、非有限或非正的关键值一律报错或显式返回 ``None``，
绝不用 0 顶替。``RiskSnapshot`` 没有期限字段，所以调用方必须显式声明波动率对应的
期限；与 ``ForecastBundle.horizon_seconds`` 不一致时还要显式确认，否则报错。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .contracts import (
    ZERO,
    DecisionInput,
    Direction,
    ForecastBundle,
    MarketSnapshot,
    Product,
    RiskSnapshot,
    StrategySignal,
    require_utc,
)
from .timeline import market_as_of

RESEARCH_VERSION = "pme-research-1"
# 输出定位：合成研究基准与接口，不是实盘或样本外结论。
RESEARCH_SCOPE = "synthetic-research-baseline"
ONE = Decimal(1)
HALF_KELLY = Decimal("0.5")
DEFAULT_ROBUST_Z = ONE
# 研究模型上限的默认值：单 BTC 无杠杆基准，敞口不超过 1 倍权益。
DEFAULT_MAX_NET_FRACTION = ONE
NUMBER_PLACES = Decimal("0.000001")
DIRECTION_SIGN = {Direction.LONG: ONE, Direction.SHORT: -ONE}


@dataclass(frozen=True, slots=True, kw_only=True)
class ResearchAssumptions:
    """调用方显式给出的研究假设，全部随结果记录，便于复跑与审计。

    ``risk_horizon_seconds``：``RiskSnapshot.volatility`` 对应的收益期限（秒）。
    ``robust_z``：稳健 μ 扣除几倍估计误差，默认 1 倍标准误。
    ``max_net_fraction``：研究模型允许的净敞口上限（权益的倍数），必须在 (0, 1]。
    ``volatility_target``：同一期限的目标收益波动率；``None`` 表示不计算该参考值。
    ``confirm_horizon_mismatch``：期限不一致时是否确认按同一口径解读。
    """

    risk_horizon_seconds: int
    robust_z: Decimal = DEFAULT_ROBUST_Z
    max_net_fraction: Decimal = DEFAULT_MAX_NET_FRACTION
    volatility_target: Decimal | None = None
    confirm_horizon_mismatch: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ResearchResult:
    """可审计、可经 ``to_wire`` 序列化的研究结果；带符号的值为负数时表示空头。"""

    research_version: str
    scope: str
    decision_at: datetime
    input_fingerprint: str
    config_version: str
    signal_id: str
    direction: Direction
    forecast_model_version: str
    risk_snapshot_id: str
    risk_version: str
    horizon_seconds: int
    risk_horizon_seconds: int
    horizon_mismatch_confirmed: bool
    expected_return: Decimal
    signed_expected_return: Decimal
    estimation_error: Decimal
    volatility: Decimal
    variance: Decimal
    robust_mu: Decimal
    full_kelly_fraction: Decimal
    half_kelly_fraction: Decimal
    robust_half_kelly_fraction: Decimal
    cap_fraction: Decimal
    constrained_fraction: Decimal
    equity: Decimal
    mark_price: Decimal
    net_exposure_usdt: Decimal
    target_btc: Decimal
    fixed_risk_net_fraction: Decimal | None
    volatility_target_net_fraction: Decimal | None
    assumptions: ResearchAssumptions
    reasons: tuple[str, ...]


def evaluate(
    decision: DecisionInput, assumptions: ResearchAssumptions
) -> ResearchResult:
    """在同一个冻结决策时点上计算凯利参考值与约束后值。"""
    require_utc(decision.decision_at)
    at = decision.decision_at
    _check_assumptions(assumptions)
    _check_config(decision)
    forecast = _frozen_forecast(decision)
    risk = _frozen_risk(decision)
    signal = _directional_signal(decision)
    account = decision.account
    require_utc(account.available_at)
    require_utc(account.event_at)
    if account.available_at > at or account.event_at > at:
        raise ValueError("账户快照在决策时点尚不可用（未来数据）")
    _require_finite("账户净值", account.equity)
    if account.equity <= 0:
        raise ValueError("账户净值必须为正，无法把敞口换算成权益比例")
    equity = account.equity
    mark_price = _mark_price(decision, signal)
    if mark_price is None:
        raise ValueError("缺少可用估值价格，无法把 BTC 敞口换算成 USDT")

    horizon_mismatch = forecast.horizon_seconds != assumptions.risk_horizon_seconds
    if horizon_mismatch and not assumptions.confirm_horizon_mismatch:
        raise ValueError(
            "期限口径不一致：预测期限 "
            f"{forecast.horizon_seconds} 秒，风险波动率声明期限 "
            f"{assumptions.risk_horizon_seconds} 秒；"
            "如确认两者按同一期限解读，请显式设置 confirm_horizon_mismatch=True"
        )

    sign = DIRECTION_SIGN[signal.direction]
    signed_mu = sign * forecast.expected_return
    variance = risk.volatility * risk.volatility
    favorable_mu = max(ZERO, signed_mu)
    full_kelly = sign * (favorable_mu / variance)
    half_kelly = full_kelly * HALF_KELLY
    robust_mu = max(ZERO, signed_mu - assumptions.robust_z * forecast.estimation_error)
    robust_half_kelly = sign * (robust_mu / variance) * HALF_KELLY

    caps = _caps(decision, assumptions, mark_price)
    cap_fraction = min(caps.values())
    magnitude = min(abs(robust_half_kelly), cap_fraction)
    constrained = ZERO if magnitude == 0 else sign * magnitude
    net_exposure = constrained * equity
    target_btc = net_exposure / mark_price

    reasons: list[str] = []
    if horizon_mismatch:
        reasons.append("期限口径不一致，已由调用方显式确认按同一期限解读")
    if robust_mu == 0:
        reasons.append("稳健 μ 非正（预期收益不足以覆盖估计误差），稳健半凯利为空仓")
    if abs(robust_half_kelly) > cap_fraction:
        binding = "、".join(
            name for name, value in caps.items() if value == cap_fraction
        )
        reasons.append(
            f"{binding} 将目标从 {_number(abs(robust_half_kelly))} "
            f"收紧到 {_number(cap_fraction)}"
        )
    elif cap_fraction == 0:
        reasons.append("风险上限为 0，目标为空仓")

    fixed_fraction, fixed_reason = _fixed_risk_fraction(
        decision, signal, sign, mark_price
    )
    if fixed_reason is not None:
        reasons.append(fixed_reason)
    volatility_fraction, volatility_reason = _volatility_target_fraction(
        risk, assumptions, sign
    )
    if volatility_reason is not None:
        reasons.append(volatility_reason)

    return ResearchResult(
        research_version=RESEARCH_VERSION,
        scope=RESEARCH_SCOPE,
        decision_at=at,
        input_fingerprint=decision.fingerprint,
        config_version=decision.config.config_version,
        signal_id=signal.signal_id,
        direction=signal.direction,
        forecast_model_version=forecast.model_version,
        risk_snapshot_id=risk.snapshot_id,
        risk_version=risk.risk_version,
        horizon_seconds=forecast.horizon_seconds,
        risk_horizon_seconds=assumptions.risk_horizon_seconds,
        horizon_mismatch_confirmed=horizon_mismatch,
        expected_return=forecast.expected_return,
        signed_expected_return=signed_mu,
        estimation_error=forecast.estimation_error,
        volatility=risk.volatility,
        variance=variance,
        robust_mu=robust_mu,
        full_kelly_fraction=full_kelly,
        half_kelly_fraction=half_kelly,
        robust_half_kelly_fraction=robust_half_kelly,
        cap_fraction=cap_fraction,
        constrained_fraction=constrained,
        equity=equity,
        mark_price=mark_price,
        net_exposure_usdt=net_exposure,
        target_btc=target_btc,
        fixed_risk_net_fraction=fixed_fraction,
        volatility_target_net_fraction=volatility_fraction,
        assumptions=assumptions,
        reasons=tuple(reasons),
    )


def _check_assumptions(assumptions: ResearchAssumptions) -> None:
    if assumptions.risk_horizon_seconds <= 0:
        raise ValueError("风险波动率声明期限必须为正的秒数")
    _require_finite("稳健 z", assumptions.robust_z)
    if assumptions.robust_z < 0:
        raise ValueError("稳健 z 不能为负")
    _require_finite("研究净敞口上限", assumptions.max_net_fraction)
    if not 0 < assumptions.max_net_fraction <= 1:
        raise ValueError("研究净敞口上限必须落在 (0, 1] 区间")
    if assumptions.volatility_target is not None:
        _require_finite("波动目标", assumptions.volatility_target)
        if assumptions.volatility_target <= 0:
            raise ValueError("波动目标必须为正")


def _check_config(decision: DecisionInput) -> None:
    config = decision.config
    _require_finite("固定风险比例", config.fixed_risk_fraction)
    if not 0 <= config.fixed_risk_fraction <= 1:
        raise ValueError("固定风险比例必须落在 [0, 1] 区间")
    for name, value in (
        ("费率", config.fee_rate),
        ("滑点比例", config.slippage_fraction),
    ):
        _require_finite(name, value)
        if value < 0:
            raise ValueError(f"{name}不能为负")


def _frozen_forecast(decision: DecisionInput) -> ForecastBundle:
    forecast = decision.forecast
    if forecast is None:
        raise ValueError("缺少冻结的 ForecastBundle：未知预测不能用 0 代替")
    require_utc(forecast.available_at)
    if forecast.available_at > decision.decision_at:
        raise ValueError("ForecastBundle 在决策时点之后才可用（未来数据）")
    if forecast.horizon_seconds <= 0:
        raise ValueError("预测期限必须为正的秒数")
    _require_finite("预测期望收益", forecast.expected_return)
    _require_finite("预测估计误差", forecast.estimation_error)
    if forecast.estimation_error < 0:
        raise ValueError("预测估计误差不能为负")
    return forecast


def _frozen_risk(decision: DecisionInput) -> RiskSnapshot:
    risk = decision.risk
    if risk is None:
        raise ValueError("缺少冻结的 RiskSnapshot：未知风险不能用 0 代替")
    require_utc(risk.available_at)
    require_utc(risk.expires_at)
    if risk.available_at > decision.decision_at:
        raise ValueError("RiskSnapshot 在决策时点之后才可用（未来数据）")
    if risk.expires_at <= decision.decision_at:
        raise ValueError("RiskSnapshot 在决策时点已过期")
    if risk.volatility is None:
        raise ValueError("波动率未知：不能用 0 代替")
    _require_finite("波动率", risk.volatility)
    if risk.volatility <= 0:
        raise ValueError("波动率必须为正")
    return risk


def _directional_signal(decision: DecisionInput) -> StrategySignal:
    signal = decision.signal
    if signal is None:
        raise ValueError("缺少方向信号：未知方向不能用 0 敞口代替")
    require_utc(signal.event_at)
    require_utc(signal.available_at)
    require_utc(signal.expires_at)
    if (
        signal.event_at > decision.decision_at
        or signal.available_at > decision.decision_at
    ):
        raise ValueError("信号在决策时点之后才可用（未来数据）")
    if signal.expires_at <= decision.decision_at:
        raise ValueError("信号在决策时点已过期")
    if signal.direction is Direction.FLAT:
        raise ValueError("信号方向为 flat，研究基准只评估已有多空方向")
    return signal


def _mark_price(decision: DecisionInput, signal: StrategySignal) -> Decimal | None:
    """估值价：永续参考价优先，其次现货，最后退回信号入场价。"""
    for product in (Product.PERP, Product.SPOT):
        market = market_as_of(decision.markets, product, decision.decision_at)
        price = _reference_price(market)
        if price is not None:
            return price
    if signal.entry_price is not None:
        _require_finite("信号入场价", signal.entry_price)
        if signal.entry_price > 0:
            return signal.entry_price
    return None


def _reference_price(market: MarketSnapshot | None) -> Decimal | None:
    if market is None:
        return None
    for candidate in (market.mark, market.index):
        if _positive(candidate):
            return candidate
    if _positive(market.bid) and _positive(market.ask):
        midpoint = (market.bid + market.ask) / 2
        if midpoint > 0:
            return midpoint
    if _positive(market.last):
        return market.last
    return None


def _positive(value: Decimal | None) -> bool:
    return value is not None and value.is_finite() and value > 0


def _caps(
    decision: DecisionInput, assumptions: ResearchAssumptions, mark_price: Decimal
) -> dict[str, Decimal]:
    """把所有约束换算成权益倍数；它们只收紧目标，不放大。"""
    config = decision.config
    equity = decision.account.equity
    for name, value in (
        ("总敞口上限", config.max_gross_exposure),
        ("净敞口上限", config.max_abs_net_exposure),
        ("方向性持仓上限", config.max_directional_btc),
    ):
        _require_finite(name, value)
        if value < 0:
            raise ValueError(f"{name}不能为负")
    return {
        "研究模型上限": assumptions.max_net_fraction,
        "总敞口上限": config.max_gross_exposure,
        "净敞口上限": config.max_abs_net_exposure,
        "方向性持仓上限": config.max_directional_btc * mark_price / equity,
    }


def _fixed_risk_fraction(
    decision: DecisionInput,
    signal: StrategySignal,
    sign: Decimal,
    mark_price: Decimal,
) -> tuple[Decimal | None, str | None]:
    """固定风险参考值；缺止损或入场价时返回 None 并说明，不返回 0。"""
    stop_price = signal.stop_price
    if stop_price is None:
        return (None, "缺少止损价，无法给出固定风险参考值")
    _require_finite("止损价", stop_price)
    entry_price = signal.entry_price if signal.entry_price is not None else mark_price
    _require_finite("入场价", entry_price)
    if entry_price <= 0 or stop_price <= 0:
        return (None, "入场价或止损价非正，无法给出固定风险参考值")
    config = decision.config
    cost_rate = config.fee_rate + config.slippage_fraction
    distance = abs(entry_price - stop_price)
    risk_per_btc = distance + entry_price * cost_rate
    if risk_per_btc <= 0:
        return (None, "止损距离与成本都为零，无法给出固定风险参考值")
    magnitude = config.fixed_risk_fraction * entry_price / risk_per_btc
    return (sign * magnitude, None)


def _volatility_target_fraction(
    risk: RiskSnapshot, assumptions: ResearchAssumptions, sign: Decimal
) -> tuple[Decimal | None, str | None]:
    """波动目标参考值；未提供目标时返回 None 并说明，不返回 0。"""
    if assumptions.volatility_target is None:
        return (None, "未提供波动目标，不给出波动目标参考值")
    magnitude = assumptions.volatility_target / risk.volatility
    return (sign * magnitude, None)


def _require_finite(name: str, value: Decimal) -> None:
    if not value.is_finite():
        raise ValueError(f"{name}必须是有限十进制数，未知或无效值不能用 0 代替")


def _number(value: Decimal) -> str:
    """把十进制写成最多六位小数的可读文本，用于审计说明。"""
    text = format(value.quantize(NUMBER_PLACES), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text not in {"", "-0"} else "0"
