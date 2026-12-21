"""固定风险目标规划器。

固定风险口径：风险预算 = 账户净值 × 固定风险比例；
每 BTC 的最坏亏损 = |入场价 − 止损价| + 入场价 × 成本率（手续费与滑点）；
总仓位（BTC）= 风险预算 ÷ 每 BTC 最坏亏损。
仓位再按 config.allocations 的显式产品路由拆成现货腿与永续腿：现货只能多头，永续可多可空。
权重是风险预算的绝对比例，不做归一化；某腿缺失时该腿对应的风险直接不投放。
多头方向可用负 perp_weight 显式配置空头永续对冲腿，此时必须给出 perp_entry_price 与
perp_stop_price，两条腿各按自己的入场到止损距离分配风险预算。
数据缺失或能力受限时只写 reasons（以「规划降级：」开头），mode 始终等于账户模式。
规划器只生成目标与订单意图；账户限额、合约档位与最坏路径由 risk 模块独立复算。
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from .contracts import (
    ZERO,
    AccountSnapshot,
    DecisionInput,
    Direction,
    InstrumentSpec,
    MarginTier,
    MarketSnapshot,
    Mode,
    OrderIntent,
    PlanResult,
    Position,
    Product,
    Side,
    StrategySignal,
    TargetPortfolio,
    require_utc,
)
from .risk import MIN_PERP_LEVERAGE, resolve_leverage_ceiling

ONE = Decimal(1)
PRODUCT_ORDER = (Product.SPOT, Product.PERP)
VERIFIED_QUALITY = "verified"
NUMBER_PLACES = Decimal("0.000001")


def plan(
    decision: DecisionInput, *, leverage_ceiling: int | None = None
) -> PlanResult:
    """按固定风险口径生成目标组合与订单意图。

    leverage_ceiling 缺省时沿用 1–30 倍杠杆区间；显式传入时按该上限校验，
    供只受交易所逐仓档位约束的 Demo 路径使用。
    """
    require_utc(decision.decision_at)
    decision_at = decision.decision_at
    markets = {
        product: _latest_market(decision.markets, product, decision_at)
        for product in PRODUCT_ORDER
    }
    instruments = {
        product: _latest_instrument(decision.instruments, product, decision_at)
        for product in PRODUCT_ORDER
    }
    prices = {product: _reference_price(markets[product]) for product in PRODUCT_ORDER}
    current = _quantities(decision.account.positions)

    blockers = _blocking_reasons(
        decision, markets, instruments, leverage_ceiling=leverage_ceiling
    )
    if blockers:
        target_quantities = dict(current)
        intents: tuple[OrderIntent, ...] = ()
        # 降级状态只用 reasons 标明；mode 始终沿用账户模式，避免与独立审批的绑定校验冲突。
        reasons = [f"规划降级：{blocker}" for blocker in blockers]
    else:
        target_quantities, intents, reasons = _planned_orders(
            decision, markets, instruments, prices, current
        )

    perp_instrument = instruments[Product.PERP]
    perp_multiplier = (
        perp_instrument.contract_multiplier if perp_instrument is not None else ONE
    )
    current_gross, current_net = _exposure_fractions(
        current, prices, perp_multiplier, decision.account.equity
    )
    target_gross, target_net = _exposure_fractions(
        target_quantities, prices, perp_multiplier, decision.account.equity
    )
    target = TargetPortfolio(
        decision_id=_decision_id(decision),
        decision_at=decision_at,
        input_fingerprint=decision.fingerprint,
        config_version=decision.config.config_version,
        target_positions=_positions(target_quantities, intents),
        current_gross_exposure=current_gross,
        current_net_exposure=current_net,
        target_gross_exposure=target_gross,
        target_net_exposure=target_net,
        reasons=tuple(reasons),
        mode=decision.account.mode,
    )
    return PlanResult(target=target, intents=intents)


def _decision_id(decision: DecisionInput) -> str:
    """决策 ID 由决策时点与输入摘要决定，保证同一输入重复规划得到同一 ID。"""
    stamp = decision.decision_at.strftime("%Y%m%dT%H%M%S%fZ")
    return f"decision-{stamp}-{decision.fingerprint[:12]}"


def _latest_market(
    markets: Sequence[MarketSnapshot], product: Product, at: datetime
) -> MarketSnapshot | None:
    """只使用决策时点已经可见的行情；同一产品取事件时间最新的一条。"""
    candidates = [
        market
        for market in markets
        if market.product == product
        and market.event_at <= at
        and market.available_at <= at
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda market: (market.event_at, market.available_at, market.snapshot_id),
    )


def _has_future_market(
    markets: Sequence[MarketSnapshot], product: Product, at: datetime
) -> bool:
    """是否存在该产品但决策时点还看不到的行情。"""
    return any(
        market.product == product and (market.available_at > at or market.event_at > at)
        for market in markets
    )


def _latest_instrument(
    instruments: Sequence[InstrumentSpec], product: Product, at: datetime
) -> InstrumentSpec | None:
    """取决策时点已生效且未过期的合约规则。"""
    candidates = [
        instrument
        for instrument in instruments
        if instrument.product == product
        and instrument.effective_at <= at
        and instrument.available_at <= at
    ]
    if not candidates:
        return None
    latest = max(
        candidates,
        key=lambda instrument: (
            instrument.effective_at,
            instrument.available_at,
            instrument.rule_version,
        ),
    )
    if latest.expires_at is not None and latest.expires_at <= at:
        return None
    return latest


def _reference_price(market: MarketSnapshot | None) -> Decimal | None:
    """用于估值与敞口的价格：标记价优先，其次指数价、买卖中价、最新成交价。"""
    if market is None:
        return None
    for candidate in (market.mark, market.index):
        if candidate is not None and candidate > 0:
            return candidate
    if (
        market.bid is not None
        and market.ask is not None
        and market.bid > 0
        and market.ask > 0
    ):
        return (market.bid + market.ask) / 2
    if market.last is not None and market.last > 0:
        return market.last
    return None


def _execution_price(market: MarketSnapshot | None, side: Side) -> Decimal | None:
    """可成交报价：买入取卖一，卖出取买一，缺失时退回参考价。"""
    if market is None:
        return None
    quote = market.ask if side is Side.BUY else market.bid
    if quote is not None and quote > 0:
        return quote
    return _reference_price(market)


def _round_down(value: Decimal, step: Decimal) -> Decimal:
    """按步长向下取整，保证取整后的数量不会放大风险。"""
    if step <= 0:
        raise ValueError("交易步长必须为正")
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def _number(value: Decimal) -> str:
    """把十进制写成最多六位小数的可读文本，用于审计说明。"""
    text = format(value.quantize(NUMBER_PLACES), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text not in {"", "-0"} else "0"


def _round_price(price: Decimal, tick: Decimal, side: Side) -> Decimal:
    """按价格步长取整：买入向上、卖出向下，取整方向对下单方不利。"""
    if tick <= 0:
        raise ValueError("价格步长必须为正")
    rounding = ROUND_CEILING if side is Side.BUY else ROUND_FLOOR
    return (price / tick).to_integral_value(rounding=rounding) * tick


def _quantities(positions: Sequence[Position]) -> dict[Product, Decimal]:
    """账户持仓按产品汇总；现货单位为 BTC，永续单位为合约张数。"""
    quantities = {product: ZERO for product in PRODUCT_ORDER}
    for position in positions:
        if position.product not in quantities:
            raise ValueError(f"未知产品：{position.product}")
        quantities[position.product] += position.quantity
    return quantities


def _products_requiring_data(decision: DecisionInput) -> set[Product]:
    """本次规划真正需要行情与规则的产品。

    只要求两类产品提供数据：当前有持仓的（用于平仓与估值），以及信号路由里
    权重非零的腿（用于开仓）。单永续路由（spot_weight=0）不再要求伪造现货
    行情或规则；现货腿权重为 0 时，缺少现货数据不构成整轮阻塞。
    """
    required = {
        position.product
        for position in decision.account.positions
        if position.quantity != 0
    }
    signal = decision.signal
    if signal is None or signal.direction is Direction.FLAT:
        return required
    # 即使信号尚未可用，也要报告路由产品的行情时点问题；规划器随后仍会拒绝该信号。
    allocation = next(
        (row for row in decision.config.allocations if row.purpose == signal.purpose),
        None,
    )
    if allocation is not None:
        if allocation.spot_weight != 0:
            required.add(Product.SPOT)
        if allocation.perp_weight != 0:
            required.add(Product.PERP)
    return required


def _blocking_reasons(
    decision: DecisionInput,
    markets: dict[Product, MarketSnapshot | None],
    instruments: dict[Product, InstrumentSpec | None],
    *,
    leverage_ceiling: int | None = None,
) -> list[str]:
    """整轮规划都无法进行时的原因：数据缺失、配置非法、账户不可用。"""
    config = decision.config
    account = decision.account
    ceiling = resolve_leverage_ceiling(leverage_ceiling)
    reasons: list[str] = []

    if config.order_ttl_seconds <= 0:
        reasons.append("订单有效期配置非正")
    if config.fixed_risk_fraction <= 0 or config.fixed_risk_fraction > 1:
        reasons.append("固定风险比例必须落在 (0, 1] 区间")
    if config.fee_rate < 0 or config.slippage_fraction < 0:
        reasons.append("费率与滑点不能为负")
    if not MIN_PERP_LEVERAGE <= config.configured_perp_leverage <= ceiling:
        reasons.append(
            f"永续杠杆必须在 {MIN_PERP_LEVERAGE}–{ceiling} 倍之间"
        )
    if account.mode is Mode.HALT:
        reasons.append("账户处于停机模式，不生成新目标")
    if not account.reconciled or account.reconciliation_differences:
        reasons.append("账户对账异常，停止规划")
    if account.available_at > decision.decision_at:
        reasons.append("账户快照在决策时点尚不可用")
    if account.event_at > decision.decision_at:
        reasons.append("账户快照事件时间晚于决策时点")
    if account.equity <= 0:
        reasons.append("账户净值非正，无法计算固定风险预算")

    required = _products_requiring_data(decision)
    for product in PRODUCT_ORDER:
        if product not in required:
            continue
        instrument = instruments[product]
        if instrument is None:
            reasons.append(f"缺少 {product.value} 的合约规则")
        else:
            if instrument.quantity_step <= 0:
                reasons.append(f"{product.value} 的交易步长非正")
            if instrument.price_tick <= 0:
                reasons.append(f"{product.value} 的价格步长非正")
        market = markets[product]
        if market is None:
            if _has_future_market(decision.markets, product, decision.decision_at):
                reasons.append(f"{product.value} 只有未来行情，决策时点不可用")
            else:
                reasons.append(f"缺少 {product.value} 的可用行情")
            continue
        if not market.tradable:
            reasons.append(f"{product.value} 行情不可交易")
        if market.quality != VERIFIED_QUALITY:
            reasons.append(f"{product.value} 行情质量异常：{market.quality}")
        if market.reason is not None:
            reasons.append(f"{product.value} 行情受限：{market.reason}")
        age_seconds = (decision.decision_at - market.event_at).total_seconds()
        if age_seconds > config.max_market_age_seconds:
            reasons.append(f"{product.value} 行情已过时 {age_seconds:.0f} 秒")
    return reasons


def _planned_orders(
    decision: DecisionInput,
    markets: dict[Product, MarketSnapshot | None],
    instruments: dict[Product, InstrumentSpec],
    prices: dict[Product, Decimal | None],
    current: dict[Product, Decimal],
) -> tuple[dict[Product, Decimal], tuple[OrderIntent, ...], list[str]]:
    """根据信号决定维持、平仓或开仓，并返回目标数量、订单意图与说明。"""
    signal = decision.signal
    if signal is None:
        return dict(current), (), ["规划降级：缺少可用信号，维持当前仓位"]
    if (
        signal.event_at > decision.decision_at
        or signal.available_at > decision.decision_at
    ):
        return dict(current), (), ["规划降级：信号在决策时点尚不可用，维持当前仓位"]
    if signal.expires_at <= decision.decision_at:
        return dict(current), (), ["规划降级：信号已过期，维持当前仓位"]

    if signal.direction is Direction.FLAT:
        target, intents, reasons = _flatten(decision, markets, current)
        return target, intents, reasons

    if decision.account.mode in (Mode.RECOVERY, Mode.REDUCE_ONLY):
        return dict(current), (), ["规划降级：限制工况只允许减仓，不新增方向仓位"]

    return _open_positions(decision, signal, markets, instruments, prices, current)


def _flatten(
    decision: DecisionInput,
    markets: dict[Product, MarketSnapshot | None],
    current: dict[Product, Decimal],
) -> tuple[dict[Product, Decimal], tuple[OrderIntent, ...], list[str]]:
    """平仓目标：按交易步长把两条腿尽量归零，取整留下的零头保留为残余仓位。"""
    reasons: list[str] = []
    target = dict(current)
    for product in PRODUCT_ORDER:
        if current[product] == 0:
            continue
        instrument = _instrument_of(decision, product)
        if instrument is None:
            return (
                dict(current),
                (),
                [f"规划降级：缺少 {product.value} 的合约规则，无法平仓"],
            )
        closeable = _round_down(abs(current[product]), instrument.quantity_step)
        residual = abs(current[product]) - closeable
        if residual > 0:
            reasons.append(
                f"规划降级：{product.value} 有 {residual} 无法按步长平掉，保留为残余仓位"
            )
        target[product] = residual if current[product] > 0 else -residual
    intents = _order_intents(decision, markets, current, target)
    return target, intents, reasons


def _instrument_of(decision: DecisionInput, product: Product) -> InstrumentSpec | None:
    return _latest_instrument(decision.instruments, product, decision.decision_at)


def _open_positions(
    decision: DecisionInput,
    signal: StrategySignal,
    markets: dict[Product, MarketSnapshot | None],
    instruments: dict[Product, InstrumentSpec],
    prices: dict[Product, Decimal | None],
    current: dict[Product, Decimal],
) -> tuple[dict[Product, Decimal], tuple[OrderIntent, ...], list[str]]:
    """按固定风险与显式产品路由开仓；负 perp_weight 表示多头方向的永续对冲腿。"""
    config = decision.config
    allocation = next(
        (row for row in config.allocations if row.purpose == signal.purpose), None
    )
    if allocation is None:
        return (
            dict(current),
            (),
            [f"规划降级：缺少用途 {signal.purpose} 的显式产品路由"],
        )
    weights = {
        Product.SPOT: allocation.spot_weight,
        Product.PERP: allocation.perp_weight,
    }
    if weights[Product.SPOT] < 0:
        return dict(current), (), ["规划降级：现货腿不能做空，spot_weight 不能为负"]
    if abs(weights[Product.SPOT]) + abs(weights[Product.PERP]) > ONE:
        return dict(current), (), ["规划降级：产品配比绝对值之和超过 1，超出风险预算"]
    hedging = weights[Product.PERP] < 0
    if hedging and (
        signal.direction is not Direction.LONG or weights[Product.SPOT] <= 0
    ):
        return (
            dict(current),
            (),
            ["规划降级：负 perp_weight 只表示多头现货对冲的空头永续腿"],
        )
    if signal.direction is Direction.SHORT and weights[Product.SPOT] > 0:
        return dict(current), (), ["规划降级：空头信号无法使用现货腿，产品路由不可解"]

    spot_entry = _entry_price(signal, markets)
    if spot_entry is None or spot_entry <= 0:
        return dict(current), (), ["规划降级：缺少入场价格，无法计算固定风险仓位"]
    if signal.stop_price is None:
        return dict(current), (), ["规划降级：止损缺失，无法计算固定风险仓位"]
    if hedging:
        if signal.perp_entry_price is None or signal.perp_stop_price is None:
            return (
                dict(current),
                (),
                [
                    "规划降级：对冲腿缺少 perp_entry_price 或 perp_stop_price，"
                    "无法确定逐腿风险"
                ],
            )
        perp_entry = signal.perp_entry_price
        perp_stop = signal.perp_stop_price
    else:
        perp_entry = spot_entry
        perp_stop = signal.stop_price
    perp_short = hedging or signal.direction is Direction.SHORT
    if signal.direction is Direction.LONG and signal.stop_price >= spot_entry:
        return (
            dict(current),
            (),
            ["规划降级：止损方向与多头信号不一致，止损价必须低于入场价"],
        )
    if signal.direction is Direction.SHORT and signal.stop_price <= spot_entry:
        return (
            dict(current),
            (),
            ["规划降级：止损方向与空头信号不一致，止损价必须高于入场价"],
        )
    if perp_short and perp_stop <= perp_entry:
        return (
            dict(current),
            (),
            ["规划降级：永续腿止损方向不一致，空头止损必须高于入场价"],
        )
    if not perp_short and perp_stop >= perp_entry:
        return (
            dict(current),
            (),
            ["规划降级：永续腿止损方向不一致，多头止损必须低于入场价"],
        )

    budget = decision.account.equity * config.fixed_risk_fraction
    if budget <= 0:
        return dict(current), (), ["规划降级：风险预算非正，无法计算固定风险仓位"]
    cost_rate = config.fee_rate + config.slippage_fraction
    # 两条腿各用自己的入场到止损距离计算风险，权重绝对值是风险预算的分配比例。
    spot_risk_per_btc = abs(spot_entry - signal.stop_price) + spot_entry * cost_rate
    perp_risk_per_btc = abs(perp_entry - perp_stop) + perp_entry * cost_rate
    desired = {product: ZERO for product in PRODUCT_ORDER}
    if weights[Product.SPOT] > 0:
        if spot_risk_per_btc <= 0:
            return dict(current), (), ["规划降级：止损距离为零，无法计算固定风险仓位"]
        desired[Product.SPOT] = budget * weights[Product.SPOT] / spot_risk_per_btc
    if weights[Product.PERP] != 0:
        if perp_risk_per_btc <= 0:
            return (
                dict(current),
                (),
                ["规划降级：永续腿止损距离为零，无法计算固定风险仓位"],
            )
        sign = -ONE if perp_short else ONE
        desired[Product.PERP] = (
            sign * budget * abs(weights[Product.PERP]) / perp_risk_per_btc
        )

    reasons: list[str] = []
    perp_multiplier = instruments[Product.PERP].contract_multiplier
    capacity = _capacity_limits(decision, markets, instruments, prices, desired)
    # 已有同方向持仓不需要再占用现金或保证金，只有新增部分受容量约束。
    offsets = {
        product: _existing_offset(
            current[product], desired[product], _multiplier(product, perp_multiplier)
        )
        for product in PRODUCT_ORDER
    }
    scale = ONE
    for product in PRODUCT_ORDER:
        increment = abs(desired[product]) - offsets[product]
        if increment <= 0:
            continue
        limit = capacity[product]
        if limit <= 0:
            scale = ZERO
            reasons.append(
                f"规划降级：{product.value} 没有可用于新增的容量（现金、抵押品或流动性不足）"
            )
        else:
            scale = min(scale, limit / increment)
    scale = max(ZERO, min(ONE, scale))
    if ZERO < scale < ONE:
        reasons.append(
            f"规划降级：现金、抵押品或流动性受限，新增仓位等比缩小到 {_number(scale)}"
        )

    target = dict(current)
    for product in PRODUCT_ORDER:
        if desired[product] == 0:
            continue
        instrument = instruments[product]
        market = markets[product]
        multiplier = _multiplier(product, perp_multiplier)
        offset = offsets[product]
        increment = abs(desired[product]) - offset
        effective_btc = offset + scale * increment
        if effective_btc <= 0:
            continue
        quantity = _round_down(effective_btc / multiplier, instrument.quantity_step)
        if quantity <= 0:
            reasons.append(f"规划降级：{product.value} 取整后低于交易步长，未生成该腿")
            continue
        side = Side.BUY if desired[product] > 0 else Side.SELL
        price = _execution_price(market, side)
        if price is None or price <= 0:
            reasons.append(f"规划降级：{product.value} 缺少可成交报价，未生成该腿")
            continue
        if quantity * instrument.contract_multiplier * price < instrument.min_notional:
            reasons.append(f"规划降级：{product.value} 低于最小订单金额，未生成该腿")
            continue
        target[product] = quantity if desired[product] > 0 else -quantity

    intents = _order_intents(decision, markets, current, target)
    if not intents:
        reasons.append("规划降级：取整后没有可执行订单，维持当前仓位")
    return target, intents, reasons


def _entry_price(
    signal: StrategySignal, markets: dict[Product, MarketSnapshot | None]
) -> Decimal | None:
    """入场价：信号给出则用信号价，否则用可成交报价（多头看现货、空头看永续，缺失时互相替补）。"""
    if signal.entry_price is not None:
        return signal.entry_price
    side = Side.BUY if signal.direction is Direction.LONG else Side.SELL
    primary = Product.SPOT if signal.direction is Direction.LONG else Product.PERP
    secondary = Product.PERP if primary is Product.SPOT else Product.SPOT
    for product in (primary, secondary):
        price = _execution_price(markets[product], side)
        if price is not None:
            return price
    return None


def _capacity_limits(
    decision: DecisionInput,
    markets: dict[Product, MarketSnapshot | None],
    instruments: dict[Product, InstrumentSpec],
    prices: dict[Product, Decimal | None],
    desired: dict[Product, Decimal],
) -> dict[Product, Decimal]:
    """每腿还能新增多少 BTC（不含已有同向持仓）的容量上限。

    资金来源与档位都取保守边界：买入价取卖一与标记价的较高者，杠杆取配置与合约档位
    上限的较小者，维持保证金与缓冲取较大者，基差压力用配置上限。已有同方向持仓的
    资金与保证金已经反映在账户现金与可用抵押品里，因此这里只约束新增部分。
    """
    config = decision.config
    account = decision.account
    cost_rate = config.fee_rate + config.slippage_fraction
    limits: dict[Product, Decimal] = {}
    for product in PRODUCT_ORDER:
        market = markets[product]
        instrument = instruments[product]
        if market is None or market.liquidity is None or instrument is None:
            limits[product] = ZERO
            continue
        limits[product] = (
            market.liquidity
            * config.max_liquidity_fraction
            * instrument.contract_multiplier
        )

    spot_price = _conservative_price(markets[Product.SPOT], prices[Product.SPOT])
    if spot_price is None or spot_price <= 0:
        limits[Product.SPOT] = ZERO
    else:
        limits[Product.SPOT] = min(
            limits[Product.SPOT],
            max(ZERO, account.cash / (spot_price * (ONE + cost_rate))),
        )

    instrument = instruments[Product.PERP]
    perp_price = _conservative_price(markets[Product.PERP], prices[Product.PERP])
    leverage = config.configured_perp_leverage
    if perp_price is None or perp_price <= 0 or leverage <= 0 or instrument is None:
        limits[Product.PERP] = ZERO
    else:
        notional = abs(desired[Product.PERP]) * perp_price
        tier = _tier_for(instrument, notional)
        if tier is not None:
            effective_leverage = min(leverage, tier.max_leverage)
            maintenance = tier.maintenance_rate
        else:
            effective_leverage = min(leverage, _weakest_tier_leverage(instrument))
            maintenance = ZERO
        buffer_rate = max(config.margin_buffer_fraction, maintenance)
        margin_rate = (
            ONE / max(ONE, Decimal(effective_leverage))
            + buffer_rate
            + config.max_basis_stress_fraction
        )
        available = _available_collateral(account)
        limits[Product.PERP] = min(
            limits[Product.PERP], max(ZERO, available / (perp_price * margin_rate))
        )
    return limits


def _multiplier(product: Product, perp_multiplier: Decimal) -> Decimal:
    """把产品数量换算成 BTC 的乘数：现货为 1，永续用合约乘数。"""
    return perp_multiplier if product is Product.PERP else ONE


def _conservative_price(
    market: MarketSnapshot | None, reference: Decimal | None
) -> Decimal | None:
    """资金与保证金用保守价格：取标记价与买卖报价中的较高者。"""
    candidates = [price for price in (reference,) if price is not None and price > 0]
    if market is not None:
        candidates.extend(
            quote
            for quote in (market.bid, market.ask)
            if quote is not None and quote > 0
        )
    if not candidates:
        return None
    return max(candidates)


def _existing_offset(
    current_quantity: Decimal, desired_btc: Decimal, multiplier: Decimal
) -> Decimal:
    """同方向已有持仓折算成 BTC，可抵扣本次新增的资金与保证金需求。"""
    current_btc = current_quantity * multiplier
    if desired_btc > 0 and current_btc > 0:
        return min(current_btc, desired_btc)
    if desired_btc < 0 and current_btc < 0:
        return min(-current_btc, -desired_btc)
    return ZERO


def _tier_for(instrument: InstrumentSpec, notional: Decimal) -> MarginTier | None:
    """按名义金额匹配最小覆盖档位；没有档位数据时返回 None。"""
    for tier in sorted(instrument.margin_tiers, key=lambda row: row.max_notional):
        if notional <= tier.max_notional:
            return tier
    return None


def _weakest_tier_leverage(instrument: InstrumentSpec) -> int:
    """没有匹配档位时取所有档位里最低的杠杆上限，作为保守边界。"""
    if not instrument.margin_tiers:
        return MIN_PERP_LEVERAGE
    return min(tier.max_leverage for tier in instrument.margin_tiers)


def _available_collateral(account: AccountSnapshot) -> Decimal:
    """永续独立抵押品的可用额度，取账面抵押品与可用保证金中较小者。"""
    free = account.collateral - account.used_margin
    return max(ZERO, min(free, account.available_margin))


def _order_intents(
    decision: DecisionInput,
    markets: dict[Product, MarketSnapshot | None],
    current: dict[Product, Decimal],
    target: dict[Product, Decimal],
) -> tuple[OrderIntent, ...]:
    """把目标与当前仓位的差额翻译成订单意图；方向翻转时先平后开。"""
    expires_at = decision.decision_at + timedelta(
        seconds=decision.config.order_ttl_seconds
    )
    if decision.signal is not None and decision.signal.expires_at < expires_at:
        expires_at = decision.signal.expires_at
    intents: list[OrderIntent] = []
    for product in PRODUCT_ORDER:
        delta = target[product] - current[product]
        if delta == 0:
            continue
        market = markets[product]
        instrument = _instrument_of(decision, product)
        if instrument is None or market is None:
            continue
        if current[product] * target[product] < 0:
            # 方向翻转：先以只减仓订单平掉旧仓位，再开新仓，便于风控逐段复算。
            intents.append(
                _intent(
                    decision,
                    product,
                    Side.SELL if current[product] > 0 else Side.BUY,
                    abs(current[product]),
                    reduce_only=True,
                    market=market,
                    instrument=instrument,
                    expires_at=expires_at,
                    index=len(intents),
                )
            )
            intents.append(
                _intent(
                    decision,
                    product,
                    Side.BUY if target[product] > 0 else Side.SELL,
                    abs(target[product]),
                    reduce_only=False,
                    market=market,
                    instrument=instrument,
                    expires_at=expires_at,
                    index=len(intents),
                )
            )
            continue
        intents.append(
            _intent(
                decision,
                product,
                Side.BUY if delta > 0 else Side.SELL,
                abs(delta),
                reduce_only=abs(target[product]) < abs(current[product]),
                market=market,
                instrument=instrument,
                expires_at=expires_at,
                index=len(intents),
            )
        )
    return tuple(intents)


def _intent(
    decision: DecisionInput,
    product: Product,
    side: Side,
    quantity: Decimal,
    *,
    reduce_only: bool,
    market: MarketSnapshot,
    instrument: InstrumentSpec,
    expires_at: datetime,
    index: int,
) -> OrderIntent:
    price = _execution_price(market, side)
    if price is None or price <= 0:
        price = instrument.price_tick
    return OrderIntent(
        decision_id=_decision_id(decision),
        order_intent_id=f"{_decision_id(decision)}:{product.value}:{side.value}:{index}",
        product=product,
        side=side,
        quantity=quantity,
        limit_price=_round_price(price, instrument.price_tick, side),
        reduce_only=reduce_only,
        created_at=decision.decision_at,
        expires_at=expires_at,
    )


def _positions(
    target_quantities: dict[Product, Decimal],
    intents: Sequence[OrderIntent],
) -> tuple[Position, ...]:
    """目标持仓：数量为现货 BTC 或永续张数，均价取本次开仓订单的限价。"""
    opening_price = {
        intent.product: intent.limit_price
        for intent in intents
        if not intent.reduce_only and intent.limit_price > 0
    }
    return tuple(
        Position(
            product=product,
            quantity=target_quantities[product],
            average_entry=opening_price.get(product, ZERO),
        )
        for product in PRODUCT_ORDER
    )


def _exposure_fractions(
    quantities: dict[Product, Decimal],
    prices: dict[Product, Decimal | None],
    perp_multiplier: Decimal,
    equity: Decimal,
) -> tuple[Decimal | None, Decimal | None]:
    """总敞口 = 两腿名义金额绝对值之和 ÷ 净值；净敞口取净名义金额的绝对值 ÷ 净值。"""
    spot_price = prices[Product.SPOT]
    perp_price = prices[Product.PERP]
    if equity <= 0 or spot_price is None or perp_price is None:
        return (None, None)
    spot_notional = quantities[Product.SPOT] * spot_price
    perp_notional = quantities[Product.PERP] * perp_multiplier * perp_price
    gross = (abs(spot_notional) + abs(perp_notional)) / equity
    net = abs(spot_notional + perp_notional) / equity
    return (gross, net)
