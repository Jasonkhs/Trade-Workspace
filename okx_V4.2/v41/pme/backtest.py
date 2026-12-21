"""按可用时间回放仓位、模拟执行和账本。"""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from .contracts import (
    SCHEMA_VERSION,
    ZERO,
    AccountSnapshot,
    BacktestResult,
    DecisionInput,
    FillEvent,
    InstrumentSpec,
    MarketSnapshot,
    Mode,
    OrderStatus,
    OrderUpdate,
    PortfolioState,
    Product,
    Scenario,
    Verdict,
    fingerprint,
)
from .execution import SimulatedExecution
from .ledger import Ledger, MissingMarkError, MissingRulesError
from .planner import plan
from .risk import validate_batch
from .timeline import instrument_as_of, market_as_of, risk_as_of, signal_as_of, timeline


def _rules(scenario: Scenario, at: datetime) -> tuple[InstrumentSpec, ...]:
    return tuple(
        rule
        for product in Product
        if (rule := instrument_as_of(scenario.instruments, product, at)) is not None
    )


def _markets(scenario: Scenario, at: datetime) -> tuple[MarketSnapshot, ...]:
    return tuple(
        market
        for product in Product
        if (market := market_as_of(scenario.markets, product, at)) is not None
    )


def _code_fingerprint() -> str:
    directory = Path(__file__).resolve().parent
    return fingerprint(
        {
            source.name: sha256(source.read_bytes()).hexdigest()
            for source in sorted(directory.glob("*.py"))
        }
    )


def _exposure(
    account: AccountSnapshot,
    marks: dict[Product, Decimal],
    rules: tuple[InstrumentSpec, ...],
) -> tuple[Decimal, Decimal] | None:
    if account.equity <= ZERO:
        return None
    multipliers = {rule.product: rule.contract_multiplier for rule in rules}
    notionals = []
    for position in account.positions:
        if position.quantity == ZERO:
            continue
        if position.product not in marks or position.product not in multipliers:
            return None
        notionals.append(
            position.quantity * multipliers[position.product] * marks[position.product]
        )
    return (
        sum(map(abs, notionals), ZERO) / account.equity,
        abs(sum(notionals, ZERO)) / account.equity,
    )


def _snapshot(
    ledger: Ledger,
    simulator: SimulatedExecution,
    at: datetime,
    marks: dict[Product, Decimal],
    previous: AccountSnapshot,
    recovery_reasons: tuple[str, ...],
) -> PortfolioState:
    snapshot_id = f"replay:{at.isoformat()}"
    pending = simulator.pending_orders()
    try:
        state = ledger.state(
            snapshot_id=snapshot_id, event_at=at, marks=marks, pending_orders=pending
        )
    except (MissingMarkError, MissingRulesError) as error:
        # 契约的净值字段保留最近可核对值。估值缺失使本次状态停止新增风险。
        return PortfolioState(
            account=replace(
                previous,
                snapshot_id=snapshot_id,
                event_at=at,
                available_at=at,
                cash=ledger.cash,
                collateral=ledger.collateral,
                pending_orders=pending,
                positions=ledger.positions(),
                mode=Mode.HALT,
                reconciled=False,
                reconciliation_differences=(str(error), *recovery_reasons),
            ),
            fees_paid=ledger.fees_paid,
            funding_cash_flow=ledger.funding_cash_flow,
            realized_pnl=ledger.realized_pnl,
            unrealized_pnl=None,
        )
    if recovery_reasons:
        state = replace(
            state,
            account=replace(
                state.account,
                reconciled=False,
                mode=Mode.RECOVERY,
                reconciliation_differences=state.account.reconciliation_differences
                + recovery_reasons,
            ),
        )
    return state


