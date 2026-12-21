"""可重放账本：从初始账户快照与事件重建现货现金和永续抵押品。

公共签名（回放与测试从这里接入）
--------------------------------
``Ledger(*, initial: AccountSnapshot, instruments, config: RiskConfig)``

- ``update_instruments(instruments) -> tuple[str, ...]``（返回新增的规则版本）
- ``instrument_as_of(product, at) -> InstrumentSpec | None``
- ``apply(event) -> LedgerChange``（FillEvent / FundingEvent / LiquidationEvent）
- ``apply_all(events) -> tuple[LedgerChange, ...]``
- ``snapshot(*, snapshot_id, event_at, marks=None, pending_orders=(),
  available_at=None) -> AccountSnapshot``
- ``state(*, snapshot_id, event_at, marks=None, pending_orders=(),
  available_at=None) -> PortfolioState``
- ``liquidation_check(*, event_id, snapshot, now) -> LiquidationEvent | None``
- ``reconcile(observed, *, pending_orders=(), marks=None, trusted=False)
  -> AccountSnapshot``

约定
----
- 手续费一律是支出：``FillEvent.fee`` 为正数费用，现货从现金、永续从抵押品
  扣除；``PortfolioState.fees_paid`` 是累计正向费用。
- 现货：买入付出成交额、卖出收回成交额；永续：开仓不划转名义价值，保证金只
  占用 ``used_margin``，不计成本。
- 合约规则按**每个事件自己的时点**选取（成交用 ``event_at``、资金费与清算用
  ``effective_at``、估值用快照时点），历史上不同版本（含合约乘数变化）不会
  互相污染；取不到当时规则时明确报错，而不是退回最新版本。
- 事件按 ``event_id`` 幂等：同 ID 同内容跳过，同 ID 不同内容拒绝。应用失败
  （例如事件时点缺规则）时整笔回滚：登记与中间状态都不保留。
- 均价与已实现损益按实际成交量价计算；滑点只体现在成交价里，账本不二次扣减。
- 资金费按 ``FundingEvent.effective_at`` 的持仓结算，入账滞后不影响金额。
- 清算判定只看标记价，不看最新成交价；缺标记价或缺保证金规则时返回
  ``unverifiable`` 状态，账本随即进入故障模式（``HALT``）。
- 逐仓清算的保证金基数：v1 只有一条永续腿，账户 ``collateral`` 就是该腿的
  独立余额；判定时再按该仓位自己的初始保证金封顶，即
  ``min(抵押品, |持仓| × 乘数 × 入场均价 ÷ 入场档位杠杆)``，不使用其它腿的
  资金，也不把未占用的自由抵押品当作缓冲。
- 账户模式：初始快照的 ``HALT`` / ``REDUCE_ONLY`` 会一直被尊重；``RECOVERY``
  等价于“尚未对账”。只有 ``reconcile(..., trusted=True)`` 用可信快照重对账
  成功，才会解除 ``HALT`` / ``REDUCE_ONLY`` 并回到 ``NORMAL``。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Iterable, Mapping

from .contracts import (
    ZERO,
    AccountSnapshot,
    FillEvent,
    FundingEvent,
    InstrumentSpec,
    LiquidationEvent,
    MarketSnapshot,
    Mode,
    PendingOrder,
    PortfolioState,
    Position,
    Product,
    RiskConfig,
    Side,
    fingerprint,
    require_utc,
)
from .execution import InstrumentBook, trading_fee

# 清算判定的两种结论：触发、缺数据无法验证（进入故障）。
LIQUIDATION_TRIGGERED = "triggered"
LIQUIDATION_UNVERIFIABLE = "unverifiable"

ONE = Decimal(1)


class LedgerError(ValueError):
    """账本参数或数据错误。"""


class UnsupportedAccountModeError(LedgerError):
    """账户或产品的保证金模式不在支持范围内。"""


class EventConflictError(LedgerError):
    """同一个事件 ID 对应了不同内容。"""


class MissingMarkError(LedgerError):
    """有持仓却缺少标记价，无法计算权益。"""


class MissingRulesError(LedgerError):
    """事件时点没有可用的合约规则。"""


@dataclass(slots=True)
class _OpenPosition:
    """账本内部的持仓记录，数量带方向：正为多、负为空。"""

    quantity: Decimal = ZERO
    average_entry: Decimal = ZERO


@dataclass(slots=True)
class _LedgerState:
    """一次重建得到的完整账本状态；重建成功后才整体替换旧状态。"""

    cash: Decimal
    collateral: Decimal
    fees_paid: Decimal
    funding_cash_flow: Decimal
    realized_pnl: Decimal
    positions: dict[Product, _OpenPosition]
    history: dict[Product, list[tuple[datetime, Decimal]]]
    faults: list[str]
    latest_event_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class LedgerChange:
    """应用一个事件后的状态摘要；不含权益，因为权益需要标记价。"""

    event_id: str
    kind: str
    applied: bool
    duplicate: bool
    cash: Decimal
    collateral: Decimal
    used_margin: Decimal
    available_margin: Decimal
    realized_pnl: Decimal
    fees_paid: Decimal
    funding_cash_flow: Decimal
    positions: tuple[Position, ...]
    notes: tuple[str, ...] = ()


class Ledger:
    """按事件时间重建的账本；每次应用事件都从初始快照重算，避免顺序陷阱。"""

    def __init__(
        self,
        *,
        initial: AccountSnapshot,
        instruments: Iterable[InstrumentSpec],
        config: RiskConfig,
    ) -> None:
        if config.margin_mode != "isolated":
            raise UnsupportedAccountModeError(
                f"不支持的保证金模式：{config.margin_mode}，只支持 isolated"
            )
        if config.configured_perp_leverage <= 0:
            raise LedgerError("永续杠杆必须为正")
        self._rules = InstrumentBook(instruments)
        self._check_account_modes()
        self._initial = initial
        self._leverage = config.configured_perp_leverage
        self._fee_rate = config.fee_rate
        self._records: dict[str, tuple[str, object]] = {}
        self._acknowledged_liquidation_gaps: set[str] = set()
        # RECOVERY 只表示“未对账”，因此不作为长期模式保存。
        self._base_mode = Mode.NORMAL if initial.mode is Mode.RECOVERY else initial.mode
        self._reconciled = initial.reconciled and initial.mode is not Mode.RECOVERY
        self._differences = initial.reconciliation_differences
        self._state = self._rebuild()

    def _check_account_modes(self) -> None:
        for instrument in self._rules.versions(Product.PERP):
            if instrument.margin_mode != "isolated":
                raise UnsupportedAccountModeError(
                    f"不支持的永续保证金模式：{instrument.margin_mode}"
                )
        for instrument in self._rules.versions(Product.SPOT):
            if instrument.margin_mode != "cash":
                raise UnsupportedAccountModeError(
                    f"不支持的现货账户模式：{instrument.margin_mode}"
                )

    # ------------------------------------------------------------------
    # 规则版本
    # ------------------------------------------------------------------
    def update_instruments(
        self, instruments: Iterable[InstrumentSpec]
    ) -> tuple[str, ...]:
        """注入新的合约规则版本，返回新增的版本号；重建失败则回滚规则。"""
        previous = tuple(
            instrument
            for product in Product
            for instrument in self._rules.versions(product)
        )
        added = self._rules.update(instruments)
        try:
            self._check_account_modes()
            self._state = self._rebuild()
        except Exception:
            self._rules = InstrumentBook(previous)
            raise
        return added

    def instrument_as_of(self, product: Product, at: datetime) -> InstrumentSpec | None:
        return self._rules.as_of(product, at)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    @property
    def cash(self) -> Decimal:
        return self._state.cash

    @property
    def collateral(self) -> Decimal:
        return self._state.collateral

    @property
    def realized_pnl(self) -> Decimal:
        return self._state.realized_pnl

    @property
    def fees_paid(self) -> Decimal:
        return self._state.fees_paid

    @property
    def funding_cash_flow(self) -> Decimal:
        return self._state.funding_cash_flow

    @property
    def mode(self) -> Mode:
        return self._current_mode()

    @property
    def differences(self) -> tuple[str, ...]:
        return self._differences

    def positions(self) -> tuple[Position, ...]:
        return self._position_tuple()

    def position(self, product: Product) -> Position:
        position = self._state.positions.get(product, _OpenPosition())
        return Position(
            product=product,
            quantity=position.quantity,
            average_entry=position.average_entry,
        )

    # ------------------------------------------------------------------
    # 事件应用
    # ------------------------------------------------------------------
    def apply(self, event: FillEvent | FundingEvent | LiquidationEvent) -> LedgerChange:
        """应用一个事件：同 ID 同内容幂等，同 ID 不同内容拒绝，失败整体回滚。"""
        event_fingerprint = fingerprint(event)
        effective_at = self._event_time(event)
        if not self._initial.event_at <= effective_at <= event.booked_at:
            raise LedgerError(f"事件生效或入账时间无效：{event.event_id}")
        known = self._records.get(event.event_id)
        if known is not None:
            if known[0] != event_fingerprint:
                raise EventConflictError(
                    f"事件 {event.event_id} 内容与已入账记录不一致"
                )
            return self._change(event, applied=False, duplicate=True)
        self._records[event.event_id] = (event_fingerprint, event)
        try:
            state = self._rebuild()
        except Exception:
            # 重建失败：撤销登记，旧状态保持不变（_state 只在成功时替换）。
            del self._records[event.event_id]
            raise
        self._state = state
        return self._change(event, applied=True, duplicate=False)

    def apply_all(
        self, events: Iterable[FillEvent | FundingEvent | LiquidationEvent]
    ) -> tuple[LedgerChange, ...]:
        return tuple(self.apply(event) for event in events)

    def _change(
        self,
        event: FillEvent | FundingEvent | LiquidationEvent,
        *,
        applied: bool,
        duplicate: bool,
    ) -> LedgerChange:
        # 摘要里没有标记价，保证金按持仓成本价估算。
        used_margin = self._margin_estimate()
        return LedgerChange(
            event_id=event.event_id,
            kind=type(event).__name__,
            applied=applied,
            duplicate=duplicate,
            cash=self._state.cash,
            collateral=self._state.collateral,
            used_margin=used_margin,
            available_margin=self._state.collateral - used_margin,
            realized_pnl=self._state.realized_pnl,
            fees_paid=self._state.fees_paid,
            funding_cash_flow=self._state.funding_cash_flow,
            positions=self._position_tuple(),
            notes=tuple(self._state.faults),
        )

    # ------------------------------------------------------------------
    # 重建（失败时不修改任何已提交状态）
    # ------------------------------------------------------------------
    def _rebuild(self) -> _LedgerState:
        state = _LedgerState(
            cash=self._initial.cash,
            collateral=self._initial.collateral,
            fees_paid=ZERO,
            funding_cash_flow=ZERO,
            realized_pnl=ZERO,
            positions={
                position.product: _OpenPosition(
                    position.quantity, position.average_entry
                )
                for position in self._initial.positions
            },
            history={},
            faults=[],
            latest_event_at=self._initial.event_at,
        )
        for position in self._initial.positions:
            self._record_history(
                state, position.product, self._initial.event_at, position.quantity
            )

        position_events = [
            event
            for _, event in self._records.values()
            if isinstance(event, (FillEvent, LiquidationEvent))
        ]
        position_events.sort(key=self._position_event_order)
        for event in position_events:
            if isinstance(event, FillEvent):
                self._apply_fill(state, event)
            else:
                self._apply_liquidation(state, event)

        # 资金费要用“按时间排好的持仓轨迹”查 effective_at 的持仓。
        for timeline in state.history.values():
            timeline.sort(key=lambda entry: entry[0])

        funding_events = [
            event
            for _, event in self._records.values()
            if isinstance(event, FundingEvent)
        ]
        funding_events.sort(key=self._funding_event_order)
        for event in funding_events:
            self._apply_funding(state, event)

        event_times = [self._initial.event_at]
        event_times.extend(
            self._event_time(event) for _, event in self._records.values()
        )
        state.latest_event_at = max(event_times)
        return state

    def _apply_fill(self, state: _LedgerState, event: FillEvent) -> None:
        if event.quantity <= ZERO:
            raise LedgerError(f"成交数量必须为正：{event.event_id}")
        if event.price <= ZERO or event.fee < ZERO or event.fee_currency != "USDT":
            raise LedgerError(f"成交价格或手续费无效：{event.event_id}")
        multiplier = self._multiplier(event.product, event.event_at)
        position = state.positions.setdefault(event.product, _OpenPosition())
        signed_quantity = event.quantity if event.side is Side.BUY else -event.quantity
        realized = self._apply_position_change(
            position, signed_quantity, event.price, multiplier
        )
        state.realized_pnl += realized
        if event.product is Product.SPOT:
            state.cash += -signed_quantity * event.price - event.fee
        else:
            state.collateral += realized - event.fee
        state.fees_paid += event.fee
        self._record_history(state, event.product, event.event_at, position.quantity)

    def _apply_funding(self, state: _LedgerState, event: FundingEvent) -> None:
        if event.product is not Product.PERP:
            raise LedgerError(f"资金费只适用于永续：{event.event_id}")
        quantity = self._quantity_at(state, event.product, event.effective_at)
        if quantity == ZERO:
            return
        multiplier = self._multiplier(event.product, event.effective_at)
        # 正费率、多头持仓时为支出，因此现金流取负号。
        payment = -event.rate * event.mark * quantity * multiplier
        state.collateral += payment
        state.funding_cash_flow += payment

    def _apply_liquidation(self, state: _LedgerState, event: LiquidationEvent) -> None:
        if event.status == LIQUIDATION_UNVERIFIABLE:
            if event.event_id not in self._acknowledged_liquidation_gaps:
                state.faults.append(f"liquidation_unverifiable:{event.reason}")
            return
        if event.status != LIQUIDATION_TRIGGERED:
            return
        if event.mark is None:
            state.faults.append("liquidation_mark_missing")
            return
        position = state.positions.get(event.product)
        if position is None or position.quantity == ZERO:
            return
        multiplier = self._multiplier(event.product, event.effective_at)
        realized = (
            (event.mark - position.average_entry) * position.quantity * multiplier
        )
        position.quantity = ZERO
        position.average_entry = ZERO
        state.realized_pnl += realized
        state.collateral += realized - event.fee
        state.fees_paid += event.fee
        self._record_history(state, event.product, event.effective_at, ZERO)

    def _apply_position_change(
        self,
        position: _OpenPosition,
        signed_quantity: Decimal,
        price: Decimal,
        multiplier: Decimal,
    ) -> Decimal:
        """更新持仓并返回本次成交实现的损益（永续按合约乘数缩放）。"""
        previous = position.quantity
        combined = previous + signed_quantity
        realized = ZERO
        if previous == ZERO or previous * signed_quantity > ZERO:
            total = abs(previous) + abs(signed_quantity)
            position.average_entry = (
                position.average_entry * abs(previous) + price * abs(signed_quantity)
            ) / total
        else:
            direction = ONE if previous > ZERO else -ONE
            closed = min(abs(signed_quantity), abs(previous))
            realized = (
                (price - position.average_entry) * closed * direction * multiplier
            )
            if abs(signed_quantity) > abs(previous):
                # 反手：剩余部分以本次成交价作为新方向成本。
                position.average_entry = price
        position.quantity = combined
        if combined == ZERO:
            position.average_entry = ZERO
        return realized

    def _record_history(
        self,
        state: _LedgerState,
        product: Product,
        when: datetime,
        quantity: Decimal,
    ) -> None:
        state.history.setdefault(product, []).append((when, quantity))

    def _quantity_at(
        self, state: _LedgerState, product: Product, when: datetime
    ) -> Decimal:
        quantity = ZERO
        for entry_at, entry_quantity in state.history.get(product, ()):
            if entry_at <= when:
                quantity = entry_quantity
            else:
                break
        return quantity

    @staticmethod
    def _event_time(event: FillEvent | FundingEvent | LiquidationEvent) -> datetime:
        return event.event_at if isinstance(event, FillEvent) else event.effective_at

    @staticmethod
    def _position_event_order(
        event: FillEvent | LiquidationEvent,
    ) -> tuple[datetime, int, str]:
        event_at = (
            event.event_at if isinstance(event, FillEvent) else event.effective_at
        )
        return (event_at, 0 if isinstance(event, FillEvent) else 1, event.event_id)

    @staticmethod
    def _funding_event_order(event: FundingEvent) -> tuple[datetime, datetime, str]:
        return (event.effective_at, event.booked_at, event.event_id)

    # ------------------------------------------------------------------
    # 清算判定
    # ------------------------------------------------------------------
    def liquidation_check(
        self, *, event_id: str, snapshot: MarketSnapshot, now: datetime
    ) -> LiquidationEvent | None:
        """用标记价判定合成逐仓清算；不读最新成交价。"""
        require_utc(now)
        if snapshot.product is not Product.PERP:
            raise LedgerError("清算判定只适用于永续合约")
        if max(snapshot.available_at, snapshot.event_at) > now:
            raise LedgerError("标记行情在清算检查时点尚不可用")
        position = self._state.positions.get(Product.PERP, _OpenPosition())
        if position.quantity == ZERO:
            return None
        instrument = self._rules.as_of(Product.PERP, snapshot.event_at)
        if instrument is None or not instrument.margin_tiers:
            return self._liquidation_event(
                event_id=event_id,
                snapshot=snapshot,
                now=now,
                status=LIQUIDATION_UNVERIFIABLE,
                quantity=abs(position.quantity),
                reason="missing_margin_rules",
            )
        if (
            snapshot.quality != "verified"
            or snapshot.mark is None
            or snapshot.mark <= ZERO
        ):
            return self._liquidation_event(
                event_id=event_id,
                snapshot=snapshot,
                now=now,
                status=LIQUIDATION_UNVERIFIABLE,
                quantity=abs(position.quantity),
                reason="missing_mark" if snapshot.mark is None else "invalid_mark",
            )
        multiplier = instrument.contract_multiplier
        notional = abs(position.quantity) * multiplier * snapshot.mark
        maintenance_rate = self._maintenance_rate(instrument, notional)
        if maintenance_rate is None:
            return self._liquidation_event(
                event_id=event_id,
                snapshot=snapshot,
                now=now,
                status=LIQUIDATION_UNVERIFIABLE,
                quantity=abs(position.quantity),
                reason="missing_maintenance_tier",
            )
        maintenance = notional * maintenance_rate
        unrealized = (
            (snapshot.mark - position.average_entry) * position.quantity * multiplier
        )
        isolated_margin = self._isolated_margin(position, instrument)
        position_equity = isolated_margin + unrealized
        if position_equity > maintenance:
            return None
        fee = trading_fee(
            price=snapshot.mark,
            quantity=abs(position.quantity),
            contract_multiplier=multiplier,
            fee_rate=self._fee_rate,
        )
        return self._liquidation_event(
            event_id=event_id,
            snapshot=snapshot,
            now=now,
            status=LIQUIDATION_TRIGGERED,
            quantity=abs(position.quantity),
            reason="maintenance_margin_breached",
            fee=fee,
            position_equity=position_equity,
            maintenance_margin=maintenance,
        )

    def _isolated_margin(
        self, position: _OpenPosition, instrument: InstrumentSpec
    ) -> Decimal:
        """该腿的逐仓保证金基数：账户抵押品与该仓位初始保证金取较小者。"""
        entry_notional = (
            abs(position.quantity)
            * instrument.contract_multiplier
            * position.average_entry
        )
        if entry_notional <= ZERO:
            return max(ZERO, self._state.collateral)
        leverage = self._tier_leverage(instrument, entry_notional)
        initial_margin = entry_notional / Decimal(leverage)
        return min(self._state.collateral, initial_margin)

    @staticmethod
    def _liquidation_event(
        *,
        event_id: str,
        snapshot: MarketSnapshot,
        now: datetime,
        status: str,
        quantity: Decimal,
        reason: str,
        fee: Decimal = ZERO,
        position_equity: Decimal | None = None,
        maintenance_margin: Decimal | None = None,
    ) -> LiquidationEvent:
        return LiquidationEvent(
            event_id=event_id,
            effective_at=snapshot.event_at,
            booked_at=now,
            mark=snapshot.mark,
            status=status,
            quantity=quantity,
            reason=reason,
            fee=fee,
            position_equity=position_equity,
            maintenance_margin=maintenance_margin,
        )

    def _maintenance_rate(
        self, instrument: InstrumentSpec, notional: Decimal
    ) -> Decimal | None:
        tier = min(
            (tier for tier in instrument.margin_tiers if notional <= tier.max_notional),
            key=lambda tier: tier.max_notional,
            default=None,
        )
        return tier.maintenance_rate if tier is not None else None

    def _tier_leverage(self, instrument: InstrumentSpec, notional: Decimal) -> int:
        if not instrument.margin_tiers:
            return self._leverage
        tiers = sorted(instrument.margin_tiers, key=lambda tier: tier.max_notional)
        for tier in tiers:
            if notional <= tier.max_notional:
                return min(self._leverage, tier.max_leverage)
        return min(self._leverage, tiers[-1].max_leverage)

    # ------------------------------------------------------------------
    # 估值与快照
    # ------------------------------------------------------------------
    def _valuation(
        self, marks: Mapping[Product, Decimal], at: datetime
    ) -> tuple[Decimal, Decimal, Decimal]:
        """返回 (现货市值, 永续浮动盈亏, 占用保证金)，规则按 ``at`` 时点取。"""
        spot_value = ZERO
        perpetual_unrealized = ZERO
        used_margin = ZERO
        for product, position in self._state.positions.items():
            if position.quantity == ZERO:
                continue
            mark = marks.get(product)
            if mark is None:
                raise MissingMarkError(f"缺少 {product.value} 的标记价，无法计算权益")
            multiplier = self._multiplier(product, at)
            if product is Product.SPOT:
                spot_value += position.quantity * mark
                continue
            perpetual_unrealized += (
                (mark - position.average_entry) * position.quantity * multiplier
            )
            notional = abs(position.quantity) * multiplier * mark
            instrument = self._rules.as_of(product, at)
            if instrument is None:
                raise MissingRulesError(
                    f"缺少 {product.value} 在 {at.isoformat()} 的合约规则"
                )
            leverage = self._tier_leverage(instrument, notional)
            used_margin += notional / Decimal(leverage)
        return spot_value, perpetual_unrealized, used_margin

    def _margin_estimate(self) -> Decimal:
        """按持仓成本价估算占用保证金，用于不带标记价的状态摘要。"""
        used_margin = ZERO
        for product, position in self._state.positions.items():
            if position.quantity == ZERO or product is not Product.PERP:
                continue
            instrument = self._rules.as_of(product, self._state.latest_event_at)
            if instrument is None:
                continue
            notional = (
                abs(position.quantity)
                * instrument.contract_multiplier
                * position.average_entry
            )
            leverage = self._tier_leverage(instrument, notional)
            used_margin += notional / Decimal(leverage)
        return used_margin

    def snapshot(
        self,
        *,
        snapshot_id: str,
        event_at: datetime,
        marks: Mapping[Product, Decimal] | None = None,
        pending_orders: Iterable[PendingOrder] = (),
        available_at: datetime | None = None,
    ) -> AccountSnapshot:
        """生成账本口径的账户快照；有持仓时必须给出标记价。"""
        require_utc(event_at)
        mark_map = dict(marks or {})
        spot_value, perpetual_unrealized, used_margin = self._valuation(
            mark_map, event_at
        )
        return AccountSnapshot(
            snapshot_id=snapshot_id,
            event_at=event_at,
            available_at=event_at if available_at is None else available_at,
            equity=self._state.cash
            + self._state.collateral
            + spot_value
            + perpetual_unrealized,
            cash=self._state.cash,
            collateral=self._state.collateral,
            used_margin=used_margin,
            available_margin=self._state.collateral
            + perpetual_unrealized
            - used_margin,
            positions=self._position_tuple(),
            pending_orders=tuple(pending_orders),
            reconciled=self._reconciled,
            mode=self._current_mode(),
            reconciliation_differences=self._differences,
        )

    def state(
        self,
        *,
        snapshot_id: str,
        event_at: datetime,
        marks: Mapping[Product, Decimal] | None = None,
        pending_orders: Iterable[PendingOrder] = (),
        available_at: datetime | None = None,
    ) -> PortfolioState:
        account = self.snapshot(
            snapshot_id=snapshot_id,
            event_at=event_at,
            marks=marks,
            pending_orders=pending_orders,
            available_at=available_at,
        )
        mark_map = dict(marks or {})
        unrealized = ZERO
        for product, position in self._state.positions.items():
            if position.quantity == ZERO:
                continue
            mark = mark_map[product]
            multiplier = self._multiplier(product, event_at)
            unrealized += (
                (mark - position.average_entry) * position.quantity * multiplier
            )
        return PortfolioState(
            account=account,
            fees_paid=self._state.fees_paid,
            funding_cash_flow=self._state.funding_cash_flow,
            realized_pnl=self._state.realized_pnl,
            unrealized_pnl=unrealized,
        )

    def _position_tuple(self) -> tuple[Position, ...]:
        return tuple(
            Position(
                product=product,
                quantity=position.quantity,
                average_entry=position.average_entry,
            )
            for product, position in sorted(
                self._state.positions.items(), key=lambda entry: entry[0].value
            )
            if position.quantity != ZERO
        )

    def _multiplier(self, product: Product, at: datetime) -> Decimal:
        instrument = self._rules.as_of(product, at)
        if instrument is None:
            raise MissingRulesError(
                f"缺少 {product.value} 在 {at.isoformat()} 的合约规则"
            )
        return instrument.contract_multiplier

    # ------------------------------------------------------------------
    # 对账与模式
    # ------------------------------------------------------------------
    def reconcile(
        self,
        observed: AccountSnapshot,
        *,
        pending_orders: Iterable[PendingOrder] = (),
        marks: Mapping[Product, Decimal] | None = None,
        trusted: bool = False,
    ) -> AccountSnapshot:
        """核对现金、抵押品、持仓和挂单（含状态与只减仓标记）。

        有差异进入 ``RECOVERY``；全部吻合时解除“未对账”，但初始的 ``HALT`` /
        ``REDUCE_ONLY`` 只有在 ``trusted=True``（可信快照）且观测模式允许时
        才会回到 ``NORMAL``。
        """
        require_utc(observed.event_at)
        require_utc(observed.available_at)
        # 先确认估值能生成，再更新对账状态。
        self._valuation(marks or {}, observed.event_at)
        differences: list[str] = []
        if (
            not self._state.latest_event_at
            <= observed.event_at
            <= observed.available_at
        ):
            differences.append("对账快照早于已入账事件或尚不可用")
        if observed.cash != self._state.cash:
            differences.append(
                f"现金不一致：账本 {self._state.cash} 交易所 {observed.cash}"
            )
        if observed.collateral != self._state.collateral:
            differences.append(
                f"抵押品不一致：账本 {self._state.collateral} "
                f"交易所 {observed.collateral}"
            )
        observed_positions = {
            position.product: position for position in observed.positions
        }
        for product in sorted(
            set(observed_positions) | set(self._state.positions),
            key=lambda item: item.value,
        ):
            expected = self._state.positions.get(product, _OpenPosition())
            actual = observed_positions.get(product)
            actual_quantity = ZERO if actual is None else actual.quantity
            actual_average = ZERO if actual is None else actual.average_entry
            if actual_quantity != expected.quantity:
                differences.append(
                    f"持仓数量不一致 {product.value}：账本 {expected.quantity}"
                    f" 交易所 {actual_quantity}"
                )
            elif actual_quantity != ZERO and actual_average != expected.average_entry:
                differences.append(
                    f"持仓均价不一致 {product.value}：账本 {expected.average_entry}"
                    f" 交易所 {actual_average}"
                )
        expected_orders = {order.order_intent_id: order for order in pending_orders}
        observed_orders = {
            order.order_intent_id: order for order in observed.pending_orders
        }
        for order_id in sorted(set(expected_orders) | set(observed_orders)):
            expected_order = expected_orders.get(order_id)
            observed_order = observed_orders.get(order_id)
            if expected_order is None or observed_order is None:
                differences.append(f"挂单不一致：{order_id} 只在一侧存在")
                continue
            if (
                expected_order.side is not observed_order.side
                or expected_order.product is not observed_order.product
                or expected_order.remaining_quantity
                != observed_order.remaining_quantity
                or expected_order.limit_price != observed_order.limit_price
            ):
                differences.append(f"挂单内容不一致：{order_id}")
            elif expected_order.status is not observed_order.status:
                differences.append(
                    f"挂单状态不一致：{order_id} 账本 {expected_order.status.value}"
                    f" 交易所 {observed_order.status.value}"
                )
            elif expected_order.reduce_only != observed_order.reduce_only:
                differences.append(
                    f"挂单只减仓标记不一致：{order_id} 账本"
                    f" {expected_order.reduce_only} 交易所"
                    f" {observed_order.reduce_only}"
                )
        if trusted and not differences and self._state.faults:
            # 可信的新快照可解除当前停机，历史清算仍保留「无法验证」记录。
            perpetual = self.position(Product.PERP)
            can_verify = perpetual.quantity == ZERO
            if not can_verify:
                rule = self._rules.as_of(Product.PERP, observed.event_at)
                mark = (marks or {}).get(Product.PERP)
                if rule is not None and mark is not None:
                    notional = abs(perpetual.quantity) * rule.contract_multiplier * mark
                    can_verify = self._maintenance_rate(rule, notional) is not None
            if can_verify:
                self._acknowledged_liquidation_gaps.update(
                    event.event_id
                    for _, event in self._records.values()
                    if isinstance(event, LiquidationEvent)
                    and event.status == LIQUIDATION_UNVERIFIABLE
                    and event.booked_at <= observed.available_at
                )
                self._state = self._rebuild()
        differences.extend(self._state.faults)
        self._reconciled = not differences
        self._differences = tuple(differences)
        if trusted and not differences:
            # 只有可信快照才允许改变长期模式；RECOVERY 不作为长期模式保留。
            self._base_mode = (
                self._base_mode if observed.mode is Mode.RECOVERY else observed.mode
            )
        return self.snapshot(
            snapshot_id=f"{observed.snapshot_id}:reconciled",
            event_at=observed.event_at,
            marks=marks,
            pending_orders=tuple(observed.pending_orders),
            available_at=observed.available_at,
        )

    def _current_mode(self) -> Mode:
        if self._state.faults:
            return Mode.HALT
        if not self._reconciled:
            return Mode.HALT if self._base_mode is Mode.HALT else Mode.RECOVERY
        return self._base_mode
