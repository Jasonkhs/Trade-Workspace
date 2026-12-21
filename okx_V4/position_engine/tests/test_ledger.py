"""账本的单元测试：现金与抵押品、费用、资金费、清算、幂等与对账。"""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from pme.contracts import (
    AccountSnapshot,
    FillEvent,
    FundingEvent,
    InstrumentSpec,
    MarginTier,
    MarketSnapshot,
    Mode,
    OrderStatus,
    PendingOrder,
    Position,
    Product,
    RiskConfig,
    Side,
    require_utc,
)
from pme.ledger import (
    LIQUIDATION_TRIGGERED,
    LIQUIDATION_UNVERIFIABLE,
    EventConflictError,
    Ledger,
    MissingRulesError,
    UnsupportedAccountModeError,
)

T0 = datetime.fromisoformat("2026-01-01T10:00:00Z")


def make_config(**overrides: object) -> RiskConfig:
    values: dict[str, object] = {
        "config_version": "test-config-1",
        "venue": "synthetic",
        "margin_mode": "isolated",
        "configured_perp_leverage": 5,
        "max_gross_exposure": Decimal("1"),
        "max_abs_net_exposure": Decimal("1"),
        "max_directional_btc": Decimal("1"),
        "fixed_risk_fraction": Decimal("0.01"),
        "margin_buffer_fraction": Decimal("0.1"),
        "fee_rate": Decimal("0"),
        "slippage_fraction": Decimal("0"),
        "max_liquidity_fraction": Decimal("1"),
        "max_basis_stress_fraction": Decimal("0.01"),
        "max_market_age_seconds": 30,
        "order_ttl_seconds": 30,
        "execution_latency_ms": 1000,
        "allocations": (),
    }
    values.update(overrides)
    return RiskConfig(**values)


def make_spot_spec(**overrides: object) -> InstrumentSpec:
    values: dict[str, object] = {
        "product": Product.SPOT,
        "rule_version": "spot-1",
        "available_at": T0,
        "effective_at": T0,
        "contract_multiplier": Decimal("1"),
        "price_tick": Decimal("0.1"),
        "quantity_step": Decimal("0.001"),
        "min_notional": Decimal("10"),
        "margin_mode": "cash",
    }
    values.update(overrides)
    return InstrumentSpec(**values)


def make_perp_spec(
    *, maintenance_rate: str = "0.01", with_tiers: bool = True, **overrides: object
) -> InstrumentSpec:
    values: dict[str, object] = {
        "product": Product.PERP,
        "rule_version": "perp-1",
        "available_at": T0,
        "effective_at": T0,
        "contract_multiplier": Decimal("0.01"),
        "price_tick": Decimal("0.1"),
        "quantity_step": Decimal("1"),
        "min_notional": Decimal("10"),
        "margin_mode": "isolated",
        "margin_tiers": (
            MarginTier(
                max_notional=Decimal("10000"),
                max_leverage=30,
                maintenance_rate=Decimal(maintenance_rate),
            ),
        )
        if with_tiers
        else (),
    }
    values.update(overrides)
    return InstrumentSpec(**values)


def make_instruments() -> tuple[InstrumentSpec, ...]:
    return (make_spot_spec(), make_perp_spec())


def make_account(
    *,
    cash: str = "8000",
    collateral: str = "2000",
    equity: str = "10000",
    positions: tuple[Position, ...] = (),
    event_at: datetime = T0,
    **overrides: object,
) -> AccountSnapshot:
    require_utc(event_at)
    values: dict[str, object] = {
        "snapshot_id": "account-0",
        "event_at": event_at,
        "available_at": event_at,
        "equity": Decimal(equity),
        "cash": Decimal(cash),
        "collateral": Decimal(collateral),
        "used_margin": Decimal("0"),
        "available_margin": Decimal(collateral),
        "positions": positions,
    }
    values.update(overrides)
    return AccountSnapshot(**values)


