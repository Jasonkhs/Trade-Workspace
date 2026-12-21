"""执行通道的单元测试：审批、延迟、共享流动性、幂等、撤单、到期与规则版本。"""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from pme.contracts import (
    AccountSnapshot,
    InstrumentSpec,
    MarginTier,
    MarketSnapshot,
    OrderIntent,
    OrderStatus,
    PendingOrder,
    Product,
    RiskConfig,
    RiskDecision,
    Side,
    Verdict,
)
from pme.execution import (
    ExecutionError,
    InstrumentBook,
    RuleVersionConflictError,
    SimulatedExecution,
    trading_fee,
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


def make_perp_spec(**overrides: object) -> InstrumentSpec:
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
                maintenance_rate=Decimal("0.01"),
            ),
        ),
    }
    values.update(overrides)
    return InstrumentSpec(**values)


def make_instruments() -> tuple[InstrumentSpec, ...]:
    return (make_spot_spec(), make_perp_spec())


def make_market(
    *,
    product: Product = Product.SPOT,
    snapshot_id: str = "quote-1",
    event_at: datetime = T0,
    available_at: datetime | None = None,
    bid: str | None = "10000",
    ask: str | None = "10000",
    liquidity: str | None = "1",
    **overrides: object,
) -> MarketSnapshot:
    values: dict[str, object] = {
        "snapshot_id": snapshot_id,
        "product": product,
        "event_at": event_at,
        "available_at": event_at if available_at is None else available_at,
        "bid": None if bid is None else Decimal(bid),
        "ask": None if ask is None else Decimal(ask),
        "mark": Decimal("10000"),
        "index": Decimal("10000"),
        "liquidity": None if liquidity is None else Decimal(liquidity),
    }
    values.update(overrides)
    return MarketSnapshot(**values)


def make_intent(
    *,
    quantity: str = "0.1",
    limit_price: str = "10000",
    side: Side = Side.BUY,
    product: Product = Product.SPOT,
    created_at: datetime = T0,
    expires_at: datetime | None = None,
    decision_id: str = "decision-1",
    order_intent_id: str = "decision-1:BTC-USDT:buy:0",
    reduce_only: bool = False,
) -> OrderIntent:
    return OrderIntent(
        decision_id=decision_id,
        order_intent_id=order_intent_id,
        product=product,
        side=side,
        quantity=Decimal(quantity),
        limit_price=Decimal(limit_price),
        reduce_only=reduce_only,
        created_at=created_at,
        expires_at=created_at + timedelta(seconds=30)
        if expires_at is None
        else expires_at,
    )


def make_approval(
    intent: OrderIntent,
    *,
    verdict: Verdict = Verdict.ALLOW,
    approved_at: datetime = T0,
    expires_at: datetime | None = None,
    snapshot_fingerprint: str = "snapshot-1",
    spot_rule: str = "spot-1",
    perp_rule: str = "perp-1",
    **overrides: object,
) -> RiskDecision:
    values: dict[str, object] = {
        "verdict": verdict,
        "reasons": (),
        "decision_id": intent.decision_id,
        "order_intent_id": intent.order_intent_id,
        "order_digest": intent.digest,
        "snapshot_fingerprint": snapshot_fingerprint,
        "config_version": "test-config-1",
        "rule_versions": (
            "test-risk-1",
            spot_rule if intent.product is Product.SPOT else perp_rule,
        ),
        "approved_at": approved_at,
        "expires_at": approved_at + timedelta(seconds=30)
        if expires_at is None
        else expires_at,
    }
    values.update(overrides)
    return RiskDecision(**values)


def make_engine(
    *,
    instruments: tuple[InstrumentSpec, ...] | None = None,
    **config_overrides: object,
) -> SimulatedExecution:
    return SimulatedExecution(
        config=make_config(**config_overrides),
        instruments=make_instruments() if instruments is None else instruments,
    )