def replay(scenario: Scenario) -> BacktestResult:
    """按时间推进，用账本快照驱动每一轮决策。"""
    if scenario.version != SCHEMA_VERSION:
        raise ValueError(f"不支持的契约版本：{scenario.version}")
    config = scenario.config
    initial = scenario.initial_account
    # 两个下游都按事件时间查找适用规则，保留历史版本以便迟到事件重放。
    ledger = Ledger(initial=initial, config=config, instruments=scenario.instruments)
    simulator = SimulatedExecution(config=config, instruments=scenario.instruments)
    restored = simulator.restore(initial)
    events = list(restored.updates)
    plans = []
    decisions = []
    approvals = []
    states = []
    reconciliation_results = []
    exposures = []
    peak = initial.equity
    maximum_drawdown = ZERO if peak > ZERO else None
    previous = initial

    for moment in timeline(scenario):
        at = moment.at
        markets = _markets(scenario, at)
        rules = _rules(scenario, at)
        marks = {
            market.product: market.mark
            for market in markets
            if market.quality == "verified"
            and market.mark is not None
            and market.mark > ZERO
        }
        events.extend(simulator.expire_orders(now=at))
        for market in moment.execution_markets:
            if market.product is Product.PERP:
                liquidation = ledger.liquidation_check(
                    event_id=f"liquidation:{market.snapshot_id}",
                    snapshot=market,
                    now=at,
                )
                if liquidation is not None:
                    ledger.apply(liquidation)
                    events.append(liquidation)
                    # 清算或证据缺失会改变组合风险，旧审批下的在场订单需要重新评估。
                    for order in simulator.open_orders():
                        events.append(
                            simulator.request_cancel(order.order_intent_id, now=at)
                        )
                        events.append(
                            simulator.confirm_cancel(order.order_intent_id, now=at)
                        )
            matched = simulator.on_market(
                market,
                now=at,
                position_quantity=ledger.position(market.product).quantity,
            )
            for fill in matched.fills:
                ledger.apply(fill)
                events.append(fill)
            events.extend(matched.updates)
        for funding in moment.funding_events:
            change = ledger.apply(funding)
            if not change.duplicate:
                events.append(funding)
        for observed in moment.reconciliations:
            try:
                reconciled = ledger.reconcile(
                    observed,
                    pending_orders=simulator.pending_orders(),
                    marks=marks,
                    trusted=True,
                )
            except (MissingMarkError, MissingRulesError) as error:
                reconciled = replace(
                    observed,
                    mode=Mode.HALT,
                    reconciled=False,
                    reconciliation_differences=(str(error),),
                )
            reconciliation_results.append(reconciled)
        state = _snapshot(ledger, simulator, at, marks, previous, restored.skipped)
        account = state.account
        states.append(state)
        if state.unrealized_pnl is None:
            maximum_drawdown = None
            exposures.append(None)
        else:
            previous = account
            peak = max(peak, account.equity)
            if maximum_drawdown is not None:
                maximum_drawdown = max(maximum_drawdown, (peak - account.equity) / peak)
            exposures.append(_exposure(account, marks, rules))
        if not moment.decide:
            continue

        decision = DecisionInput(
            decision_at=at,
            config=config,
            instruments=rules,
            markets=markets,
            signal=signal_as_of(scenario.signals, at),
            account=account,
            risk=risk_as_of(scenario.risk_snapshots, at),
        )
        decisions.append(decision)
        planned = plan(decision)
        plans.append(planned)
        reviews = validate_batch(planned.target, planned.intents, decision)
        approvals.extend(reviews)
        for intent, review in zip(planned.intents, reviews, strict=True):
            if review.verdict is not Verdict.ALLOW:
                continue
            response = simulator.submit_simulated(
                intent,
                review,
                now=at,
                snapshot_fingerprint=decision.fingerprint,
                market=next(
                    (item for item in markets if item.product == intent.product), None
                ),
            )
            if not response.accepted:
                events.append(
                    OrderUpdate(
                        event_id=f"submit-rejected:{intent.order_intent_id}",
                        order_intent_id=intent.order_intent_id,
                        decision_id=intent.decision_id,
                        product=intent.product,
                        status=OrderStatus.REJECTED,
                        remaining_quantity=ZERO,
                        event_at=at,
                        booked_at=at,
                        reasons=response.reasons,
                    )
                )
            events.extend(response.updates)

    complete_exposures = [item for item in exposures if item is not None]
    gross, net = (None, None)
    if len(complete_exposures) == len(exposures) and complete_exposures:
        gross = max(item[0] for item in complete_exposures)
        net = max(item[1] for item in complete_exposures)
    return BacktestResult(
        version=SCHEMA_VERSION,
        input_fingerprint=fingerprint(scenario),
        code_fingerprint=_code_fingerprint(),
        config_fingerprint=fingerprint(config),
        plans=tuple(plans),
        approvals=tuple(approvals),
        events=tuple(events),
        states=tuple(states),
        decision_inputs=tuple(decisions),
        max_drawdown=maximum_drawdown,
        max_gross_exposure=gross,
        max_abs_net_exposure=net,
        total_fees=ledger.fees_paid,
        total_funding=ledger.funding_cash_flow,
        reconciliation_results=tuple(reconciliation_results),
    )


def verify_expected(scenario: Scenario, result: BacktestResult) -> None:
    """比对场景里的手算预期；预期值从不参与交易决策。"""
    expected = scenario.expected
    if expected is None or not result.plans:
        raise ValueError("验收需要场景预期和至少一轮决策")
    final = result.states[-1]
    if final.unrealized_pnl is None:
        raise ValueError("最终净值缺少可核对的估值数据")
    first = {
        pos.product: pos.quantity for pos in result.plans[0].target.target_positions
    }
    actual = {
        "first_spot_quantity": first.get(Product.SPOT, ZERO),
        "first_perp_quantity": first.get(Product.PERP, ZERO),
        "final_equity": final.account.equity,
        "total_fills": sum(isinstance(event, FillEvent) for event in result.events),
    }
    differences = [
        f"{field} 预期 {getattr(expected, field)}、实际 {value}"
        for field, value in actual.items()
        if value != getattr(expected, field)
    ]
    if differences:
        raise ValueError("场景预期未通过：" + "；".join(differences))
