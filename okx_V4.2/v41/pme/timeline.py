"""可用时钟与事件时钟的选择规则。"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime

from .contracts import (
    AccountSnapshot,
    FundingEvent,
    InstrumentSpec,
    MarketSnapshot,
    Product,
    RiskSnapshot,
    Scenario,
    StrategySignal,
    require_utc,
)


def market_as_of(
    markets: Iterable[MarketSnapshot], product: Product, at: datetime
) -> MarketSnapshot | None:
    return max(
        (
            item
            for item in markets
            if item.product == product
            and item.event_at <= at
            and item.available_at <= at
        ),
        key=lambda item: (item.event_at, item.available_at, item.snapshot_id),
        default=None,
    )


def instrument_as_of(
    instruments: Iterable[InstrumentSpec], product: Product, at: datetime
) -> InstrumentSpec | None:
    latest = max(
        (
            item
            for item in instruments
            if item.product == product
            and item.effective_at <= at
            and item.available_at <= at
        ),
        key=lambda item: (item.effective_at, item.available_at, item.rule_version),
        default=None,
    )
    if latest is not None and latest.expires_at is not None and latest.expires_at <= at:
        return None
    return latest


def signal_as_of(
    signals: Iterable[StrategySignal], at: datetime
) -> StrategySignal | None:
    return max(
        (item for item in signals if item.event_at <= at and item.available_at <= at),
        key=lambda item: (
            item.event_at,
            item.available_at,
            item.strategy_version,
            item.signal_id,
        ),
        default=None,
    )


def risk_as_of(snapshots: Iterable[RiskSnapshot], at: datetime) -> RiskSnapshot | None:
    latest = max(
        (item for item in snapshots if item.available_at <= at),
        key=lambda item: (item.available_at, item.risk_version, item.snapshot_id),
        default=None,
    )
    return latest if latest is not None and at < latest.expires_at else None


@dataclass(frozen=True, slots=True)
class TimelineSlice:
    at: datetime
    execution_markets: tuple[MarketSnapshot, ...]
    funding_events: tuple[FundingEvent, ...]
    reconciliations: tuple[AccountSnapshot, ...]
    decide: bool


def timeline(scenario: Scenario) -> Iterator[TimelineSlice]:
    start = scenario.initial_account.available_at
    require_utc(start)
    if scenario.initial_account.event_at > start:
        raise ValueError("初始账户快照的事件时间晚于可用时间")

    market_by_time: dict[datetime, list[MarketSnapshot]] = {}
    latest_observation: dict[Product, datetime] = {}
    market_ids: dict[str, MarketSnapshot] = {}
    for market in sorted(
        scenario.markets,
        key=lambda item: (
            item.available_at,
            item.event_at,
            item.product,
            item.snapshot_id,
        ),
    ):
        require_utc(market.available_at)
        require_utc(market.event_at)
        existing = market_ids.setdefault(market.snapshot_id, market)
        if existing != market:
            raise ValueError(f"行情 ID 对应不同内容：{market.snapshot_id}")
        observed_at = max(market.available_at, market.event_at)
        if observed_at < start:
            continue

        observations = market_by_time.setdefault(observed_at, [])
        previous = latest_observation.get(market.product)
        # 修订仍供未来的决策读取。同一物理事件只能消耗一次流动性。
        if previous is None or market.event_at > previous:
            observations.append(market)
            latest_observation[market.product] = market.event_at

    funding_by_time: dict[datetime, list[FundingEvent]] = {}
    for funding in scenario.funding_events:
        require_utc(funding.effective_at)
        require_utc(funding.booked_at)
        if funding.effective_at < scenario.initial_account.event_at:
            raise ValueError(f"资金费结算早于初始账户事件：{funding.event_id}")
        if funding.booked_at < max(start, funding.effective_at):
            raise ValueError(f"资金费入账时间无法纳入账户回放：{funding.event_id}")
        funding_by_time.setdefault(funding.booked_at, []).append(funding)

    decision_times = set(scenario.decision_times)
    for decision_at in decision_times:
        require_utc(decision_at)
        if decision_at < start:
            raise ValueError("决策时间早于初始账户快照可用时间")

    reconciliation_by_time: dict[datetime, list[AccountSnapshot]] = {}
    for observed in scenario.reconciliations:
        require_utc(observed.event_at)
        require_utc(observed.available_at)
        if observed.available_at < max(start, observed.event_at):
            raise ValueError(f"对账快照的可用时间无效：{observed.snapshot_id}")
        reconciliation_by_time.setdefault(observed.available_at, []).append(observed)

    for at in sorted(
        {start}
        | market_by_time.keys()
        | funding_by_time.keys()
        | reconciliation_by_time.keys()
        | decision_times
    ):
        yield TimelineSlice(
            at=at,
            execution_markets=tuple(market_by_time.get(at, ())),
            funding_events=tuple(
                sorted(
                    funding_by_time.get(at, ()),
                    key=lambda item: (item.effective_at, item.event_id),
                )
            ),
            reconciliations=tuple(reconciliation_by_time.get(at, ())),
            decide=at in decision_times,
        )