class FeeTest(unittest.TestCase):
    def test_fee_is_an_expense_for_both_sides(self):
        long_fee = trading_fee(
            price=Decimal("10000"),
            quantity=Decimal("0.01"),
            contract_multiplier=Decimal("1"),
            fee_rate=Decimal("0.01"),
        )
        short_fee = trading_fee(
            price=Decimal("10000"),
            quantity=Decimal("0.01"),
            contract_multiplier=Decimal("1"),
            fee_rate=Decimal("0.01"),
        )
        self.assertEqual(long_fee, Decimal("1"))
        self.assertEqual(short_fee, Decimal("1"))
        self.assertGreater(long_fee, 0)
        self.assertGreater(short_fee, 0)


class SubmitValidationTest(unittest.TestCase):
    def setUp(self):
        self.engine = make_engine()
        self.intent = make_intent()
        self.approval = make_approval(self.intent)

    def submit(self, **overrides: object):
        arguments = {
            "intent": self.intent,
            "approval": self.approval,
            "snapshot_fingerprint": "snapshot-1",
            "now": T0,
        }
        arguments.update(overrides)
        return self.engine.submit_simulated(**arguments)

    def test_accepts_matching_approval(self):
        result = self.submit()
        self.assertTrue(result.accepted)
        self.assertEqual(result.reasons, ())
        self.assertEqual(
            self.engine.order(self.intent.order_intent_id).remaining_quantity,
            Decimal("0.1"),
        )

    def test_rejects_missing_approval(self):
        result = self.engine.submit_simulated(
            self.intent, None, snapshot_fingerprint="snapshot-1", now=T0
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reasons, ("approval_missing",))
        self.assertEqual(self.engine.open_orders(), ())

    def test_rejects_non_allow_verdict(self):
        approval = make_approval(self.intent, verdict=Verdict.REJECT)
        result = self.submit(approval=approval)
        self.assertFalse(result.accepted)
        self.assertIn("approval_not_allow:reject", result.reasons)

    def test_rejects_decision_and_intent_id_mismatch(self):
        approval = make_approval(self.intent, decision_id="other-decision")
        result = self.submit(approval=approval)
        self.assertFalse(result.accepted)
        self.assertIn("approval_decision_id_mismatch", result.reasons)

        approval = make_approval(self.intent, order_intent_id="other-intent")
        result = self.submit(approval=approval)
        self.assertIn("approval_order_intent_id_mismatch", result.reasons)

    def test_rejects_content_digest_mismatch(self):
        tampered = replace(self.intent, quantity=Decimal("0.2"))
        result = self.submit(intent=tampered)
        self.assertFalse(result.accepted)
        self.assertIn("approval_order_digest_mismatch", result.reasons)

    def test_rejects_snapshot_fingerprint_mismatch(self):
        result = self.submit(snapshot_fingerprint="snapshot-2")
        self.assertFalse(result.accepted)
        self.assertIn("approval_snapshot_fingerprint_mismatch", result.reasons)

    def test_rejects_expired_approval(self):
        result = self.submit(now=T0 + timedelta(seconds=31))
        self.assertFalse(result.accepted)
        self.assertIn("approval_expired", result.reasons)

    def test_rejects_unaligned_quantity(self):
        intent = make_intent(quantity="0.1005")
        approval = make_approval(intent)
        result = self.submit(intent=intent, approval=approval)
        self.assertFalse(result.accepted)
        self.assertIn("quantity_not_aligned_to_step", result.reasons)

    def test_rejects_when_no_rules_effective_yet(self):
        engine = make_engine(
            instruments=(make_spot_spec(available_at=T0 + timedelta(hours=1)),)
        )
        result = engine.submit_simulated(
            self.intent,
            self.approval,
            snapshot_fingerprint="snapshot-1",
            now=T0,
        )
        self.assertFalse(result.accepted)
        self.assertIn("instrument_rules_not_effective", result.reasons)

    def test_duplicate_submission_returns_original_result(self):
        first = self.submit()
        second = self.submit()
        self.assertTrue(second.duplicate)
        self.assertEqual(second.updates, first.updates)
        self.assertEqual(len(self.engine.open_orders()), 1)

    def test_same_id_with_different_content_is_rejected(self):
        self.submit()
        changed = replace(self.intent, quantity=Decimal("0.2"))
        result = self.submit(intent=changed)
        self.assertFalse(result.accepted)
        self.assertTrue(result.duplicate)
        self.assertEqual(result.reasons, ("duplicate_order_intent_id_conflict",))