def make_fill(
    *,
    event_id: str,
    product: Product,
    side: Side,
    quantity: str,
    price: str,
    fee: str = "0",
    event_at: datetime = T0 + timedelta(seconds=6),
    booked_at: datetime | None = None,
) -> FillEvent:
    return FillEvent(
        event_id=event_id,
        order_intent_id=f"intent-{event_id}",
        decision_id="decision-1",
        product=product,
        side=side,
        quantity=Decimal(quantity),
        price=Decimal(price),
        fee=Decimal(fee),
        event_at=event_at,
        booked_at=event_at if booked_at is None else booked_at,
    )


def make_market(
    *, mark: str | None = "10000", last: str | None = None, event_at: datetime = T0
) -> MarketSnapshot:
    return MarketSnapshot(
        snapshot_id="quote-1",
        product=Product.PERP,
        event_at=event_at,
        available_at=event_at,
        bid=Decimal("10000"),
        ask=Decimal("10000"),
        mark=None if mark is None else Decimal(mark),
        index=Decimal("10000"),
        liquidity=Decimal("100"),
        last=None if last is None else Decimal(last),
    )


def make_ledger(
    *,
    account: AccountSnapshot | None = None,
    instruments: tuple[InstrumentSpec, ...] | None = None,
    maintenance_rate: str = "0.01",
    with_tiers: bool = True,
    **config_overrides: object,
) -> Ledger:
    return Ledger(
        initial=make_account() if account is None else account,
        instruments=(
            make_spot_spec(),
            make_perp_spec(maintenance_rate=maintenance_rate, with_tiers=with_tiers),
        )
        if instruments is None
        else instruments,
        config=make_config(**config_overrides),
    )


class SpotAndPerpAccountingTest(unittest.TestCase):
    def test_spot_buy_moves_cash_and_sets_average_entry(self):
        ledger = make_ledger()
        ledger.apply(
            make_fill(
                event_id="fill-1",
                product=Product.SPOT,
                side=Side.BUY,
                quantity="0.1",
                price="10000",
            )
        )
        position = ledger.position(Product.SPOT)
        self.assertEqual(position.quantity, Decimal("0.1"))
        self.assertEqual(position.average_entry, Decimal("10000"))
        self.assertEqual(ledger.cash, Decimal("7000"))

    def test_perp_open_only_occupies_margin(self):
        ledger = make_ledger()
        ledger.apply(
            make_fill(
                event_id="fill-1",
                product=Product.PERP,
                side=Side.BUY,
                quantity="10",
                price="10000",
            )
        )
        self.assertEqual(ledger.collateral, Decimal("2000"))
        self.assertEqual(ledger.position(Product.PERP).quantity, Decimal("10"))
        account = ledger.snapshot(
            snapshot_id="state-1",
            event_at=T0,
            marks={Product.PERP: Decimal("10000")},
        )
        self.assertEqual(account.used_margin, Decimal("200"))
        self.assertEqual(account.equity, Decimal("10000"))
        self.assertEqual(account.available_margin, Decimal("1800"))

    def test_fee_is_a_positive_cost_for_buy_and_sell(self):
        ledger = make_ledger()
        ledger.apply(
            make_fill(
                event_id="fill-buy",
                product=Product.SPOT,
                side=Side.BUY,
                quantity="0.01",
                price="10000",
                fee="1",
            )
        )
        self.assertEqual(ledger.cash, Decimal("7899"))
        self.assertEqual(ledger.fees_paid, Decimal("1"))
        ledger.apply(
            make_fill(
                event_id="fill-sell",
                product=Product.SPOT,
                side=Side.SELL,
                quantity="0.01",
                price="10000",
                fee="1",
                event_at=T0 + timedelta(seconds=7),
            )
        )
        # 卖出仍付出费用：收回 100 USDT 再扣 1。
        self.assertEqual(ledger.cash, Decimal("7998"))
        self.assertEqual(ledger.fees_paid, Decimal("2"))

    def test_realized_pnl_uses_fill_prices_only(self):
        ledger = make_ledger(slippage_fraction=Decimal("0.01"))
        ledger.apply(
            make_fill(
                event_id="fill-1",
                product=Product.SPOT,
                side=Side.BUY,
                quantity="0.1",
                price="10000",
            )
        )
        ledger.apply(
            make_fill(
                event_id="fill-2",
                product=Product.SPOT,
                side=Side.SELL,
                quantity="0.1",
                price="10500",
                event_at=T0 + timedelta(seconds=10),
            )
        )
        self.assertEqual(ledger.realized_pnl, Decimal("50"))
        self.assertEqual(ledger.cash, Decimal("8050"))
        self.assertEqual(ledger.position(Product.SPOT).quantity, Decimal("0"))


