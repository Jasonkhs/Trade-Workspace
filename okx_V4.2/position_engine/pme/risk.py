"""独立风控审批。

单意图 validate 是公开的逐单入口；validate_batch 把一个决策下的整组订单绑定在一起原子校验：
整组最坏路径越界时，组内放大组合风险的意图一起拒绝，纯减仓订单不受牵连。

最坏路径的构造方式：
- 买量与卖量分开枚举，同一产品上方向相反的挂单不会互相抵消（各自可能先成交）；
- 每条腿的买、卖各取 0、1/2、1 的成交比例，覆盖部分成交与单腿先成交；
- 仍然有效的挂单（含待撤）按可能成交计入；
- 现货现金只按已成交的买入计算，不得使用尚未成交的卖出预期收入；
- 保证金档位用整组最坏名义金额匹配，杠杆再与所在档位上限比较；
- 止损风险按最坏成交后的持仓相对当前持仓的增量计算，不重复叠加已经平掉的腿。

逐单提交的回放也受整组约束保护：单意图 validate 会把目标组合里尚未成交的计划差额
当作兄弟订单一起复算（目标与订单不一致时不推断，避免凭空造单）。

基差压力用有效风险快照的实际值重算；快照值高于配置上限时直接拒绝，不按上限悄悄低估。
显式对冲路由（多头现货 + 空头永续）按每条腿自己的入场/止损独立复算风险预算，
仍用最坏路径与贡献判定拒绝不安全组，包括只成交对冲腿而放大净敞口的情形。

杠杆上限默认按 1–30 倍区间校验；调用方传入 leverage_ceiling 时改用该上限，供只受交易所
逐仓档位约束的 Demo 路径使用（不额外叠加 30 倍限制）。两种模式都仍受实际保证金档位约束。
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from .contracts import (
    ZERO,
    AccountSnapshot,
    DecisionInput,
    Direction,
    InstrumentSpec,
    MarketSnapshot,
    Mode,
    OrderIntent,
    Product,
    RiskDecision,
    Side,
    StrategySignal,
    TargetPortfolio,
    Verdict,
    require_utc,
)

from .risk_scenarios import (
    _Context,
    _Leg,
    _WorstCase,
    _margin_requirement,
    _tier_for,
    _worst_case,
)

MIN_PERP_LEVERAGE = 1
MAX_PERP_LEVERAGE = 30
RISK_RULE_VERSION = "pme-risk-1"
VERIFIED_QUALITY = "verified"
ONE = Decimal(1)
PRODUCT_ORDER = (Product.SPOT, Product.PERP)
NUMBER_PLACES = Decimal("0.000001")


def validate(
    target: TargetPortfolio,
    intent: OrderIntent,
    decision: DecisionInput,
    *,
    leverage_ceiling: int | None = None,
) -> RiskDecision:
    """逐单风控入口：把这一笔、同组计划差额与现有挂单合并后复算最坏路径。"""
    return _evaluate_group(
        target, (intent,), decision, planned=True, leverage_ceiling=leverage_ceiling
    )[0]


def validate_batch(
    target: TargetPortfolio,
    intents: Sequence[OrderIntent],
    snapshots: DecisionInput | Sequence[DecisionInput],
    *,
    leverage_ceiling: int | None = None,
) -> tuple[RiskDecision, ...]:
    """整组原子校验：绑定同一份决策输入，返回顺序与传入订单一致。"""
    orders = tuple(intents)
    if not orders:
        return ()
    decisions = _batch_inputs(orders, snapshots)
    if len({item.fingerprint for item in decisions}) != 1:
        raise ValueError("同一批订单必须绑定同一份决策输入")
    return _evaluate_group(
        target, orders, decisions[0], leverage_ceiling=leverage_ceiling
    )


def resolve_leverage_ceiling(leverage_ceiling: int | None) -> int:
    """杠杆上限：缺省 30 倍；显式传入时必须是正整数，用于仅受交易所档位约束的模式。"""
    if leverage_ceiling is None:
        return MAX_PERP_LEVERAGE
    if isinstance(leverage_ceiling, bool) or not isinstance(leverage_ceiling, int):
        raise ValueError("杠杆上限必须是整数")
    if leverage_ceiling < MIN_PERP_LEVERAGE:
        raise ValueError(f"杠杆上限至少为 {MIN_PERP_LEVERAGE}")
    return leverage_ceiling


def _batch_inputs(
    intents: Sequence[OrderIntent], snapshots: DecisionInput | Sequence[DecisionInput]
) -> tuple[DecisionInput, ...]:
    if isinstance(snapshots, DecisionInput):
        return tuple(snapshots for _ in intents)
    provided = tuple(snapshots)
    if len(provided) != len(intents):
        raise ValueError("批量校验的决策快照数量与订单数量不一致")
    return provided


def _evaluate_group(
    target: TargetPortfolio,
    intents: Sequence[OrderIntent],
    decision: DecisionInput,
    *,
    planned: bool = False,
    leverage_ceiling: int | None = None,
) -> tuple[RiskDecision, ...]:
    context = _context(target, decision)
    legs = [_leg(intent) for intent in intents]
    if planned and len(intents) == 1:
        legs.extend(_planned_legs(context, intents[0]))
    baselines = _baselines(context, legs)
    shared_verdict, shared_reasons = _shared_findings(context, legs, baselines)
    order_findings = [
        _order_reasons(context, intent, baselines[index], leverage_ceiling)
        for index, intent in enumerate(intents)
    ]
    worst: _WorstCase | None = None
    group_reasons: list[str] = []
    contributors = [True] * len(intents)
    if shared_verdict is Verdict.ALLOW:
        worst = _worst_case(context, legs)
        group_reasons = _group_reasons(context, worst, leverage_ceiling)
        if group_reasons and worst is not None:
            contributors = [
                _contributes(context, legs, index, worst)
                for index in range(len(intents))
            ]

    results: list[RiskDecision] = []
    for index, (intent, reasons) in enumerate(
        zip(intents, order_findings, strict=True)
    ):
        findings = list(shared_reasons) + reasons
        verdict = shared_verdict
        if findings and verdict is Verdict.ALLOW:
            verdict = Verdict.REJECT
        if verdict is Verdict.ALLOW and group_reasons:
            if contributors[index]:
                verdict = Verdict.REJECT
                findings.extend(group_reasons)
            else:
                findings.append(
                    "同组其他订单越界被拒；本笔没有放大组合风险，仍按单笔规则放行"
                )
        if verdict is Verdict.ALLOW and worst is not None:
            findings.append(_approval_summary(context, worst))
        results.append(_decision(context, intent, verdict, findings))
    return tuple(results)


def _leg(intent: OrderIntent) -> _Leg:
    signed = intent.quantity if intent.side is Side.BUY else -intent.quantity
    return _Leg(product=intent.product, quantity=signed, price=intent.limit_price)


def _planned_legs(context: _Context, intent: OrderIntent) -> list[_Leg]:
    """把目标组合里除本笔之外的计划差额当作可能成交的兄弟订单。

    只有当目标和这一笔订单一致（差额等于本笔方向与数量）时才推断，否则不凭空造单。
    """
    target_quantities = _quantities(context.target.target_positions)
    planned_for_product = (
        target_quantities[intent.product] - context.quantities[intent.product]
    )
    signed_intent = intent.quantity if intent.side is Side.BUY else -intent.quantity
    if planned_for_product != signed_intent:
        return []
    legs: list[_Leg] = []
    for product in PRODUCT_ORDER:
        planned = target_quantities[product] - context.quantities[product]
        if product is intent.product:
            planned -= signed_intent
        if planned == 0:
            continue
        price = context.prices[product]
        legs.append(
            _Leg(
                product=product,
                quantity=planned,
                price=price if price is not None else ZERO,
            )
        )
    return legs


def _baselines(context: _Context, legs: Sequence[_Leg]) -> list[dict[Product, Decimal]]:
    """按传入顺序模拟每一笔成交前的持仓，作为逐单判断的基线。"""
    running = dict(context.quantities)
    baselines: list[dict[Product, Decimal]] = []
    for leg in legs:
        baselines.append(dict(running))
        running[leg.product] += leg.quantity
    return baselines


def _increases(baseline: dict[Product, Decimal], leg: _Leg) -> bool:
    """按成交前持仓判断这一笔是否放大持仓绝对值。"""
    position = baseline[leg.product]
    return abs(position + leg.quantity) > abs(position)


def _group_increases(
    legs: Sequence[_Leg], baselines: Sequence[dict[Product, Decimal]]
) -> bool:
    """整组里是否有任何一笔按顺序成交时会放大持仓绝对值。"""
    return any(
        _increases(baseline, leg) for leg, baseline in zip(legs, baselines, strict=True)
    )


def _touched_products(context: _Context, legs: Sequence[_Leg]) -> tuple[Product, ...]:
    """本次审批实际涉及的产品：持仓、目标、订单或挂单。"""
    touched = {product for product in PRODUCT_ORDER if context.quantities[product] != 0}
    for position in context.target.target_positions:
        if position.quantity != 0:
            touched.add(position.product)
    for leg in legs:
        touched.add(leg.product)
    for pending in context.decision.account.pending_orders:
        touched.add(pending.product)
    return tuple(product for product in PRODUCT_ORDER if product in touched)


def _context(target: TargetPortfolio, decision: DecisionInput) -> _Context:
    require_utc(decision.decision_at)
    at = decision.decision_at
    markets = {
        product: _latest_market(decision.markets, product, at)
        for product in PRODUCT_ORDER
    }
    instruments = {
        product: _latest_instrument(decision.instruments, product, at)
        for product in PRODUCT_ORDER
    }
    prices = {product: _reference_price(markets[product]) for product in PRODUCT_ORDER}
    quantities = _quantities(decision.account.positions)
    signal = _usable_signal(decision)
    cost_rate = decision.config.fee_rate + decision.config.slippage_fraction
    hedge = _hedge_route(decision, signal)
    spot_entry = _entry_price(signal, markets) if signal is not None else None
    spot_stop = signal.stop_price if signal is not None else None
    if hedge and signal is not None:
        perp_entry = signal.perp_entry_price
        perp_stop = signal.perp_stop_price
    else:
        perp_entry = spot_entry
        perp_stop = spot_stop
    spot_risk_per_btc = _risk_per_btc(spot_entry, spot_stop, cost_rate)
    perp_risk_per_btc = _risk_per_btc(perp_entry, perp_stop, cost_rate)
    perp_instrument = instruments[Product.PERP]
    perp_multiplier = (
        perp_instrument.contract_multiplier if perp_instrument is not None else ONE
    )
    if decision.account.equity > 0:
        risk_budget = decision.account.equity * decision.config.fixed_risk_fraction
    else:
        risk_budget = ZERO
    cash_price = _execution_price(markets[Product.SPOT], Side.BUY)
    if cash_price is None:
        cash_price = prices[Product.SPOT] if prices[Product.SPOT] is not None else ZERO
    return _Context(
        target=target,
        decision=decision,
        instruments=instruments,
        markets=markets,
        prices=prices,
        quantities=quantities,
        signal=signal,
        hedge=hedge,
        spot_entry=spot_entry,
        spot_risk_per_btc=spot_risk_per_btc,
        perp_risk_per_btc=perp_risk_per_btc,
        risk_budget=risk_budget,
        cost_rate=cost_rate,
        cash_price=cash_price,
        available_collateral=_available_collateral(decision.account),
        basis_stress=_basis_stress(decision),
        perp_multiplier=perp_multiplier,
    )


def _shared_findings(
    context: _Context,
    legs: Sequence[_Leg],
    baselines: Sequence[dict[Product, Decimal]],
) -> tuple[Verdict, list[str]]:
    """绑定、账户状态、行情质量与目标预检；这些结论对整组订单一致。"""
    decision = context.decision
    account = decision.account
    target = context.target
    config = decision.config
    reasons: list[str] = []

    if account.mode is Mode.HALT:
        return Verdict.HALT, ["账户处于停机模式，禁止一切订单"]
    if target.decision_at != decision.decision_at:
        reasons.append("目标决策时点与当前决策不一致，目标可能已过时")
    if target.input_fingerprint != decision.fingerprint:
        reasons.append("目标未绑定当前决策输入摘要")
    if target.config_version != config.config_version:
        reasons.append("目标配置版本与当前配置不一致")
    if target.mode != account.mode:
        reasons.append("目标记录的模式与账户当前模式不一致")
    if not account.reconciled or account.reconciliation_differences:
        reasons.append("账户对账异常，禁止下单")
    if account.available_at > decision.decision_at:
        reasons.append("账户快照在决策时点尚不可用")
    if account.event_at > decision.decision_at:
        reasons.append("账户快照事件时间晚于决策时点")
    if account.equity <= 0:
        reasons.append("账户净值非正，无法复算敞口")

    signal = decision.signal
    increases = _group_increases(legs, baselines)
    snapshot_stress = _snapshot_basis_stress(decision)
    if (
        increases
        and snapshot_stress is not None
        and snapshot_stress > config.max_basis_stress_fraction
    ):
        reasons.append(
            f"风险快照基差压力 {_number(snapshot_stress)} 超过配置上限 "
            f"{_number(config.max_basis_stress_fraction)}，拒绝放大风险"
        )
    if signal is not None and increases:
        if signal.available_at > decision.decision_at:
            reasons.append("信号在决策时点尚不可用")
        if signal.event_at > decision.decision_at:
            reasons.append("信号事件时间晚于决策时点")
        if signal.expires_at <= decision.decision_at:
            reasons.append("信号已过期")

    for product in _touched_products(context, legs):
        instrument = context.instruments[product]
        if instrument is None:
            reasons.append(f"缺少 {product.value} 的合约规则")
        market = context.markets[product]
        if market is None:
            if _has_future_market(decision.markets, product, decision.decision_at):
                reasons.append(f"{product.value} 只有未来行情，决策时点不可用")
            else:
                reasons.append(f"缺少 {product.value} 的可用行情")
            continue
        # 行情缺陷只阻断放大风险的订单，避免把减仓/平仓也挡在门外。
        if not increases:
            continue
        if not market.tradable:
            reasons.append(f"{product.value} 行情不可交易")
        if market.quality != VERIFIED_QUALITY:
            reasons.append(f"{product.value} 行情质量异常：{market.quality}")
        age_seconds = (decision.decision_at - market.event_at).total_seconds()
        if age_seconds > config.max_market_age_seconds:
            reasons.append(f"{product.value} 行情已过时 {age_seconds:.0f} 秒")

    reasons.extend(_target_findings(context))
    return (Verdict.REJECT if reasons else Verdict.ALLOW), reasons


def _target_findings(context: _Context) -> list[str]:
    """目标预检：数量规则、现货非负、复算敞口与限额、独立抵押品和现金。"""
    target = context.target
    account = context.decision.account
    config = context.decision.config
    reasons: list[str] = []
    quantities = _quantities(target.target_positions)

    for product in PRODUCT_ORDER:
        instrument = context.instruments[product]
        if instrument is not None and not _is_multiple(
            quantities[product], instrument.quantity_step
        ):
            reasons.append(f"目标 {product.value} 数量未按交易步长取整")
    if quantities[Product.SPOT] < 0:
        reasons.append("现货目标数量不能为负")

    gross, net, directional, margin = _target_metrics(context, quantities)
    if gross is not None and net is not None and directional is not None:
        if gross > config.max_gross_exposure:
            reasons.append(
                f"目标总敞口 {_number(gross)} 超过上限 {_number(config.max_gross_exposure)}"
            )
        if net > config.max_abs_net_exposure:
            reasons.append(
                f"目标净敞口 {_number(net)} 超过上限 {_number(config.max_abs_net_exposure)}"
            )
        if directional > config.max_directional_btc:
            reasons.append(
                f"目标方向性持仓 {_number(directional)} BTC 超过上限 {_number(config.max_directional_btc)}"
            )
        if margin is not None and margin > context.available_collateral:
            reasons.append(
                f"目标保证金占用 {_number(margin)} 超过独立抵押品 {_number(context.available_collateral)}"
            )
    else:
        reasons.append("缺少估值价格，无法独立复算目标敞口")

    if (
        target.target_gross_exposure is not None
        and gross is not None
        and target.target_gross_exposure != gross
    ):
        reasons.append("目标总敞口字段与独立复算不一致")
    if (
        target.target_net_exposure is not None
        and net is not None
        and target.target_net_exposure != net
    ):
        reasons.append("目标净敞口字段与独立复算不一致")

    spot_increase = quantities[Product.SPOT] - context.quantities[Product.SPOT]
    if spot_increase > 0:
        need = spot_increase * context.cash_price * (ONE + context.cost_rate)
        if need > account.cash:
            reasons.append(
                f"目标现货买入需要 {_number(need)} USDT，超过现金 {_number(account.cash)}"
            )
    return reasons


def _target_metrics(
    context: _Context, quantities: dict[Product, Decimal]
) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    equity = context.decision.account.equity
    if equity <= 0:
        return (None, None, None, None)
    spot_price = context.prices[Product.SPOT]
    perp_price = context.prices[Product.PERP]
    spot_btc = quantities[Product.SPOT]
    perp_btc = quantities[Product.PERP] * context.perp_multiplier
    if (spot_btc != 0 and spot_price is None) or (perp_btc != 0 and perp_price is None):
        return (None, None, None, None)
    spot_notional = spot_btc * (spot_price if spot_price is not None else ZERO)
    perp_notional = perp_btc * (perp_price if perp_price is not None else ZERO)
    gross = (abs(spot_notional) + abs(perp_notional)) / equity
    net = abs(spot_notional + perp_notional) / equity
    directional = abs(spot_btc + perp_btc)
    margin = _margin_requirement(context, abs(perp_notional))
    return (gross, net, directional, margin)


def _order_reasons(
    context: _Context,
    intent: OrderIntent,
    baseline: dict[Product, Decimal],
    leverage_ceiling: int | None = None,
) -> list[str]:
    """逐单校验：绑定、取整、最小订单、方向、限制工况、流动性、止损与档位、现金、有效期。"""
    decision = context.decision
    account = decision.account
    config = decision.config
    reasons: list[str] = []
    if intent.decision_id != context.target.decision_id:
        reasons.append("订单决策 ID 与目标不一致")
    if intent.quantity <= 0:
        reasons.append("订单数量必须为正")
    if intent.limit_price <= 0:
        reasons.append("订单限价必须为正")
    instrument = context.instruments[intent.product]
    market = context.markets[intent.product]
    if instrument is None or market is None:
        reasons.append(f"{intent.product.value} 缺少合约规则或行情，无法审批")
        return reasons

    if not _is_multiple(intent.quantity, instrument.quantity_step):
        reasons.append("订单数量未按交易步长取整")
    if not _is_multiple(intent.limit_price, instrument.price_tick):
        reasons.append("订单限价未按价格步长取整")
    notional = intent.quantity * instrument.contract_multiplier * intent.limit_price
    if notional < instrument.min_notional:
        reasons.append(
            f"订单名义金额 {_number(notional)} 低于最小订单金额 {_number(instrument.min_notional)}"
        )
    if market.bid is not None and market.ask is not None and market.bid > market.ask:
        reasons.append("买一高于卖一，行情报价异常")

    position = baseline[intent.product]
    signed = intent.quantity if intent.side is Side.BUY else -intent.quantity
    after = position + signed
    if intent.product is Product.SPOT and after < 0:
        reasons.append("现货不能卖空")
    if intent.reduce_only and abs(after) > abs(position):
        reasons.append("只减仓订单不得放大持仓")
    increases = abs(after) > abs(position)
    if increases and account.mode in (Mode.RECOVERY, Mode.REDUCE_ONLY):
        reasons.append("限制工况只允许减仓")

    if market.liquidity is None:
        reasons.append("缺少流动性数据")
    else:
        liquidity_limit = market.liquidity * config.max_liquidity_fraction
        if intent.quantity > liquidity_limit:
            reasons.append(
                f"订单数量 {_number(intent.quantity)} 超过可用流动性 {_number(liquidity_limit)}"
            )

    mark = context.prices[intent.product]
    position_notional = (
        abs(after) * instrument.contract_multiplier * mark
        if mark is not None
        else notional
    )
    if increases:
        reasons.extend(_risk_increase_reasons(context, intent, instrument))
        if intent.product is Product.PERP:
            reasons.extend(
                _leverage_reasons(
                    context, instrument, position_notional, leverage_ceiling
                )
            )

    if intent.product is Product.SPOT and signed > 0:
        buy_price = _execution_price(market, Side.BUY)
        fill_price = buy_price if buy_price is not None else intent.limit_price
        need = signed * fill_price * (ONE + context.cost_rate)
        if need > account.cash:
            reasons.append(
                f"现货买入需要 {_number(need)} USDT，超过现金 {_number(account.cash)}"
            )

    if intent.expires_at <= decision.decision_at:
        reasons.append("订单在决策时点已过期")
    if _approval_expiry(context, intent) <= decision.decision_at:
        reasons.append("审批有效期已过")
    return reasons


def _risk_increase_reasons(
    context: _Context, intent: OrderIntent, instrument: InstrumentSpec
) -> list[str]:
    """新增风险敞口必须有可用信号、方向正确的止损和未超预算的固定风险仓位。

    两条腿各用自己的入场与止损：现货腿与普通主方向腿用 entry_price/stop_price，
    显式对冲的空头永续腿用 perp_entry_price/perp_stop_price，并按权重绝对值分配预算。
    """
    reasons: list[str] = []
    signal = context.signal
    if signal is None:
        raw = context.decision.signal
        if raw is None:
            return ["新增风险敞口需要可用信号，当前没有信号"]
        if (
            raw.available_at > context.decision.decision_at
            or raw.event_at > context.decision.decision_at
        ):
            return ["新增风险敞口需要的信号在决策时点尚不可用"]
        return ["新增风险敞口需要的信号已过期"]
    if signal.direction is Direction.FLAT:
        return ["平仓信号不应新增风险敞口"]
    allocation = next(
        (
            row
            for row in context.decision.config.allocations
            if row.purpose == signal.purpose
        ),
        None,
    )
    if allocation is None:
        return [f"缺少用途 {signal.purpose} 的产品路由"]

    if intent.product is Product.SPOT:
        weight = allocation.spot_weight
        if weight <= 0:
            return ["现货腿没有分配路由权重"]
        if signal.stop_price is None:
            return ["现货腿止损缺失，不能新增风险敞口"]
        if context.spot_entry is None:
            return ["缺少现货腿入场价格，无法核对止损方向"]
        if signal.stop_price >= context.spot_entry:
            return ["现货腿止损方向与多头信号不一致：止损必须低于入场价"]
        expected_side = Side.BUY
        risk_per_btc = context.spot_risk_per_btc
    else:
        weight = allocation.perp_weight
        if weight == 0:
            return ["永续腿没有分配路由权重"]
        if weight < 0:
            if not context.hedge:
                return ["负 perp_weight 只表示多头现货对冲的空头永续腿"]
            if signal.perp_entry_price is None or signal.perp_stop_price is None:
                return ["对冲腿缺少独立止损：需要 perp_entry_price 与 perp_stop_price"]
            if signal.perp_stop_price <= signal.perp_entry_price:
                return ["对冲腿止损方向不一致：空头止损必须高于入场价"]
            expected_side = Side.SELL
            risk_per_btc = context.perp_risk_per_btc
        else:
            expected_side = (
                Side.BUY if signal.direction is Direction.LONG else Side.SELL
            )
            if signal.stop_price is None:
                return ["止损缺失，不能新增风险敞口"]
            if context.spot_entry is None:
                return ["缺少永续腿入场价格，无法核对止损方向"]
            if (
                signal.direction is Direction.LONG
                and signal.stop_price >= context.spot_entry
            ):
                return ["止损方向与多头信号不一致：止损价必须低于入场价"]
            if (
                signal.direction is Direction.SHORT
                and signal.stop_price <= context.spot_entry
            ):
                return ["止损方向与空头信号不一致：止损价必须高于入场价"]
            risk_per_btc = context.perp_risk_per_btc

    if intent.side is not expected_side:
        return [
            f"订单方向与本腿允许的方向 {expected_side.value} 不一致"
            f"（信号方向 {signal.direction.value}）"
        ]
    if risk_per_btc is None or risk_per_btc <= 0:
        return [f"{intent.product.value} 止损距离为零，不能新增风险敞口"]
    allowed_btc = context.risk_budget * abs(weight) / risk_per_btc
    order_btc = intent.quantity * instrument.contract_multiplier
    if order_btc > allowed_btc:
        reasons.append(
            f"订单 {_number(order_btc)} BTC 超过固定风险上限 {_number(allowed_btc)} BTC"
        )
    return reasons


def _hedge_route(decision: DecisionInput, signal: StrategySignal | None) -> bool:
    """负 perp_weight 且现货权重为正的多头配置，永续腿是对冲空头。"""
    if signal is None or signal.direction is not Direction.LONG:
        return False
    allocation = next(
        (row for row in decision.config.allocations if row.purpose == signal.purpose),
        None,
    )
    if allocation is None:
        return False
    return allocation.perp_weight < 0 and allocation.spot_weight > 0


def _risk_per_btc(
    entry: Decimal | None, stop: Decimal | None, cost_rate: Decimal
) -> Decimal | None:
    """每 BTC 的最坏亏损：入场到止损距离加上按入场价计算的成本。"""
    if entry is None or stop is None or entry <= 0:
        return None
    distance = abs(entry - stop)
    if distance <= 0:
        return None
    return distance + entry * cost_rate


def _leverage_reasons(
    context: _Context,
    instrument: InstrumentSpec,
    position_notional: Decimal,
    leverage_ceiling: int | None = None,
) -> list[str]:
    """杠杆 1–上限倍（缺省 30），并受合约保证金档位约束。"""
    reasons: list[str] = []
    config = context.decision.config
    leverage = config.configured_perp_leverage
    ceiling = resolve_leverage_ceiling(leverage_ceiling)
    if not MIN_PERP_LEVERAGE <= leverage <= ceiling:
        reasons.append(
            _leverage_band_message(leverage, ceiling, leverage_ceiling is not None)
        )
    if config.margin_mode != instrument.margin_mode:
        reasons.append("配置的保证金模式与合约规则不一致")
    if not instrument.margin_tiers:
        reasons.append("缺少合约保证金档位，无法校验杠杆")
        return reasons
    tier = _tier_for(instrument, position_notional)
    if tier is None:
        reasons.append("持仓名义金额超出最高保证金档位")
    elif leverage > tier.max_leverage:
        reasons.append(f"杠杆 {leverage} 超过档位上限 {tier.max_leverage}")
    return reasons


def _leverage_band_message(leverage: int, ceiling: int, exchange_only: bool) -> str:
    if exchange_only:
        return (
            f"永续杠杆 {leverage} 超出 {MIN_PERP_LEVERAGE}–{ceiling} 倍"
            "交易所逐仓档位上限"
        )
    return f"永续杠杆 {leverage} 超出 {MIN_PERP_LEVERAGE}–{MAX_PERP_LEVERAGE} 倍区间"


def _group_reasons(
    context: _Context, worst: _WorstCase | None, leverage_ceiling: int | None = None
) -> list[str]:
    """整组最坏路径与限额的比较。越界时由 _contributes 判定哪些订单放大组合风险。"""
    if worst is None:
        return ["缺少估值价格，无法复算整组最坏路径"]
    config = context.decision.config
    instrument = context.instruments[Product.PERP]
    leverage = config.configured_perp_leverage
    ceiling = resolve_leverage_ceiling(leverage_ceiling)
    tier = _tier_for(instrument, worst.perp_notional)
    reasons: list[str] = []
    for name, value, limit in _breaches(context, worst):
        if name == "杠杆档位":
            max_leverage = tier.max_leverage if tier is not None else 0
            reasons.append(
                f"整组最坏永续名义金额 {_number(value)} 所在档位允许 {max_leverage} 倍，"
                f"低于配置的 {leverage} 倍"
            )
            continue
        reasons.append(_breach_message(name, value, limit))
    if worst.perp_notional > 0:
        if not MIN_PERP_LEVERAGE <= leverage <= ceiling:
            reasons.append(
                _leverage_band_message(leverage, ceiling, leverage_ceiling is not None)
            )
        if instrument is not None and config.margin_mode != instrument.margin_mode:
            reasons.append("配置的保证金模式与合约规则不一致")
        if instrument is not None and not instrument.margin_tiers:
            reasons.append("缺少合约保证金档位，无法校验整组杠杆")
    return reasons


def _breach_message(name: str, value: Decimal, limit: Decimal) -> str:
    templates = {
        "总敞口": "整组最坏总敞口 {value} 超过上限 {limit}",
        "净敞口": "整组最坏净敞口 {value} 超过上限 {limit}",
        "方向性持仓": "整组最坏方向性持仓 {value} BTC 超过上限 {limit}",
        "保证金占用": "整组最坏保证金占用 {value} 超过独立抵押品 {limit}",
        "现货现金": "整组最坏现货买入需要 {value} USDT，超过现金 {limit}",
        "止损风险": "整组最坏止损风险 {value} USDT 超过风险预算 {limit}",
        "永续名义金额": "整组最坏永续名义金额 {value} 超出最高保证金档位 {limit}",
    }
    return templates[name].format(value=_number(value), limit=_number(limit))


def _metrics(
    context: _Context, worst: _WorstCase
) -> dict[str, tuple[Decimal, Decimal]]:
    """最坏路径的指标及其限额；超过即视为越界。"""
    config = context.decision.config
    metrics = {
        "总敞口": (worst.gross_exposure, config.max_gross_exposure),
        "净敞口": (worst.net_exposure, config.max_abs_net_exposure),
        "方向性持仓": (worst.directional_btc, config.max_directional_btc),
        "保证金占用": (worst.margin_requirement, context.available_collateral),
        "现货现金": (worst.cash_need, context.decision.account.cash),
        "止损风险": (worst.stop_risk, context.risk_budget),
    }
    instrument = context.instruments[Product.PERP]
    if instrument is not None and instrument.margin_tiers:
        top_notional = max(tier.max_notional for tier in instrument.margin_tiers)
        metrics["永续名义金额"] = (worst.perp_notional, top_notional)
        tier = _tier_for(instrument, worst.perp_notional)
        leverage = config.configured_perp_leverage
        if tier is not None and leverage > tier.max_leverage:
            # 用名义金额参与越界判断，便于按键比较贡献。
            metrics["杠杆档位"] = (worst.perp_notional, ZERO)
    return metrics


def _breaches(
    context: _Context, worst: _WorstCase
) -> list[tuple[str, Decimal, Decimal]]:
    return [
        (name, value, limit)
        for name, (value, limit) in _metrics(context, worst).items()
        if value > limit
    ]


def _contributes(
    context: _Context, legs: Sequence[_Leg], index: int, worst: _WorstCase
) -> bool:
    """越界时判断这一笔是否放大组合风险：去掉它后至少一个越界指标变好才算。"""
    breaches = _breaches(context, worst)
    if not breaches:
        return False
    without_legs = tuple(leg for position, leg in enumerate(legs) if position != index)
    without = _worst_case(context, without_legs)
    if without is None:
        return True
    with_metrics = _metrics(context, worst)
    without_metrics = _metrics(context, without)
    for name, _, _ in breaches:
        if with_metrics[name][0] > without_metrics[name][0]:
            return True
    return False


def _decision(
    context: _Context, intent: OrderIntent, verdict: Verdict, findings: Sequence[str]
) -> RiskDecision:
    return RiskDecision(
        verdict=verdict,
        reasons=tuple(findings),
        decision_id=context.target.decision_id,
        order_intent_id=intent.order_intent_id,
        order_digest=intent.digest,
        snapshot_fingerprint=context.decision.fingerprint,
        config_version=context.decision.config.config_version,
        rule_versions=_rule_versions(context, intent),
        approved_at=context.decision.decision_at,
        expires_at=_approval_expiry(context, intent),
    )


def _rule_versions(context: _Context, intent: OrderIntent) -> tuple[str, ...]:
    """审批绑定的规则版本：风控规则、配置、合约规则、风险快照。"""
    versions = [RISK_RULE_VERSION, context.decision.config.config_version]
    instrument = context.instruments[intent.product]
    if instrument is not None:
        versions.append(instrument.rule_version)
    if (
        context.decision.risk is not None
        and _snapshot_basis_stress(context.decision) is not None
    ):
        versions.append(context.decision.risk.risk_version)
    return tuple(dict.fromkeys(versions))


def _approval_expiry(context: _Context, intent: OrderIntent) -> datetime:
    """审批有效期取订单、订单 TTL、风险快照与信号有效期的最小值。"""
    limits = [
        intent.expires_at,
        context.decision.decision_at
        + timedelta(seconds=context.decision.config.order_ttl_seconds),
    ]
    if (
        context.decision.risk is not None
        and _snapshot_basis_stress(context.decision) is not None
    ):
        limits.append(context.decision.risk.expires_at)
    instrument = context.instruments[intent.product]
    if instrument is not None and instrument.expires_at is not None:
        limits.append(instrument.expires_at)
    if context.signal is not None:
        limits.append(context.signal.expires_at)
    return min(limits)


def _approval_summary(context: _Context, worst: _WorstCase) -> str:
    config = context.decision.config
    return (
        "复算通过：最坏总敞口 "
        f"{_number(worst.gross_exposure)} ≤ {_number(config.max_gross_exposure)}，"
        f"净敞口 {_number(worst.net_exposure)} ≤ {_number(config.max_abs_net_exposure)}，"
        f"方向性持仓 {_number(worst.directional_btc)} BTC ≤ {_number(config.max_directional_btc)}，"
        f"保证金占用 {_number(worst.margin_requirement)} ≤ 抵押品 "
        f"{_number(context.available_collateral)}，"
        f"止损风险 {_number(worst.stop_risk)} ≤ 预算 {_number(context.risk_budget)}"
    )


def _usable_signal(decision: DecisionInput) -> StrategySignal | None:
    signal = decision.signal
    if signal is None:
        return None
    if (
        signal.event_at > decision.decision_at
        or signal.available_at > decision.decision_at
    ):
        return None
    if signal.expires_at <= decision.decision_at:
        return None
    return signal


def _snapshot_basis_stress(decision: DecisionInput) -> Decimal | None:
    """有效风险快照里的基差压力；快照缺失或失效时返回 None。"""
    risk = decision.risk
    if risk is None:
        return None
    if (
        risk.available_at > decision.decision_at
        or risk.expires_at <= decision.decision_at
    ):
        return None
    return risk.basis_stress_fraction


def _basis_stress(decision: DecisionInput) -> Decimal:
    """基差压力比例：有效快照给多少就用多少，不拿配置上限悄悄低估风险。"""
    snapshot = _snapshot_basis_stress(decision)
    if snapshot is None:
        return decision.config.max_basis_stress_fraction
    return snapshot


def _has_future_market(
    markets: Sequence[MarketSnapshot], product: Product, at: datetime
) -> bool:
    """是否存在该产品但决策时点还看不到的行情。"""
    return any(
        market.product == product and (market.available_at > at or market.event_at > at)
        for market in markets
    )


def _latest_market(
    markets: Sequence[MarketSnapshot], product: Product, at: datetime
) -> MarketSnapshot | None:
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


def _latest_instrument(
    instruments: Sequence[InstrumentSpec], product: Product, at: datetime
) -> InstrumentSpec | None:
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
    if market is None:
        return None
    quote = market.ask if side is Side.BUY else market.bid
    if quote is not None and quote > 0:
        return quote
    return _reference_price(market)


def _entry_price(
    signal: StrategySignal, markets: dict[Product, MarketSnapshot | None]
) -> Decimal | None:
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


def _quantities(positions: Sequence[object]) -> dict[Product, Decimal]:
    quantities = {product: ZERO for product in PRODUCT_ORDER}
    for position in positions:
        if position.product not in quantities:
            raise ValueError(f"未知产品：{position.product}")
        quantities[position.product] += position.quantity
    return quantities


def _available_collateral(account: AccountSnapshot) -> Decimal:
    free = account.collateral - account.used_margin
    return max(ZERO, min(free, account.available_margin))


def _is_multiple(value: Decimal, step: Decimal) -> bool:
    if step <= 0:
        return False
    return (value / step) == (value / step).to_integral_value()


def _number(value: Decimal) -> str:
    """把十进制写成最多六位小数的可读文本，用于审计说明。"""
    text = format(value.quantize(NUMBER_PLACES), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text if text not in {"", "-0"} else "0"