class MatchingTest(unittest.TestCase):
    def setUp(self):
        self.engine = make_engine()
        self.intent = make_intent()
        self.engine.submit_simulated(
            self.intent,
            make_approval(self.intent),
            snapshot_fingerprint="snapshot-1",
            now=T0,
        )

    def test_quote_before_latency_never_fills(self):
        quote = make_market(event_at=T0 + timedelta(milliseconds=500))
        result = self.engine.on_market(quote)
        self.assertEqual(result.fills, ())
        self.assertIn(f"before_activation:{self.intent.order_intent_id}", result.notes)

    def test_partial_fills_follow_quote_liquidity(self):
        first = self.engine.on_market(
            make_market(
                snapshot_id="part-1",
                event_at=T0 + timedelta(seconds=1),
                liquidity="0.04",
            )
        )
        self.assertEqual([fill.quantity for fill in first.fills], [Decimal("0.04")])
        self.assertEqual(first.updates[0].status, OrderStatus.PARTIAL)
        self.assertEqual(first.updates[0].remaining_quantity, Decimal("0.06"))

        second = self.engine.on_market(
            make_market(
                snapshot_id="part-2",
                event_at=T0 + timedelta(seconds=2),
                liquidity="1",
            )
        )
        self.assertEqual([fill.quantity for fill in second.fills], [Decimal("0.06")])
        self.assertEqual(second.updates[0].status, OrderStatus.FILLED)
        self.assertEqual(
            self.engine.order(self.intent.order_intent_id).remaining_quantity,
            Decimal("0"),
        )

    def test_liquidity_is_shared_between_orders(self):
        first = make_intent(order_intent_id="order-1", quantity="0.1")
        second = make_intent(order_intent_id="order-2", quantity="0.1")
        engine = make_engine()
        for intent in (first, second):
            engine.submit_simulated(
                intent,
                make_approval(intent),
                snapshot_fingerprint="snapshot-1",
                now=T0,
            )
        result = engine.on_market(
            make_market(event_at=T0 + timedelta(seconds=1), liquidity="0.1")
        )
        self.assertEqual([fill.order_intent_id for fill in result.fills], ["order-1"])
        self.assertEqual([fill.quantity for fill in result.fills], [Decimal("0.1")])
        self.assertIn("liquidity_exhausted:order-2", result.notes)

    def test_duplicate_quote_is_idempotent(self):
        quote = make_market(event_at=T0 + timedelta(seconds=1), liquidity="0.04")
        first = self.engine.on_market(quote)
        second = self.engine.on_market(quote)
        self.assertEqual(len(first.fills), 1)
        self.assertEqual(second.fills, ())
        self.assertEqual(second.notes, ("duplicate_quote:quote-1",))
        self.assertEqual(
            self.engine.order(self.intent.order_intent_id).remaining_quantity,
            Decimal("0.06"),
        )

    def test_unavailable_quote_is_not_consumed(self):
        quote = make_market(
            event_at=T0 + timedelta(seconds=1),
            available_at=T0 + timedelta(seconds=2),
            liquidity="0.04",
        )
        early = self.engine.on_market(quote, now=T0 + timedelta(seconds=1))
        self.assertEqual(early.fills, ())
        self.assertIn("quote_not_available:quote-1", early.notes)
        late = self.engine.on_market(quote, now=T0 + timedelta(seconds=2))
        self.assertEqual([fill.quantity for fill in late.fills], [Decimal("0.04")])

    def test_quote_id_conflict_is_rejected(self):
        quote = make_market(event_at=T0 + timedelta(seconds=1), liquidity="0.04")
        self.engine.on_market(quote)
        conflicting = replace(quote, ask=Decimal("9900"))
        with self.assertRaises(ExecutionError):
            self.engine.on_market(conflicting)

    def test_limit_price_blocks_fill(self):
        expensive = make_market(
            event_at=T0 + timedelta(seconds=1), ask="10100", bid="10100"
        )
        result = self.engine.on_market(expensive)
        self.assertEqual(result.fills, ())
        self.assertIn(f"limit_not_crossed:{self.intent.order_intent_id}", result.notes)

    def test_unverified_quote_is_skipped(self):
        quote = make_market(
            event_at=T0 + timedelta(seconds=1), quality="stale", tradable=False
        )
        result = self.engine.on_market(quote)
        self.assertEqual(result.fills, ())
        self.assertIn(f"quote_not_tradable:{self.intent.order_intent_id}", result.notes)

    def test_matching_fee_is_a_positive_cost(self):
        engine = make_engine(fee_rate=Decimal("0.01"))
        engine.submit_simulated(
            self.intent,
            make_approval(self.intent),
            snapshot_fingerprint="snapshot-1",
            now=T0,
        )
        result = engine.on_market(
            make_market(event_at=T0 + timedelta(seconds=1), liquidity="0.1")
        )
        self.assertEqual([fill.fee for fill in result.fills], [Decimal("10")])