class FundingTest(unittest.TestCase):
    def test_funding_uses_position_at_effective_time_with_late_booking(self):
        ledger = make_ledger()
        ledger.apply(
            make_fill(
                event_id="fill-1",
                product=Product.PERP,
                side=Side.BUY,
                quantity="10",
                price="10000",
                event_at=T0 + timedelta(minutes=20),
                booked_at=T0 + timedelta(minutes=40),
            )
        )
        ledger.apply(
            FundingEvent(
                event_id="funding-1",
                effective_at=T0 + timedelta(minutes=30),
                booked_at=T0 + timedelta(minutes=45),
                mark=Decimal("10000"),
                rate=Decimal("0.001"),
            )
        )
        self.assertEqual(ledger.funding_cash_flow, Decimal("-1"))
        self.assertEqual(ledger.collateral, Decimal("1999"))

    def test_funding_after_position_closed_pays_nothing(self):
        ledger = make_ledger()
        ledger.apply(
            make_fill(
                event_id="fill-1",
                product=Product.PERP,
                side=Side.BUY,
                quantity="10",
                price="10000",
                event_at=T0 + timedelta(minutes=10),
            )
        )
        ledger.apply(
            make_fill(
                event_id="fill-2",
                product=Product.PERP,
                side=Side.SELL,
                quantity="10",
                price="10000",
                event_at=T0 + timedelta(minutes=20),
            )
        )
        ledger.apply(
            FundingEvent(
                event_id="funding-1",
                effective_at=T0 + timedelta(minutes=30),
                booked_at=T0 + timedelta(minutes=30),
                mark=Decimal("10000"),
                rate=Decimal("0.001"),
            )
        )
        self.assertEqual(ledger.funding_cash_flow, Decimal("0"))


class IdempotencyTest(unittest.TestCase):
    def setUp(self):
        self.ledger = make_ledger()
        self.fill = make_fill(
            event_id="fill-1",
            product=Product.SPOT,
            side=Side.BUY,
            quantity="0.1",
            price="10000",
        )

    def test_duplicate_event_is_skipped(self):
        first = self.ledger.apply(self.fill)
        second = self.ledger.apply(self.fill)
        self.assertTrue(first.applied)
        self.assertFalse(second.applied)
        self.assertTrue(second.duplicate)
        self.assertEqual(self.ledger.cash, Decimal("7000"))

    def test_same_id_with_different_content_is_rejected(self):
        self.ledger.apply(self.fill)
        with self.assertRaises(EventConflictError):
            self.ledger.apply(
                make_fill(
                    event_id="fill-1",
                    product=Product.SPOT,
                    side=Side.BUY,
                    quantity="0.2",
                    price="10000",
                )
            )


