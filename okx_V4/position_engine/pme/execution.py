"""模拟执行通道：审批校验、延迟生效、撮合、撤单确认与挂单恢复。

公共签名（回放与测试从这里接入）
--------------------------------
``SimulatedExecution(*, config: RiskConfig, instruments: tuple[InstrumentSpec, ...])``

- ``update_instruments(instruments) -> tuple[str, ...]``（返回新增的规则版本）
- ``submit_simulated(intent, approval, *, snapshot_fingerprint, now, market=None)
  -> SubmitResult``
- ``submit_batch(requests, *, now) -> tuple[SubmitResult, ...]``
- ``on_market(snapshot, *, now=None, position_quantity=None) -> MatchResult``
- ``request_cancel(order_intent_id, *, now, reason="manual") -> OrderUpdate``
- ``confirm_cancel(order_intent_id, *, now, confirmation="venue_confirmed")
  -> OrderUpdate``
- ``confirm_restore(order_intent_id, *, now, reason="confirmed") -> OrderUpdate``
- ``expire_orders(*, now) -> tuple[OrderUpdate, ...]``
- ``open_orders() -> tuple[SimulatedOrder, ...]``
- ``pending_orders() -> tuple[PendingOrder, ...]``
- ``restore(account, *, now=None) -> RestoreResult``
- ``instrument_as_of(product, at) -> InstrumentSpec | None``

约定
----
- **手续费一律是支出**：``FillEvent.fee`` 存非负费用金额（USDT），买、卖都从
  账户扣除。0.01 BTC × 10000 × 1% = 1 USDT，两侧都扣 1。
- **规则按时点选取**：合约规则按 ``available_at <= 时点 < expires_at`` 且
  ``effective_at <= 时点`` 选取当时有效的那一版，不使用未来版本。新版本通过
  ``update_instruments`` 注入，构造器里的历史版本继续可用于历史时点。
- **订单绑定规则版本**：下单时把当时的 ``rule_version`` 绑到订单上；撮合时若
  该版本已不在生效区间（例如合约乘数被替换），不成交并让订单到期，避免用新
  乘数解释旧订单。
- **流动性按产品共享**：同一行情事件里，同一产品上的所有在场订单按提交顺序
  依次消耗该事件的流动性，不会各自拿到整份流动性。
- **行情事件幂等**：同一个 ``snapshot_id`` 重复送入只处理一次；同 ID 不同内容
  视为数据冲突并报错。报价在 ``available_at`` 之前送达时不登记、不消费，等
  到可用时再处理。
- **挂单恢复不自动续命**：快照里的挂单没有创建时间与有效期，恢复时统一停在
  ``CANCEL_PENDING``（风险仍计入挂单），只有 ``confirm_restore`` 明确确认后
  才重新开始撮合，避免恢复把生命周期清零后意外成交。
- **持仓约束**：``on_market`` 可传 ``position_quantity``（该产品当时的实际
  持仓，现货为 BTC、永续为张数）。给出时，现货卖出不得超过库存、只减仓订单
  不得超过可减数量；不传则不做这层约束（由调用方自行保证）。
- 滑点只体现在成交价里，账本不再二次扣减。
- 撮合只在订单激活后（``active_at = max(created_at, 提交时刻) + 延迟``）的
  可交易报价事件开始；激活前的报价一律不参与。
- 同一 ``order_intent_id`` 重复提交按原键返回原结果；同 ID 不同内容拒绝；
  ``approval=None`` 直接拒绝（``approval_missing``）。
- 批次提交逐笔独立校验，组合级校验由风控负责。
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Iterable

from .contracts import (
    ZERO,
    AccountSnapshot,
    FillEvent,
    InstrumentSpec,
    MarketSnapshot,
    OrderIntent,
    OrderStatus,
    OrderUpdate,
    PendingOrder,
    Product,
    RiskConfig,
    RiskDecision,
    Side,
    Verdict,
    fingerprint,
    require_utc,
)

# 仍在场内、可以继续撮合的订单状态。
OPEN_STATUSES = frozenset({OrderStatus.ACCEPTED, OrderStatus.PARTIAL})
# 仍然存在于交易所、需要计入挂单风险的状态（含待撤与待确认恢复）。
LIVE_STATUSES = frozenset(
    {OrderStatus.ACCEPTED, OrderStatus.PARTIAL, OrderStatus.CANCEL_PENDING}
)
ONE = Decimal(1)


class ExecutionError(ValueError):
    """执行通道的参数或状态错误。"""


class UnknownOrderError(ExecutionError):
    """查询或操作了执行通道里不存在的订单。"""


class RuleVersionConflictError(ExecutionError):
    """同一个规则版本号对应了不同内容。"""


class InstrumentBook:
    """按产品保存多个合约规则版本，并按时点选取当时有效的那一版。"""

    def __init__(self, instruments: Iterable[InstrumentSpec] = ()) -> None:
        self._by_product: dict[Product, list[InstrumentSpec]] = {}
        self.update(instruments)

    def update(self, instruments: Iterable[InstrumentSpec]) -> tuple[str, ...]:
        """补充规则版本；同版本号重复注入必须内容一致，否则报错。"""
        added: list[str] = []
        for instrument in instruments:
            known = self._by_product.setdefault(instrument.product, [])
            existing = next(
                (row for row in known if row.rule_version == instrument.rule_version),
                None,
            )
            if existing is not None:
                if existing != instrument:
                    raise RuleVersionConflictError(
                        f"{instrument.product.value} 规则版本 "
                        f"{instrument.rule_version} 内容冲突"
                    )
                continue
            known.append(instrument)
            known.sort(
                key=lambda row: (
                    row.effective_at,
                    row.available_at,
                    row.rule_version,
                )
            )
            added.append(instrument.rule_version)
        return tuple(added)

    def as_of(self, product: Product, at: datetime) -> InstrumentSpec | None:
        """返回该产品在 ``at`` 时点生效的规则版本，取不到返回 None。"""
        latest: InstrumentSpec | None = None
        for instrument in self._by_product.get(product, ()):
            if instrument.available_at > at or instrument.effective_at > at:
                continue
            if latest is None or self._order_key(instrument) >= self._order_key(latest):
                latest = instrument
        if (
            latest is not None
            and latest.expires_at is not None
            and at >= latest.expires_at
        ):
            return None
        return latest

    def versions(self, product: Product) -> tuple[InstrumentSpec, ...]:
        return tuple(self._by_product.get(product, ()))

    @staticmethod
    def _order_key(instrument: InstrumentSpec) -> tuple[datetime, datetime, str]:
        return (
            instrument.effective_at,
            instrument.available_at,
            instrument.rule_version,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SimulatedOrder:
    """执行通道里一笔模拟订单的当前状态。"""

    order_intent_id: str
    decision_id: str
    product: Product
    side: Side
    limit_price: Decimal
    quantity: Decimal
    remaining_quantity: Decimal
    reduce_only: bool
    status: OrderStatus
    active_at: datetime
    expires_at: datetime
    rule_version: str = ""
    restored: bool = False
    last_reason: str = ""

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES or (
            self.status is OrderStatus.CANCEL_PENDING and not self.restored
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmitResult:
    """单笔提交的结果：接受与否、理由、以及本次产生的审计事件。"""

    order_intent_id: str
    accepted: bool
    duplicate: bool = False
    reasons: tuple[str, ...] = ()
    updates: tuple[OrderUpdate, ...] = ()
    fills: tuple[FillEvent, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmissionRequest:
    """批量提交的单笔输入；``snapshot_fingerprint`` 由调用方从审批输入取来。"""

    intent: OrderIntent
    approval: RiskDecision | None
    snapshot_fingerprint: str
    market: MarketSnapshot | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class MatchResult:
    """一次行情事件对在场订单的撮合结果。"""

    fills: tuple[FillEvent, ...] = ()
    updates: tuple[OrderUpdate, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class RestoreResult:
    """从账户快照恢复挂单的结果。"""

    updates: tuple[OrderUpdate, ...] = ()
    adopted: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


def trading_fee(
    *,
    price: Decimal,
    quantity: Decimal,
    contract_multiplier: Decimal,
    fee_rate: Decimal,
) -> Decimal:
    """成交手续费（正数支出）：名义金额 × 费率，买卖双向都从账户扣除。"""
    return price * quantity * contract_multiplier * fee_rate


class SimulatedExecution:
    """按审批单撮合的模拟交易所；所有事件 ID 在同一次回放内可重复生成。"""

    def __init__(
        self, *, config: RiskConfig, instruments: tuple[InstrumentSpec, ...]
    ) -> None:
        if config.execution_latency_ms < 0:
            raise ExecutionError("执行延迟不能为负")
        if config.order_ttl_seconds <= 0:
            raise ExecutionError("订单有效期必须为正")
        if config.fee_rate < ZERO or config.slippage_fraction < ZERO:
            raise ExecutionError("费率与滑点不能为负")
        if not ZERO < config.max_liquidity_fraction <= ONE:
            raise ExecutionError("可成交流动性比例必须落在 (0, 1]")
        self._config = config
        self._config_version = config.config_version
        self._latency = timedelta(milliseconds=config.execution_latency_ms)
        self._ttl = timedelta(seconds=config.order_ttl_seconds)
        self._fee_rate = config.fee_rate
        self._slippage = config.slippage_fraction
        self._liquidity_fraction = config.max_liquidity_fraction
        self._rules = InstrumentBook(instruments)
        self._orders: dict[str, SimulatedOrder] = {}
        self._results: dict[str, SubmitResult] = {}
        self._intent_digests: dict[str, str] = {}
        self._fill_sequences: dict[str, int] = {}
        self._update_sequences: dict[str, int] = {}
        self._quote_fingerprints: dict[str, str] = {}

    # ------------------------------------------------------------------
    # 规则版本
    # ------------------------------------------------------------------
    def update_instruments(
        self, instruments: Iterable[InstrumentSpec]
    ) -> tuple[str, ...]:
        """注入新的合约规则版本（可含未来版本），返回新增的版本号。"""
        return self._rules.update(instruments)

    def instrument_as_of(self, product: Product, at: datetime) -> InstrumentSpec | None:
        """查询某产品在指定时点生效的规则版本。"""
        return self._rules.as_of(product, at)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def open_orders(self) -> tuple[SimulatedOrder, ...]:
        """仍在场内、可继续撮合的订单，按提交顺序排列。"""
        return tuple(order for order in self._orders.values() if order.is_open)

    def pending_orders(self) -> tuple[PendingOrder, ...]:
        """转换为契约里的挂单描述，供账户快照与对账使用。"""
        return tuple(
            PendingOrder(
                order_intent_id=order.order_intent_id,
                product=order.product,
                side=order.side,
                remaining_quantity=order.remaining_quantity,
                limit_price=order.limit_price,
                status=order.status,
                reduce_only=order.reduce_only,
            )
            for order in self._orders.values()
            if order.status in LIVE_STATUSES
        )

    def order(self, order_intent_id: str) -> SimulatedOrder:
        try:
            return self._orders[order_intent_id]
        except KeyError as error:
            raise UnknownOrderError(f"未知订单：{order_intent_id}") from error

    def result(self, order_intent_id: str) -> SubmitResult:
        """按原键查询首次提交的结果，用于重复提交与回放核对。"""
        try:
            return self._results[order_intent_id]
        except KeyError as error:
            raise UnknownOrderError(f"未知订单：{order_intent_id}") from error

    # ------------------------------------------------------------------
    # 提交
    # ------------------------------------------------------------------
    def submit_simulated(
        self,
        intent: OrderIntent,
        approval: RiskDecision | None,
        *,
        snapshot_fingerprint: str,
        now: datetime,
        market: MarketSnapshot | None = None,
    ) -> SubmitResult:
        """校验审批并把订单放进执行通道。

        ``snapshot_fingerprint`` 必须与审批里冻结的关键快照指纹一致；
        ``market`` 只用于补充校验当时的报价，不参与后续成交。没有审批单时
        直接拒绝，不做任何订单登记。
        """
        if approval is None:
            return SubmitResult(
                order_intent_id=intent.order_intent_id,
                accepted=False,
                reasons=("approval_missing",),
            )
        require_utc(now)
        require_utc(intent.created_at)
        require_utc(intent.expires_at)
        require_utc(approval.approved_at)
        require_utc(approval.expires_at)

        digest = intent.digest
        known_digest = self._intent_digests.get(intent.order_intent_id)
        if known_digest is not None:
            if known_digest != digest:
                return SubmitResult(
                    order_intent_id=intent.order_intent_id,
                    accepted=False,
                    duplicate=True,
                    reasons=("duplicate_order_intent_id_conflict",),
                )
            return replace(self._results[intent.order_intent_id], duplicate=True)

        instrument = self._rules.as_of(intent.product, now)
        reasons = self._submission_reasons(
            intent, approval, snapshot_fingerprint, now, market, instrument
        )
        if reasons:
            return SubmitResult(
                order_intent_id=intent.order_intent_id,
                accepted=False,
                reasons=tuple(reasons),
            )

        active_at = max(intent.created_at, now) + self._latency
        expires_at = min(intent.expires_at, approval.expires_at)
        order = SimulatedOrder(
            order_intent_id=intent.order_intent_id,
            decision_id=intent.decision_id,
            product=intent.product,
            side=intent.side,
            limit_price=intent.limit_price,
            quantity=intent.quantity,
            remaining_quantity=intent.quantity,
            reduce_only=intent.reduce_only,
            status=OrderStatus.ACCEPTED,
            active_at=active_at,
            expires_at=expires_at,
            rule_version="" if instrument is None else instrument.rule_version,
        )
        self._orders[order.order_intent_id] = order
        self._intent_digests[order.order_intent_id] = digest
        update = self._make_update(order, OrderStatus.ACCEPTED, now, now)
        result = SubmitResult(
            order_intent_id=order.order_intent_id,
            accepted=True,
            updates=(update,),
        )
        self._results[order.order_intent_id] = result
        return result

    def submit_batch(
        self, requests: tuple[SubmissionRequest, ...], *, now: datetime
    ) -> tuple[SubmitResult, ...]:
        """逐笔独立提交；单笔被拒不影响同批其他订单。"""
        return tuple(
            self.submit_simulated(
                request.intent,
                request.approval,
                snapshot_fingerprint=request.snapshot_fingerprint,
                now=now,
                market=request.market,
            )
            for request in requests
        )

    def _submission_reasons(
        self,
        intent: OrderIntent,
        approval: RiskDecision,
        snapshot_fingerprint: str,
        now: datetime,
        market: MarketSnapshot | None,
        instrument: InstrumentSpec | None,
    ) -> list[str]:
        reasons: list[str] = []
        if approval.verdict is not Verdict.ALLOW:
            reasons.append(f"approval_not_allow:{approval.verdict.value}")
        if approval.decision_id != intent.decision_id:
            reasons.append("approval_decision_id_mismatch")
        if approval.order_intent_id != intent.order_intent_id:
            reasons.append("approval_order_intent_id_mismatch")
        if approval.order_digest != intent.digest:
            reasons.append("approval_order_digest_mismatch")
        if approval.snapshot_fingerprint != snapshot_fingerprint:
            reasons.append("approval_snapshot_fingerprint_mismatch")
        if approval.config_version != self._config_version:
            reasons.append("approval_config_version_mismatch")
        if now < approval.approved_at:
            reasons.append("approval_not_yet_effective")
        if now >= approval.expires_at:
            reasons.append("approval_expired")
        if now < intent.created_at:
            reasons.append("intent_not_yet_created")
        if now >= intent.expires_at:
            reasons.append("intent_expired")
        activate_at = max(intent.created_at, now) + self._latency
        if activate_at >= min(intent.expires_at, approval.expires_at):
            reasons.append("order_expires_before_activation")

        if instrument is None:
            reasons.append("instrument_rules_not_effective")
        else:
            if intent.quantity <= ZERO:
                reasons.append("quantity_not_positive")
            elif not self._aligned(intent.quantity, instrument.quantity_step):
                reasons.append("quantity_not_aligned_to_step")
            if not self._aligned(intent.limit_price, instrument.price_tick):
                reasons.append("price_not_aligned_to_tick")
            notional = (
                intent.quantity * intent.limit_price * instrument.contract_multiplier
            )
            if notional < instrument.min_notional:
                reasons.append("notional_below_minimum")
            if instrument.rule_version not in approval.rule_versions:
                reasons.append("approval_rule_version_mismatch")

        if market is not None:
            if market.product is not intent.product:
                reasons.append("market_product_mismatch")
            if not market.tradable or market.quality != "verified":
                reasons.append("market_not_verified")
            if max(market.available_at, market.event_at) > now:
                reasons.append("market_not_yet_available")
            quote = market.ask if intent.side is Side.BUY else market.bid
            if quote is None:
                reasons.append("market_quote_missing")
        return reasons

    @staticmethod
    def _aligned(value: Decimal, step: Decimal) -> bool:
        if step <= ZERO:
            return False
        return (value / step).to_integral_value() == value / step

    # ------------------------------------------------------------------
    # 撮合
    # ------------------------------------------------------------------
    def on_market(
        self,
        snapshot: MarketSnapshot,
        *,
        now: datetime | None = None,
        position_quantity: Decimal | None = None,
    ) -> MatchResult:
        """处理一个行情事件：同产品订单共享流动性，重复报价幂等。

        ``position_quantity`` 是该产品当时的实际持仓（现货 BTC、永续张数）。
        给出时，现货卖出不超过库存、只减仓订单不超过可减数量。
        """
        require_utc(snapshot.event_at)
        require_utc(snapshot.available_at)
        processing_time = snapshot.available_at if now is None else now
        require_utc(processing_time)
        if max(snapshot.available_at, snapshot.event_at) > processing_time:
            # 报价还没到可用时间：不登记、不消费，等可用后再处理。
            return MatchResult(notes=(f"quote_not_available:{snapshot.snapshot_id}",))
        quote_fingerprint = fingerprint(snapshot)
        known_quote = self._quote_fingerprints.get(snapshot.snapshot_id)
        if known_quote is not None:
            if known_quote != quote_fingerprint:
                raise ExecutionError(f"行情 ID {snapshot.snapshot_id} 对应不同内容")
            return MatchResult(notes=(f"duplicate_quote:{snapshot.snapshot_id}",))
        self._quote_fingerprints[snapshot.snapshot_id] = quote_fingerprint

        fills: list[FillEvent] = []
        updates: list[OrderUpdate] = []
        notes: list[str] = []
        # 同一事件的流动性只发一次，按提交顺序分给同产品的在场订单。
        available_liquidity = (
            ZERO
            if snapshot.liquidity is None
            else snapshot.liquidity * self._liquidity_fraction
        )

        for order in tuple(self._orders.values()):
            if order.product is not snapshot.product or not order.is_open:
                continue
            if snapshot.event_at >= order.expires_at:
                updates.append(self._expire(order, processing_time))
                notes.append(f"expired:{order.order_intent_id}")
                continue
            if snapshot.event_at < order.active_at:
                # 延迟未走完：激活前的报价不参与撮合。
                notes.append(f"before_activation:{order.order_intent_id}")
                continue
            if not snapshot.tradable or snapshot.quality != "verified":
                notes.append(f"quote_not_tradable:{order.order_intent_id}")
                continue
            if snapshot.liquidity is None or snapshot.liquidity <= ZERO:
                notes.append(f"quote_without_liquidity:{order.order_intent_id}")
                continue

            instrument = self._rules.as_of(order.product, snapshot.event_at)
            if instrument is None:
                updates.append(
                    self._expire(order, processing_time, reason="missing_rules")
                )
                notes.append(f"missing_rules:{order.order_intent_id}")
                continue
            if instrument.rule_version != order.rule_version:
                # 规则版本在订单在场期间被替换：拒绝成交，避免用新乘数解释旧单。
                updates.append(
                    self._expire(order, processing_time, reason="rule_version_changed")
                )
                notes.append(f"rule_version_changed:{order.order_intent_id}")
                continue

            quote = snapshot.ask if order.side is Side.BUY else snapshot.bid
            if quote is None or quote <= ZERO:
                notes.append(f"quote_missing:{order.order_intent_id}")
                continue
            price = self._fill_price(order.side, quote, instrument)
            if price <= ZERO or not self._crosses(order, price):
                notes.append(f"limit_not_crossed:{order.order_intent_id}")
                continue
            quantity = self._fill_quantity(order, available_liquidity, instrument)
            quantity, position_note = self._constrain_to_position(
                order, quantity, position_quantity
            )
            step = instrument.quantity_step
            quantity = (quantity / step).to_integral_value(rounding=ROUND_FLOOR) * step
            if quantity <= ZERO:
                notes.append(
                    f"{position_note or 'liquidity_exhausted'}:{order.order_intent_id}"
                )
                continue
            if position_note is not None:
                notes.append(f"{position_note}:{order.order_intent_id}")

            fill = self._make_fill(
                order, quantity, price, instrument, snapshot, processing_time
            )
            fills.append(fill)
            available_liquidity -= quantity
            if position_quantity is not None:
                position_quantity += quantity if order.side is Side.BUY else -quantity
            remaining = order.remaining_quantity - quantity
            if remaining == ZERO:
                status = OrderStatus.FILLED
            elif order.status is OrderStatus.CANCEL_PENDING:
                status = OrderStatus.CANCEL_PENDING
            else:
                status = OrderStatus.PARTIAL
            updated = replace(
                order,
                remaining_quantity=remaining,
                status=status,
                last_reason=f"fill:{snapshot.snapshot_id}",
            )
            self._orders[order.order_intent_id] = updated
            update = self._make_update(
                updated, status, snapshot.event_at, processing_time
            )
            updates.append(update)
        return MatchResult(
            fills=tuple(fills), updates=tuple(updates), notes=tuple(notes)
        )

    def _fill_price(
        self, side: Side, quote: Decimal, instrument: InstrumentSpec
    ) -> Decimal:
        """按滑点把报价变成成交价，并向不利方向对齐到最小价格变动。"""
        if side is Side.BUY:
            raw = quote * (ONE + self._slippage)
            rounding = ROUND_CEILING
        else:
            raw = quote * (ONE - self._slippage)
            rounding = ROUND_FLOOR
        tick = instrument.price_tick
        return (raw / tick).to_integral_value(rounding=rounding) * tick

    @staticmethod
    def _crosses(order: SimulatedOrder, price: Decimal) -> bool:
        if order.side is Side.BUY:
            return price <= order.limit_price
        return price >= order.limit_price

    def _fill_quantity(
        self,
        order: SimulatedOrder,
        available_liquidity: Decimal,
        instrument: InstrumentSpec,
    ) -> Decimal:
        candidate = min(order.remaining_quantity, available_liquidity)
        step = instrument.quantity_step
        if step <= ZERO:
            return candidate
        return (candidate / step).to_integral_value(rounding=ROUND_FLOOR) * step

    @staticmethod
    def _constrain_to_position(
        order: SimulatedOrder,
        quantity: Decimal,
        position_quantity: Decimal | None,
    ) -> tuple[Decimal, str | None]:
        """按实际持仓再约束一次；不提供持仓时不做这层约束。"""
        if position_quantity is None:
            return quantity, None
        if order.product is Product.SPOT and order.side is Side.SELL:
            inventory = max(ZERO, position_quantity)
            if quantity > inventory:
                return min(quantity, inventory), "spot_inventory_capped"
            return quantity, None
        if order.reduce_only:
            reduceable = (
                position_quantity if order.side is Side.SELL else -position_quantity
            )
            available = max(ZERO, reduceable)
            if quantity > available:
                return min(quantity, available), "reduce_only_capped"
        return quantity, None

    def _make_fill(
        self,
        order: SimulatedOrder,
        quantity: Decimal,
        price: Decimal,
        instrument: InstrumentSpec,
        snapshot: MarketSnapshot,
        processing_time: datetime,
    ) -> FillEvent:
        fee = trading_fee(
            price=price,
            quantity=quantity,
            contract_multiplier=instrument.contract_multiplier,
            fee_rate=self._fee_rate,
        )
        return FillEvent(
            event_id=self._next_id("fill", order.order_intent_id, self._fill_sequences),
            order_intent_id=order.order_intent_id,
            decision_id=order.decision_id,
            product=order.product,
            side=order.side,
            quantity=quantity,
            price=price,
            fee=fee,
            event_at=snapshot.event_at,
            booked_at=processing_time,
        )

    # ------------------------------------------------------------------
    # 撤单与到期
    # ------------------------------------------------------------------
    def request_cancel(
        self, order_intent_id: str, *, now: datetime, reason: str = "manual"
    ) -> OrderUpdate:
        """发起撤单：确认前在场订单仍可能成交。"""
        require_utc(now)
        order = self.order(order_intent_id)
        if order.status not in LIVE_STATUSES:
            raise ExecutionError(
                f"订单不可撤：{order_intent_id} 状态 {order.status.value}"
            )
        updated = replace(order, status=OrderStatus.CANCEL_PENDING, last_reason=reason)
        self._orders[order_intent_id] = updated
        update = self._make_update(updated, OrderStatus.CANCEL_PENDING, now, now)
        self._append_update(updated, update)
        return update

    def confirm_cancel(
        self,
        order_intent_id: str,
        *,
        now: datetime,
        confirmation: str = "venue_confirmed",
    ) -> OrderUpdate:
        """交易所确认撤单后终态化为 CANCELED。"""
        require_utc(now)
        order = self.order(order_intent_id)
        if order.status is not OrderStatus.CANCEL_PENDING:
            raise ExecutionError(
                f"订单未在待撤状态：{order_intent_id} 当前 {order.status.value}"
            )
        updated = replace(order, status=OrderStatus.CANCELED, last_reason=confirmation)
        self._orders[order_intent_id] = updated
        update = self._make_update(updated, OrderStatus.CANCELED, now, now)
        self._append_update(updated, update)
        return update

    def expire_orders(self, *, now: datetime) -> tuple[OrderUpdate, ...]:
        """把已过有效期的在场订单终态化为 EXPIRED（待确认恢复的挂单不参与）。"""
        require_utc(now)
        updates: list[OrderUpdate] = []
        for order in tuple(self._orders.values()):
            if order.is_open and now >= order.expires_at:
                updates.append(self._expire(order, now))
        return tuple(updates)

    def _expire(
        self, order: SimulatedOrder, now: datetime, *, reason: str = "expired"
    ) -> OrderUpdate:
        updated = replace(order, status=OrderStatus.EXPIRED, last_reason=reason)
        self._orders[order.order_intent_id] = updated
        update = self._make_update(updated, OrderStatus.EXPIRED, now, now)
        self._append_update(updated, update)
        return update

    # ------------------------------------------------------------------
    # 挂单恢复
    # ------------------------------------------------------------------
    def restore(
        self, account: AccountSnapshot, *, now: datetime | None = None
    ) -> RestoreResult:
        """用账户快照里的挂单恢复执行通道，恢复后先停在待确认状态。

        ``PendingOrder`` 不带创建时间与有效期，若直接按恢复时刻重算生命周期，
        等于把可能已经存在很久的挂单续命，容易造成意外成交。因此恢复的挂单
        统一置为 ``CANCEL_PENDING``（仍计入挂单风险），只有 ``confirm_restore``
        明确确认后才重新开始撮合。
        """
        processing_time = account.available_at if now is None else now
        require_utc(processing_time)
        updates: list[OrderUpdate] = []
        adopted: list[str] = []
        skipped: list[str] = []
        for pending in account.pending_orders:
            if pending.order_intent_id in self._orders:
                skipped.append(f"already_known:{pending.order_intent_id}")
                continue
            instrument = self._rules.as_of(pending.product, processing_time)
            if instrument is None:
                skipped.append(f"missing_rules:{pending.order_intent_id}")
                continue
            if pending.remaining_quantity <= ZERO:
                skipped.append(f"no_remaining:{pending.order_intent_id}")
                continue
            order = SimulatedOrder(
                order_intent_id=pending.order_intent_id,
                decision_id="",
                product=pending.product,
                side=pending.side,
                limit_price=pending.limit_price,
                quantity=pending.remaining_quantity,
                remaining_quantity=pending.remaining_quantity,
                reduce_only=pending.reduce_only,
                status=OrderStatus.CANCEL_PENDING,
                active_at=processing_time,
                expires_at=processing_time + self._ttl,
                rule_version=instrument.rule_version,
                restored=True,
                last_reason="restored_awaiting_confirmation",
            )
            self._orders[order.order_intent_id] = order
            self._intent_digests[order.order_intent_id] = (
                f"restored:{order.order_intent_id}"
            )
            adopted.append(order.order_intent_id)
            update = self._make_update(
                order, order.status, processing_time, processing_time
            )
            updates.append(update)
            self._append_update(order, update)
        return RestoreResult(
            updates=tuple(updates), adopted=tuple(adopted), skipped=tuple(skipped)
        )

    def confirm_restore(
        self, order_intent_id: str, *, now: datetime, reason: str = "confirmed"
    ) -> OrderUpdate:
        """确认恢复的挂单：从确认时刻起重新计时并允许撮合。"""
        require_utc(now)
        order = self.order(order_intent_id)
        if not order.restored or order.status is not OrderStatus.CANCEL_PENDING:
            raise ExecutionError(
                f"订单不在待确认恢复状态：{order_intent_id} 当前 {order.status.value}"
            )
        updated = replace(
            order,
            status=OrderStatus.ACCEPTED,
            active_at=now,
            expires_at=now + self._ttl,
            restored=False,
            last_reason=reason,
        )
        self._orders[order_intent_id] = updated
        update = self._make_update(updated, OrderStatus.ACCEPTED, now, now)
        self._append_update(updated, update)
        return update

    # ------------------------------------------------------------------
    # 事件构造
    # ------------------------------------------------------------------
    def _make_update(
        self,
        order: SimulatedOrder,
        status: OrderStatus,
        event_at: datetime,
        booked_at: datetime,
    ) -> OrderUpdate:
        return OrderUpdate(
            event_id=self._next_id(
                "update", order.order_intent_id, self._update_sequences
            ),
            order_intent_id=order.order_intent_id,
            decision_id=order.decision_id,
            product=order.product,
            status=status,
            remaining_quantity=order.remaining_quantity,
            event_at=event_at,
            booked_at=booked_at,
            reasons=(order.last_reason,) if order.last_reason else (),
        )

    @staticmethod
    def _next_id(kind: str, order_intent_id: str, sequences: dict[str, int]) -> str:
        sequence = sequences.get(order_intent_id, 0) + 1
        sequences[order_intent_id] = sequence
        return f"{kind}:{order_intent_id}:{sequence}"

    def _append_update(self, order: SimulatedOrder, update: OrderUpdate) -> None:
        """把撤单/到期事件补进首次提交结果，方便回放一次性取走全部事件。"""
        previous = self._results.get(order.order_intent_id)
        if previous is None:
            return
        self._results[order.order_intent_id] = replace(
            previous, updates=previous.updates + (update,)
        )