class RuleVersionTest(unittest.TestCase):
    def test_instrument_versions_are_selected_as_of_time(self):
        engine = make_engine(
            instruments=(
                make_spot_spec(),
                make_perp_spec(),
                make_perp_spec(
                    rule_version="perp-2",
                    contract_multiplier=Decimal("0.02"),
                    available_at=T0 + timedelta(hours=1),
                    effective_at=T0 + timedelta(hours=1),
                ),
            )
        )
        self.assertIsNone(
            engine.instrument_as_of(Product.PERP, T0 - timedelta(seconds=1))
        )
        self.assertEqual(
            engine.instrument_as_of(Product.PERP, T0).rule_version, "perp-1"
        )
        self.assertEqual(
            engine.instrument_as_of(Product.PERP, T0 + timedelta(hours=2)).rule_version,
            "perp-2",
        )

    def test_rule_change_expires_resting_order_instead_of_filling(self):
        engine = make_engine(
            instruments=(
                make_spot_spec(),
                make_perp_spec(),
                make_perp_spec(
                    rule_version="perp-2",
                    contract_multiplier=Decimal("0.02"),
                    available_at=T0 + timedelta(seconds=2),
                    effective_at=T0 + timedelta(seconds=2),
                ),
            )
        )
        intent = make_intent(
            product=Product.PERP, quantity="10", order_intent_id="perp-order"
        )
        engine.submit_simulated(
            intent,
            make_approval(intent),
            snapshot_fingerprint="snapshot-1",
            now=T0,
        )
        result = engine.on_market(
            make_market(
                product=Product.PERP,
                event_at=T0 + timedelta(seconds=3),
                liquidity="100",
            )
        )
        self.assertEqual(result.fills, ())
        self.assertIn("rule_version_changed:perp-order", result.notes)
        order = engine.order("perp-order")
        self.assertEqual(order.status, OrderStatus.EXPIRED)
        self.assertEqual(order.last_reason, "rule_version_changed")

    def test_update_instruments_adds_versions_and_rejects_conflicts(self):
        engine = make_engine(instruments=(make_spot_spec(), make_perp_spec()))
        later = make_perp_spec(
            rule_version="perp-2",
            contract_multiplier=Decimal("0.02"),
            available_at=T0 + timedelta(hours=1),
            effective_at=T0 + timedelta(hours=1),
        )
        self.assertEqual(engine.update_instruments((later,)), ("perp-2",))
        self.assertEqual(engine.update_instruments((later,)), ())
        with self.assertRaises(RuleVersionConflictError):
            engine.update_instruments(
                (replace(later, contract_multiplier=Decimal("0.03")),)
            )

    def test_instrument_book_rejects_unknown_product(self):
        book = InstrumentBook((make_spot_spec(),))
        self.assertIsNone(book.as_of(Product.PERP, T0))