class LiquidationTest(unittest.TestCase):
    def setUp(self):
        self.account = make_account(
            cash="0",
            collateral="100",
            equity="100",
            positions=(
                Position(
                    product=Product.PERP,
                    quantity=Decimal("100"),
                    average_entry=Decimal("1000"),
                ),
            ),
        )
        maintenance_rate = Decimal("50") / Decimal("940")
        self.ledger = make_ledger(
            account=self.account, maintenance_rate=str(maintenance_rate)
        )

    def test_mark_price_triggers_even_when_last_price_is_higher(self):
        event = self.ledger.liquidation_check(
            event_id="liquidation-1",
            snapshot=make_market(mark="940", last="1050"),
            now=T0,
        )
        self.assertIsNotNone(event)
        self.assertEqual(event.status, LIQUIDATION_TRIGGERED)
        self.assertEqual(event.mark, Decimal("940"))
        self.assertEqual(event.position_equity, Decimal("40"))
        self.assertEqual(event.maintenance_margin, Decimal("50"))

    def test_liquidation_closes_position_and_charges_fee(self):
        ledger = make_ledger(
            account=self.account, maintenance_rate="0.05", fee_rate=Decimal("0.01")
        )
        event = ledger.liquidation_check(
            event_id="liquidation-1",
            snapshot=make_market(mark="940", last="1050"),
            now=T0,
        )
        ledger.apply(event)
        self.assertEqual(ledger.fees_paid, Decimal("9.4"))
        self.assertEqual(ledger.collateral, Decimal("30.6"))
        self.assertEqual(ledger.position(Product.PERP).quantity, Decimal("0"))

    def test_healthy_mark_does_not_liquidate(self):
        event = self.ledger.liquidation_check(
            event_id="liquidation-1",
            snapshot=make_market(mark="1000", last="1050"),
            now=T0,
        )
        self.assertIsNone(event)

    def test_missing_mark_is_unverifiable_and_halts(self):
        event = self.ledger.liquidation_check(
            event_id="liquidation-1", snapshot=make_market(mark=None), now=T0
        )
        self.assertEqual(event.status, LIQUIDATION_UNVERIFIABLE)
        self.ledger.apply(event)
        self.assertEqual(self.ledger.mode, Mode.HALT)

    def test_trusted_reconciliation_can_resolve_missing_mark_without_rewriting_history(
        self,
    ):
        event = self.ledger.liquidation_check(
            event_id="mark-gap", snapshot=make_market(mark=None), now=T0
        )
        self.ledger.apply(event)
        marks = {Product.PERP: Decimal("1000")}
        self.assertEqual(
            self.ledger.reconcile(self.account, marks=marks).mode, Mode.HALT
        )
        self.assertEqual(
            self.ledger.reconcile(self.account, marks=marks, trusted=True).mode,
            Mode.NORMAL,
        )
        self.assertTrue(self.ledger.apply(event).duplicate)
        self.assertEqual(event.status, LIQUIDATION_UNVERIFIABLE)

    def test_missing_margin_rules_is_unverifiable_and_halts(self):
        ledger = make_ledger(account=self.account, with_tiers=False)
        event = ledger.liquidation_check(
            event_id="liquidation-1", snapshot=make_market(mark="940"), now=T0
        )
        self.assertEqual(event.status, LIQUIDATION_UNVERIFIABLE)
        self.assertEqual(event.reason, "missing_margin_rules")
        ledger.apply(event)
        self.assertEqual(ledger.mode, Mode.HALT)

    def test_isolated_margin_uses_position_margin_not_whole_collateral(self):
        account = make_account(
            cash="0",
            collateral="2000",
            equity="2000",
            positions=(
                Position(
                    product=Product.PERP,
                    quantity=Decimal("100"),
                    average_entry=Decimal("1000"),
                ),
            ),
        )
        ledger = make_ledger(account=account, maintenance_rate="0.05")
        # 该腿初始保证金 = 1000 / 5 = 200；标记 800 时浮亏 200，逐仓权益归零。
        # 若按账户全部抵押品 2000 判定则不会触发，因此这条用例锁定了取值口径。
        event = ledger.liquidation_check(
            event_id="liquidation-1", snapshot=make_market(mark="800"), now=T0
        )
        self.assertIsNotNone(event)
        self.assertEqual(event.status, LIQUIDATION_TRIGGERED)


