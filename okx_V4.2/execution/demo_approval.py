"""OKX Demo 单笔 BTC 永续开仓审批：只读证据 + PME 计划 + 整组风控。

只做只读查询，不读密钥、不下单：
1. 校验 ``side`` 与 ``bar_ts``（最近已收盘 1H 的开盘时间，毫秒），要求 K 线已收盘，
   并且到下一个整点（``bar_ts + 2H``）之前有效；``>=`` 该整点即过期。实时盘口与订单
   仍按短时有效期（60 秒证据、300 秒订单）控制。
2. 用独立 Demo 客户端采集近实时只读证据（账户配置、余额、持仓、挂单、合约规则、
   盘口、标记价、费率、逐仓档位、条件单），并读取 account/leverage-info 的真实逐仓杠杆。
3. 仅允许 BTC-USDT-SWAP 净持仓逐仓为空、无普通挂单、无条件单时开仓；逐仓抵押品走
   「空仓开仓预算」路径：可用 USDT 与 5000 USDT 预算上限的较小者。
4. Demo 空仓按单向 FOK 审批：只取成交对手方向的一档可用量（买看 ask_size、卖看
   bid_size），再乘 10% 流动性上限；该上限低于最小可成交量时属于盘口流动性暂不足。
5. 用 planner 生成一笔限价开仓意图，risk.validate_batch 整组复算；止损固定为入场价的
   2%，滑点 0.0002，单笔风险与名义上限取自 config/risk.yaml。
6. 用 account/max-size 校验最终数量。

杠杆只受交易所逐仓档位上限约束（不额外叠加 30 倍）；其他模式保持 1–30 倍不变。

异常口径：确定的策略/风控/限额拒单（风控复算拒绝、仓位与挂单状态不允许开仓、容量或
预算越界、取整后无单等）抛 ``DemoApprovalDenied``（``ValueError`` 子类），调用方可以
把它当作「这一根 K 线不开仓」处理；盘口流动性暂不足抛 ``DemoLiquidityPending``，调用方
应保留本根 K 线的开仓机会、下个轮询周期再试；快照缺失/过时、字段非法等可重试错误继续
抛 ``SnapshotRejected`` 或普通 ``ValueError``。任何情况下都不会返回未审批的意图。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path

import yaml

from position_engine.demo_adapter import (
    METADATA_OBSERVATION,
    SnapshotRejected,
    build_demo_decision,
    collect_demo_evidence,
    demo_entry_budget,
    observed_decision_time,
    observed_mark_price,
    observed_min_quantity,
    observed_price_tick,
    observed_taker_fee,
    observed_top_of_book,
    read_isolated_leverage,
    require_flat_net_position,
    require_max_size,
    require_no_algo_orders,
    require_no_pending_orders,
)
from position_engine.pme.contracts import (
    Direction,
    OrderIntent,
    Product,
    ProductAllocation,
    RiskConfig,
    RiskDecision,
    Side,
    StrategySignal,
    Verdict,
)
from position_engine.pme.planner import plan
from position_engine.pme.risk import validate_batch

HOUR_MS = 3_600_000
PURPOSE = "directional"
STOP_LOSS_FRACTION = Decimal("0.02")
SLIPPAGE_FRACTION = Decimal("0.0002")
BUDGET_CAP_USDT = Decimal("5000")
MAX_MARKET_AGE_SECONDS = 60
ORDER_TTL_SECONDS = 300
# 最近一根已收盘 1H 的有效期：到下一个整点（bar_ts + 2H）即过期，不额外加 5 分钟门槛。
SIGNAL_WINDOW_SECONDS = 3_600
MAX_LIQUIDITY_FRACTION = Decimal("0.1")
MAX_BASIS_STRESS_FRACTION = Decimal("0")
CONFIG_VERSION = "demo-btc-isolated-v4"
DEFAULT_RISK_PATH = Path(__file__).resolve().parents[1] / "config" / "risk.yaml"
ONE = Decimal(1)
ZERO = Decimal(0)
# 确定的策略/风控/限额拒单：刷新快照也不会变成可开仓，调用方按「本根 K 线不开仓」处理。
DEFINITE_DENIAL_REASONS = frozenset(
    {
        "position_not_flat",
        "unmapped_position",
        "position_margin_mode_mismatch",
        "pending_orders_present",
        "pending_algo_orders_present",
        "leverage_exceeds_tiers",
        "insufficient_margin_tier_coverage",
        "collateral_exceeds_budget_cap",
        "collateral_exceeds_available_cash",
        "no_available_demo_budget",
        "max_size_exceeded",
    }
)


class DemoApprovalDenied(ValueError):
    """确定的策略/风控/限额拒单（非临时快照问题）；本次不开仓。"""


class DemoLiquidityPending(ValueError):
    """盘口流动性暂不足最小张数；保留本根 K 线机会，下个周期再试。"""


@dataclass(frozen=True, slots=True)
class RiskLimits:
    """config/risk.yaml 中本审批实际使用的比例上限。"""

    fixed_risk_fraction: Decimal
    max_instrument_exposure: Decimal
    max_gross_exposure: Decimal
    margin_buffer_fraction: Decimal


def load_risk_limits(path: str | Path = DEFAULT_RISK_PATH) -> RiskLimits:
    """读取 risk.yaml；缺键或非 (0, 1] 比例直接拒绝。"""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError("risk_yaml_unreadable") from exc
    risk = raw.get("risk") if isinstance(raw, dict) else None
    if not isinstance(risk, dict):
        raise ValueError("risk_yaml_invalid")

    def fraction(key):
        try:
            value = Decimal(str(risk[key]))
        except (KeyError, InvalidOperation) as exc:
            raise ValueError(f"risk_yaml_missing:{key}") from exc
        if not value.is_finite() or not ZERO < value <= ONE:
            raise ValueError(f"risk_yaml_invalid:{key}")
        return value

    return RiskLimits(
        fixed_risk_fraction=fraction("max_risk_per_trade_pct"),
        max_instrument_exposure=fraction("max_instrument_notional_equity_pct"),
        max_gross_exposure=fraction("max_portfolio_gross_notional_equity_pct"),
        margin_buffer_fraction=fraction("min_liquidation_buffer_pct"),
    )


def approve_demo_entry(
    client,
    side,
    bar_ts,
    *,
    now: datetime | None = None,
    risk_path: str | Path = DEFAULT_RISK_PATH,
    budget_cap: Decimal = BUDGET_CAP_USDT,
) -> tuple[OrderIntent, RiskDecision, Decimal, Decimal]:
    """返回 ``(intent, verdict, stop_price, tick_size)``；无法安全开仓时抛 ValueError。

    ``side`` 为 ``long``/``short``；``bar_ts`` 是最近已收盘 1H 的开盘时间（毫秒）。
    ``verdict`` 是绑定该订单意图的 ``RiskDecision``，其 ``.verdict`` 为 ``allow``；
    ``stop_price`` 与 ``tick_size`` 均为 ``Decimal``。
    确定的策略/风控/限额拒单抛 ``DemoApprovalDenied``；盘口流动性暂不足抛
    ``DemoLiquidityPending``（两者都是 ``ValueError`` 子类，后者可下个周期重试）；
    其余为快照/输入错误。
    ``now`` 仅供离线测试注入固定时点，生产调用不传。
    """
    try:
        return _approve_demo_entry(
            client,
            side,
            bar_ts,
            now=now,
            risk_path=risk_path,
            budget_cap=budget_cap,
        )
    except ValueError:
        raise
    except Exception as exc:  # 网络/接口异常也按契约收敛为 ValueError
        raise ValueError(f"demo_entry_failed:{type(exc).__name__}") from exc


def _approve_demo_entry(
    client, side, bar_ts, *, now, risk_path, budget_cap
) -> tuple[OrderIntent, RiskDecision, Decimal, Decimal]:
    direction, order_side = _parse_side(side)
    bar_open_ms = _parse_bar_ts(bar_ts)
    clock = _clock(now)
    bar_close = datetime.fromtimestamp((bar_open_ms + HOUR_MS) / 1000, tz=timezone.utc)
    _require_bar_window(clock(), bar_close)
    if not isinstance(budget_cap, Decimal) or not budget_cap.is_finite() or budget_cap <= 0:
        raise ValueError("invalid_budget_cap")

    limits = load_risk_limits(risk_path)
    # 真实逐仓杠杆来自 account/leverage-info；Demo 只用交易所档位上限校验。
    leverage, _ = read_isolated_leverage(client, now=now)
    max_age = timedelta(seconds=MAX_MARKET_AGE_SECONDS)
    try:
        evidence = collect_demo_evidence(
            client,
            now=now,
            budget_cap=budget_cap,
            max_age_seconds=MAX_MARKET_AGE_SECONDS,
        )
        decided_at = max(observed_decision_time(evidence), clock())
        # 串行采集耗时后按决策时点复核 K 线窗口，避免用过期信号开仓。
        _require_bar_window(decided_at, bar_close)

        require_flat_net_position(
            evidence=evidence, decision_at=decided_at, max_age=max_age
        )
        require_no_pending_orders(
            evidence=evidence, decision_at=decided_at, max_age=max_age
        )
        require_no_algo_orders(client)

        budget = demo_entry_budget(
            evidence=evidence,
            decision_at=decided_at,
            max_age=max_age,
            budget_cap=budget_cap,
        )
        fee_rate = observed_taker_fee(
            evidence=evidence,
            decision_at=decided_at,
            max_age=max_age,
            metadata_freshness=METADATA_OBSERVATION,
        )
        tick = observed_price_tick(
            evidence=evidence, decision_at=decided_at, max_age=max_age
        )
        mark, _, _ = observed_mark_price(
            evidence=evidence, decision_at=decided_at, max_age=max_age
        )
        bid, ask, bid_size, ask_size, _, _ = observed_top_of_book(
            evidence=evidence, decision_at=decided_at, max_age=max_age
        )
        quote = ask if order_side is Side.BUY else bid
        # Demo 空仓单向 FOK：只按成交对手方向的一档可用量审批。
        executable_size = ask_size if order_side is Side.BUY else bid_size
        min_quantity = observed_min_quantity(
            evidence=evidence, decision_at=decided_at, max_age=max_age
        )
        # 10% 流动性上限低于最小可成交量：盘口暂不足，交给调用方下个周期重试。
        if executable_size * MAX_LIQUIDITY_FRACTION < min_quantity:
            raise DemoLiquidityPending("liquidity_below_min_size")
        entry = _entry_price(quote=quote, tick=tick, side=order_side)
        stop = _stop_price(entry=entry, direction=direction, tick=tick)
        config = _entry_config(
            limits=limits,
            leverage=leverage,
            fee_rate=fee_rate,
            budget=budget,
            mark=mark,
        )
        signal = StrategySignal(
            signal_id=f"demo-btc-1h-{bar_open_ms}-{side}",
            strategy_version="demo-1h-close-v4",
            purpose=PURPOSE,
            direction=direction,
            event_at=bar_close,
            available_at=bar_close,
            expires_at=bar_close + timedelta(seconds=SIGNAL_WINDOW_SECONDS),
            entry_price=entry,
            stop_price=stop,
        )
        decision = build_demo_decision(
            evidence,
            decision_at=decided_at,
            config=config,
            signal=signal,
            budget_cap=budget_cap,
            metadata_freshness=METADATA_OBSERVATION,
        )
        instrument = next(
            (row for row in decision.instruments if row.product is Product.PERP), None
        )
        if instrument is None or not instrument.margin_tiers:
            raise ValueError("missing_margin_tier_ceiling")
        # 首档裁剪：杠杆上限只取第一档的交易所上限（实测 100x），不叠加 30 倍。
        leverage_ceiling = instrument.margin_tiers[0].max_leverage
        planned = plan(decision, leverage_ceiling=leverage_ceiling)
        if len(planned.intents) != 1:
            raise DemoApprovalDenied("pme_no_single_entry")
        intent = planned.intents[0]
        if intent.product is not Product.PERP or intent.reduce_only:
            raise ValueError("pme_unexpected_intent")
        if intent.side is not order_side or intent.quantity <= 0:
            raise ValueError("pme_unexpected_intent")
        if intent.limit_price != entry:
            raise ValueError("pme_limit_price_mismatch")
        approvals = validate_batch(
            planned.target, planned.intents, decision, leverage_ceiling=leverage_ceiling
        )
        if len(approvals) != 1:
            raise ValueError("pme_approval_count")
        verdict = approvals[0]
        if verdict.verdict is not Verdict.ALLOW:
            raise DemoApprovalDenied("pme_rejected:" + ";".join(verdict.reasons))
        # 最终数量再受交易所容量约束；仓位/挂单已确认，执行层必须立即下单并复核。
        require_max_size(client, intent)
    except SnapshotRejected as exc:
        if str(exc) in DEFINITE_DENIAL_REASONS:
            raise DemoApprovalDenied(str(exc)) from exc
        raise
    return intent, verdict, stop, tick


def _parse_side(side):
    if side == "long":
        return Direction.LONG, Side.BUY
    if side == "short":
        return Direction.SHORT, Side.SELL
    raise ValueError("invalid_side")


def _parse_bar_ts(bar_ts):
    if isinstance(bar_ts, bool) or not isinstance(bar_ts, int):
        raise ValueError("invalid_bar_ts")
    if bar_ts <= 0 or bar_ts % HOUR_MS:
        raise ValueError("invalid_bar_ts")
    return bar_ts


def _clock(now):
    if now is None:
        return lambda: datetime.now(timezone.utc)
    if (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() != timedelta(0)
    ):
        raise ValueError("invalid_now")
    return lambda: now


def _require_bar_window(at, bar_close):
    """已收盘 1H 到下一个整点前有效；恰好到整点（>=）即过期。"""
    if at < bar_close:
        raise ValueError("bar_not_closed")
    if at - bar_close >= timedelta(seconds=SIGNAL_WINDOW_SECONDS):
        raise ValueError("stale_bar")


def _entry_price(*, quote, tick, side):
    """按价格步长取整：买入向上、卖出向下，取整方向对下单方不利。"""
    rounding = ROUND_CEILING if side is Side.BUY else ROUND_FLOOR
    return (quote / tick).to_integral_value(rounding=rounding) * tick


def _stop_price(*, entry, direction, tick):
    """止损固定为入场价的 2%，取整方向只放大止损距离，不缩小风险。"""
    if direction is Direction.LONG:
        raw = entry * (ONE - STOP_LOSS_FRACTION)
        stop = (raw / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        if stop <= 0 or stop >= entry:
            raise ValueError("invalid_stop_price")
    else:
        raw = entry * (ONE + STOP_LOSS_FRACTION)
        stop = (raw / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        if stop <= entry:
            raise ValueError("invalid_stop_price")
    return stop


def _entry_config(*, limits, leverage, fee_rate, budget, mark):
    """单产品组合：逐产品名义上限与组合上限取较小者作为唯一有效敞口上限。"""
    exposure_cap = min(limits.max_instrument_exposure, limits.max_gross_exposure)
    return RiskConfig(
        config_version=CONFIG_VERSION,
        venue="OKX",
        margin_mode="isolated",
        configured_perp_leverage=leverage,
        max_gross_exposure=exposure_cap,
        max_abs_net_exposure=exposure_cap,
        max_directional_btc=exposure_cap * budget / mark,
        fixed_risk_fraction=limits.fixed_risk_fraction,
        margin_buffer_fraction=limits.margin_buffer_fraction,
        fee_rate=fee_rate,
        slippage_fraction=SLIPPAGE_FRACTION,
        max_liquidity_fraction=MAX_LIQUIDITY_FRACTION,
        max_basis_stress_fraction=MAX_BASIS_STRESS_FRACTION,
        max_market_age_seconds=MAX_MARKET_AGE_SECONDS,
        order_ttl_seconds=ORDER_TTL_SECONDS,
        execution_latency_ms=0,
        allocations=(
            ProductAllocation(purpose=PURPOSE, spot_weight=ZERO, perp_weight=ONE),
        ),
    )