class CancelAndExpiryTest(unittest.TestCase):
    def setUp(self):
        self.engine = make_engine()
        self.intent = make_intent()
        self.engine.submit_simulated(
            self.intent,
            make_approval(self.intent),
            snapshot_fingerprint="snapshot-1",
            now=T0,
        )

    def test_cancel_pending_can_partially_fill_before_confirmation(self):
        pending = self.engine.request_cancel(self.intent.order_intent_id, now=T0)
        self.assertEqual(pending.status, OrderStatus.CANCEL_PENDING)
        quote = make_market(event_at=T0 + timedelta(seconds=1), liquidity="0.04")
        matched = self.engine.on_market(quote)
        self.assertEqual([row.quantity for row in matched.fills], [Decimal("0.04")])
        self.assertEqual(matched.updates[0].status, OrderStatus.CANCEL_PENDING)
        canceled = self.engine.confirm_cancel(
            self.intent.order_intent_id, now=T0 + timedelta(seconds=2)
        )
        self.assertEqual(canceled.status, OrderStatus.CANCELED)
        self.assertEqual(self.engine.open_orders(), ())

    def test_expiry_closes_open_order(self):
        updates = self.engine.expire_orders(now=T0 + timedelta(seconds=31))
        self.assertEqual([update.status for update in updates], [OrderStatus.EXPIRED])
        self.assertEqual(
            self.engine.order(self.intent.order_intent_id).status, OrderStatus.EXPIRED
        )

    def test_late_quote_expires_instead_of_filling(self):
        quote = make_market(event_at=T0 + timedelta(seconds=31))
        result = self.engine.on_market(quote)
        self.assertEqual(result.fills, ())
        self.assertIn(f"expired:{self.intent.order_intent_id}", result.notes)


class RestoreTest(unittest.TestCase):
    def make_account(self, pending: tuple[PendingOrder, ...]) -> AccountSnapshot:
        return AccountSnapshot(
            snapshot_id="recovered",
            event_at=T0,
            available_at=T0,
            equity=Decimal("10000"),
            cash=Decimal("8000"),
            collateral=Decimal("2000"),
            used_margin=Decimal("0"),
            available_margin=Decimal("2000"),
            pending_orders=pending,
        )

    def test_restore_parks_orders_until_confirmation(self):
        engine = make_engine()
        account = self.make_account(
            (
                PendingOrder(
                    order_intent_id="recovered-order",
                    product=Product.SPOT,
                    side=Side.BUY,
                    remaining_quantity=Decimal("0.05"),
                    limit_price=Decimal("10000"),
                ),
            )
        )
        restored = engine.restore(account)
        self.assertEqual(restored.adopted, ("recovered-order",))
        order = engine.order("recovered-order")
        self.assertEqual(order.status, OrderStatus.CANCEL_PENDING)
        self.assertEqual(order.last_reason, "restored_awaiting_confirmation")
        self.assertEqual(
            [pending.order_intent_id for pending in engine.pending_orders()],
            ["recovered-order"],
        )
        blocked = engine.on_market(
            make_market(event_at=T0 + timedelta(seconds=1), liquidity="0.05")
        )
        self.assertEqual(blocked.fills, ())
        self.assertEqual(
            engine.order("recovered-order").remaining_quantity, Decimal("0.05")
        )

        armed = engine.confirm_restore("recovered-order", now=T0 + timedelta(seconds=2))
        self.assertEqual(armed.status, OrderStatus.ACCEPTED)
        filled = engine.on_market(
            make_market(
                snapshot_id="quote-2",
                event_at=T0 + timedelta(seconds=3),
                liquidity="0.05",
            )
        )
        self.assertEqual([fill.quantity for fill in filled.fills], [Decimal("0.05")])

    def test_restored_orders_can_be_canceled_instead(self):
        engine = make_engine()
        account = self.make_account(
            (
                PendingOrder(
                    order_intent_id="recovered-order",
                    product=Product.SPOT,
                    side=Side.BUY,
                    remaining_quantity=Decimal("0.05"),
                    limit_price=Decimal("10000"),
                ),
            )
        )
        engine.restore(account)
        canceled = engine.confirm_cancel(
            "recovered-order", now=T0 + timedelta(seconds=1)
        )
        self.assertEqual(canceled.status, OrderStatus.CANCELED)

    def test_restore_skips_already_known_and_unknown_products(self):
        engine = make_engine()
        intent = make_intent()
        engine.submit_simulated(
            intent, make_approval(intent), snapshot_fingerprint="snapshot-1", now=T0
        )
        account = self.make_account(
            (
                PendingOrder(
                    order_intent_id=intent.order_intent_id,
                    product=Product.SPOT,
                    side=Side.BUY,
                    remaining_quantity=Decimal("0.05"),
                    limit_price=Decimal("10000"),
                ),
            )
        )
        restored = engine.restore(account)
        self.assertEqual(restored.adopted, ())
        self.assertIn(f"already_known:{intent.order_intent_id}", restored.skipped)