class FundingAndLeverageAcceptanceTest(unittest.TestCase):
    def test_ledger_uses_the_correct_margin_tier_even_if_input_is_unsorted(self):
        perpetual = make_perp_spec(
            margin_tiers=(
                MarginTier(
                    max_notional=Decimal("10000"),
                    max_leverage=5,
                    maintenance_rate=Decimal("0.02"),
                ),
                MarginTier(
                    max_notional=Decimal("1000"),
                    max_leverage=10,
                    maintenance_rate=Decimal("0.01"),
                ),
            )
        )
        initial = make_account(
            positions=(
                Position(
                    product=Product.PERP,
                    quantity=Decimal("6"),
                    average_entry=Decimal("10000"),
                ),
            )
        )
        ledger = make_ledger(
            account=initial,
            instruments=(make_spot_spec(), perpetual),
            configured_perp_leverage=10,
        )
        snapshot = ledger.snapshot(
            snapshot_id="tier-test", event_at=T0, marks={Product.PERP: Decimal("10000")}
        )
        self.assertEqual(snapshot.used_margin, Decimal("60"))

    def test_positive_funding_credits_short_and_fill_fee_is_a_cost(self):
        ledger = make_ledger()
        trade = make_fill(
            event_id="short",
            product=Product.PERP,
            side=Side.SELL,
            quantity="1",
            price="10000",
            fee="1",
        )
        ledger.apply(trade)
        self.assertEqual(ledger.collateral, Decimal("1999"))
        self.assertEqual(ledger.fees_paid, Decimal("1"))
        at = trade.event_at + timedelta(seconds=1)
        funding = FundingEvent(
            event_id="funding-short",
            effective_at=at,
            booked_at=at,
            mark=Decimal("10000"),
            rate=Decimal("0.01"),
        )
        ledger.apply(funding)
        self.assertTrue(ledger.apply(funding).duplicate)
        self.assertEqual(ledger.funding_cash_flow, Decimal("1"))
        self.assertEqual(ledger.collateral, Decimal("2000"))

    def test_1x_and_30x_change_margin_but_not_exposure_or_pnl(self):
        position = Position(
            product=Product.PERP, quantity=Decimal("6"), average_entry=Decimal("10000")
        )
        initial = make_account(
            cash="0", collateral="1000", equity="1000", positions=(position,)
        )
        for leverage, expected_margin in ((1, Decimal("600")), (30, Decimal("20"))):
            with self.subTest(leverage=leverage):
                ledger = make_ledger(account=initial, configured_perp_leverage=leverage)
                start = ledger.snapshot(
                    snapshot_id="start",
                    event_at=T0,
                    marks={Product.PERP: Decimal("10000")},
                )
                self.assertEqual(start.used_margin, expected_margin)
                notional = position.quantity * Decimal("0.01") * Decimal("10000")
                self.assertEqual(notional / start.equity, Decimal("0.6"))
                later = ledger.state(
                    snapshot_id="up-1pct",
                    event_at=T0 + timedelta(seconds=1),
                    marks={Product.PERP: Decimal("10100")},
                )
                self.assertEqual(later.unrealized_pnl, Decimal("6"))


class InstrumentVersionTest(unittest.TestCase):
    def test_multiplier_is_bound_to_each_event_time(self):
        later = make_perp_spec(
            rule_version="perp-2",
            contract_multiplier=Decimal("0.02"),
            available_at=T0 + timedelta(minutes=30),
            effective_at=T0 + timedelta(minutes=30),
        )
        ledger = make_ledger(instruments=(make_spot_spec(), make_perp_spec(), later))
        ledger.apply(
            make_fill(
                event_id="open",
                product=Product.PERP,
                side=Side.BUY,
                quantity="10",
                price="10000",
                event_at=T0 + timedelta(minutes=10),
            )
        )
        ledger.apply(
            make_fill(
                event_id="close",
                product=Product.PERP,
                side=Side.SELL,
                quantity="10",
                price="11000",
                event_at=T0 + timedelta(minutes=40),
            )
        )
        # 开仓用 0.01 的乘数，平仓用 0.02 的乘数：(11000 − 10000) × 10 × 0.02。
        self.assertEqual(ledger.realized_pnl, Decimal("200"))
        self.assertEqual(ledger.collateral, Decimal("2200"))

    def test_update_instruments_adds_version_selectable_by_time(self):
        ledger = make_ledger()
        later = make_perp_spec(
            rule_version="perp-2",
            available_at=T0 + timedelta(hours=1),
            effective_at=T0 + timedelta(hours=1),
        )
        self.assertEqual(ledger.update_instruments((later,)), ("perp-2",))
        self.assertEqual(
            ledger.instrument_as_of(Product.PERP, T0).rule_version, "perp-1"
        )
        self.assertEqual(
            ledger.instrument_as_of(Product.PERP, T0 + timedelta(hours=2)).rule_version,
            "perp-2",
        )

    def test_event_without_rules_is_rejected(self):
        ledger = make_ledger(account=make_account(event_at=T0 - timedelta(hours=2)))
        with self.assertRaises(MissingRulesError):
            ledger.apply(
                make_fill(
                    event_id="early",
                    product=Product.PERP,
                    side=Side.BUY,
                    quantity="10",
                    price="10000",
                    event_at=T0 - timedelta(hours=1),
                )
            )