class PositionConstraintTest(unittest.TestCase):
    def submit(self, engine: SimulatedExecution, intent: OrderIntent) -> None:
        result = engine.submit_simulated(
            intent,
            make_approval(intent),
            snapshot_fingerprint="snapshot-1",
            now=T0,
        )
        self.assertTrue(result.accepted, result.reasons)

    def test_spot_sell_capped_by_inventory(self):
        engine = make_engine()
        intent = make_intent(side=Side.SELL, order_intent_id="sell-order")
        self.submit(engine, intent)
        result = engine.on_market(
            make_market(event_at=T0 + timedelta(seconds=1), liquidity="1"),
            position_quantity=Decimal("0.04"),
        )
        self.assertEqual([fill.quantity for fill in result.fills], [Decimal("0.04")])
        self.assertIn("spot_inventory_capped:sell-order", result.notes)

    def test_multiple_sells_share_the_remaining_inventory(self):
        engine = make_engine()
        self.submit(engine, make_intent(side=Side.SELL, order_intent_id="sell-1"))
        self.submit(engine, make_intent(side=Side.SELL, order_intent_id="sell-2"))
        result = engine.on_market(
            make_market(event_at=T0 + timedelta(seconds=1), liquidity="1"),
            position_quantity=Decimal("0.0405"),
        )
        self.assertEqual([row.quantity for row in result.fills], [Decimal("0.04")])

    def test_spot_sell_blocked_without_inventory(self):
        engine = make_engine()
        intent = make_intent(side=Side.SELL, order_intent_id="sell-order")
        self.submit(engine, intent)
        result = engine.on_market(
            make_market(event_at=T0 + timedelta(seconds=1), liquidity="1"),
            position_quantity=Decimal("0"),
        )
        self.assertEqual(result.fills, ())
        self.assertIn("spot_inventory_capped:sell-order", result.notes)

    def test_reduce_only_capped_by_short_position(self):
        engine = make_engine()
        intent = make_intent(
            product=Product.PERP,
            side=Side.BUY,
            quantity="10",
            order_intent_id="reduce-order",
            reduce_only=True,
        )
        self.submit(engine, intent)
        result = engine.on_market(
            make_market(
                product=Product.PERP,
                event_at=T0 + timedelta(seconds=1),
                liquidity="100",
            ),
            position_quantity=Decimal("-5"),
        )
        self.assertEqual([fill.quantity for fill in result.fills], [Decimal("5")])
        self.assertIn("reduce_only_capped:reduce-order", result.notes)

    def test_without_position_quantity_no_extra_constraint(self):
        engine = make_engine()
        intent = make_intent(side=Side.SELL, order_intent_id="sell-order")
        self.submit(engine, intent)
        result = engine.on_market(
            make_market(event_at=T0 + timedelta(seconds=1), liquidity="1")
        )
        self.assertEqual([fill.quantity for fill in result.fills], [Decimal("0.1")])
        self.assertNotIn("spot_inventory_capped:sell-order", result.notes)


if __name__ == "__main__":
    unittest.main()