class RollbackTest(unittest.TestCase):
    def test_failed_rebuild_rolls_back_registration_and_state(self):
        ledger = make_ledger(account=make_account(event_at=T0 - timedelta(hours=2)))
        ledger.apply(
            make_fill(
                event_id="good",
                product=Product.SPOT,
                side=Side.BUY,
                quantity="0.1",
                price="10000",
            )
        )
        cash_before = ledger.cash
        with self.assertRaises(MissingRulesError):
            ledger.apply(
                make_fill(
                    event_id="early",
                    product=Product.PERP,
                    side=Side.BUY,
                    quantity="10",
                    price="10000",
                    event_at=T0 - timedelta(hours=1),
                )
            )
        self.assertEqual(ledger.cash, cash_before)
        self.assertEqual(ledger.position(Product.PERP).quantity, Decimal("0"))
        # 同一个事件 ID 换成合法内容仍能入账，说明失败登记已回滚。
        ledger.apply(
            make_fill(
                event_id="early",
                product=Product.PERP,
                side=Side.BUY,
                quantity="10",
                price="10000",
            )
        )
        self.assertEqual(ledger.position(Product.PERP).quantity, Decimal("10"))


class ModeGovernanceTest(unittest.TestCase):
    def test_initial_halt_requires_trusted_reconcile(self):
        ledger = make_ledger(account=make_account(mode=Mode.HALT))
        self.assertEqual(ledger.mode, Mode.HALT)
        observed = make_account()
        self.assertEqual(ledger.reconcile(observed).mode, Mode.HALT)
        self.assertEqual(ledger.reconcile(observed, trusted=True).mode, Mode.NORMAL)

    def test_initial_reduce_only_survives_untrusted_reconcile(self):
        ledger = make_ledger(account=make_account(mode=Mode.REDUCE_ONLY))
        self.assertEqual(ledger.mode, Mode.REDUCE_ONLY)
        observed = make_account()
        self.assertEqual(ledger.reconcile(observed).mode, Mode.REDUCE_ONLY)
        self.assertEqual(ledger.reconcile(observed, trusted=True).mode, Mode.NORMAL)

    def test_initial_recovery_clears_after_successful_reconcile(self):
        ledger = make_ledger(account=make_account(mode=Mode.RECOVERY, reconciled=False))
        self.assertEqual(ledger.mode, Mode.RECOVERY)
        self.assertEqual(ledger.reconcile(make_account()).mode, Mode.NORMAL)

    def test_reconcile_checks_order_status_and_reduce_only(self):
        ledger = make_ledger()
        expected = PendingOrder(
            order_intent_id="order-1",
            product=Product.SPOT,
            side=Side.BUY,
            remaining_quantity=Decimal("0.1"),
            limit_price=Decimal("10000"),
            status=OrderStatus.ACCEPTED,
        )
        status_mismatch = make_account(
            pending_orders=(replace(expected, status=OrderStatus.PARTIAL),)
        )
        account = ledger.reconcile(status_mismatch, pending_orders=(expected,))
        self.assertEqual(account.mode, Mode.RECOVERY)
        self.assertTrue(
            any("状态" in item for item in account.reconciliation_differences)
        )

        flag_mismatch = make_account(
            pending_orders=(replace(expected, reduce_only=True),)
        )
        account = ledger.reconcile(flag_mismatch, pending_orders=(expected,))
        self.assertTrue(
            any("只减仓" in item for item in account.reconciliation_differences)
        )


class SnapshotAndReconcileTest(unittest.TestCase):
    def test_replay_equity_matches_acceptance_example(self):
        ledger = make_ledger()
        ledger.apply(
            make_fill(
                event_id="fill-spot-open",
                product=Product.SPOT,
                side=Side.BUY,
                quantity="0.1",
                price="10000",
                event_at=T0 + timedelta(seconds=6),
            )
        )
        ledger.apply(
            make_fill(
                event_id="fill-perp-open",
                product=Product.PERP,
                side=Side.BUY,
                quantity="10",
                price="10000",
                event_at=T0 + timedelta(seconds=7),
            )
        )
        ledger.apply(
            FundingEvent(
                event_id="funding-1",
                effective_at=T0 + timedelta(minutes=30),
                booked_at=T0 + timedelta(minutes=30),
                mark=Decimal("10000"),
                rate=Decimal("0.001"),
            )
        )
        marks = {Product.SPOT: Decimal("10000"), Product.PERP: Decimal("10000")}
        account = ledger.snapshot(
            snapshot_id="state-1", event_at=T0 + timedelta(minutes=31), marks=marks
        )
        self.assertEqual(account.equity, Decimal("9999"))
        self.assertEqual(account.cash, Decimal("7000"))
        self.assertEqual(account.collateral, Decimal("1999"))

        for event_id, product, side, quantity in (
            ("fill-spot-close", Product.SPOT, Side.SELL, "0.1"),
            ("fill-perp-close", Product.PERP, Side.SELL, "10"),
        ):
            ledger.apply(
                make_fill(
                    event_id=event_id,
                    product=product,
                    side=side,
                    quantity=quantity,
                    price="10000",
                    event_at=T0 + timedelta(hours=1),
                )
            )
        final = ledger.snapshot(
            snapshot_id="state-2",
            event_at=T0 + timedelta(hours=1, seconds=1),
            marks=marks,
        )
        self.assertEqual(final.equity, Decimal("9999"))
        self.assertEqual(final.cash, Decimal("8000"))
        self.assertEqual(final.collateral, Decimal("1999"))
        self.assertEqual(final.positions, ())

    def test_reconciliation_enters_recovery_then_normal(self):
        ledger = make_ledger()
        ledger.apply(
            make_fill(
                event_id="fill-1",
                product=Product.SPOT,
                side=Side.BUY,
                quantity="0.1",
                price="10000",
            )
        )
        marks = {Product.SPOT: Decimal("10000")}
        observed_at = T0 + timedelta(seconds=7)
        mismatched = make_account(cash="7999", event_at=observed_at)
        recovery = ledger.reconcile(mismatched, marks=marks)
        self.assertEqual(recovery.mode, Mode.RECOVERY)
        self.assertFalse(recovery.reconciled)
        self.assertTrue(recovery.reconciliation_differences)

        matched = make_account(
            cash="7000",
            event_at=observed_at,
            positions=(
                Position(
                    product=Product.SPOT,
                    quantity=Decimal("0.1"),
                    average_entry=Decimal("10000"),
                ),
            ),
        )
        normal = ledger.reconcile(matched, marks=marks)
        self.assertEqual(normal.mode, Mode.NORMAL)
        self.assertTrue(normal.reconciled)
        self.assertEqual(normal.reconciliation_differences, ())

    def test_reconciliation_checks_pending_orders(self):
        ledger = make_ledger()
        observed = make_account(
            pending_orders=(
                PendingOrder(
                    order_intent_id="order-1",
                    product=Product.SPOT,
                    side=Side.BUY,
                    remaining_quantity=Decimal("0.1"),
                    limit_price=Decimal("10000"),
                ),
            )
        )
        account = ledger.reconcile(observed)
        self.assertEqual(account.mode, Mode.RECOVERY)


class AccountModeTest(unittest.TestCase):
    def test_unsupported_margin_mode_is_rejected(self):
        with self.assertRaises(UnsupportedAccountModeError):
            make_ledger(margin_mode="cross")

    def test_liquidation_check_requires_perp_market(self):
        ledger = make_ledger(
            account=make_account(
                positions=(
                    Position(
                        product=Product.PERP,
                        quantity=Decimal("10"),
                        average_entry=Decimal("10000"),
                    ),
                )
            )
        )
        spot_market = MarketSnapshot(
            snapshot_id="spot-quote",
            product=Product.SPOT,
            event_at=T0,
            available_at=T0,
            bid=Decimal("10000"),
            ask=Decimal("10000"),
            mark=Decimal("10000"),
            index=Decimal("10000"),
            liquidity=Decimal("1"),
        )
        with self.assertRaises(ValueError):
            ledger.liquidation_check(
                event_id="liquidation-1", snapshot=spot_market, now=T0
            )


if __name__ == "__main__":
    unittest.main()
