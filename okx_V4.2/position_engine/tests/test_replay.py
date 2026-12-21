from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import unittest

from pme.backtest import replay, verify_expected
from pme.contracts import (
    FillEvent,
    LiquidationEvent,
    Mode,
    OrderStatus,
    OrderUpdate,
    Position,
    Product,
    Side,
    Verdict,
    fingerprint,
    load_scenario,
    to_wire,
)
from pme.timeline import market_as_of


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "scenario.json"


class ReplayAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.scenario = load_scenario(FIXTURE)

    def test_pending_order_rejection_is_visible_and_never_submitted(self):
        scenario = load_scenario(FIXTURE.with_name("rejected-pending.json"))
        result = replay(scenario)
        verify_expected(scenario, result)
        (intent,) = result.plans[0].intents
        (review,) = result.approvals
        self.assertEqual(intent.quantity, Decimal("0.1"))
        self.assertEqual(review.verdict, Verdict.REJECT)
        self.assertEqual(review.order_digest, intent.digest)
        self.assertTrue(
            any("1 BTC" in reason and "0.9" in reason for reason in review.reasons)
        )
        self.assertFalse(any(isinstance(row, FillEvent) for row in result.events))
        self.assertFalse(
            any(
                row.order_intent_id == intent.order_intent_id
                for row in result.events
                if isinstance(row, OrderUpdate)
            )
        )
        self.assertEqual(
            result.states[-1].account.equity, scenario.expected.final_equity
        )

    def test_cash_and_perp_are_opened_partially_then_closed(self):
        result = replay(self.scenario)
        verify_expected(self.scenario, result)
        opening, closing = result.plans
        quantities = {
            row.product: row.quantity for row in opening.target.target_positions
        }
        self.assertEqual(quantities[Product.SPOT], Decimal("0.1"))
        self.assertEqual(quantities[Product.PERP], Decimal("10"))
        self.assertEqual(len(opening.intents), 2)
        self.assertEqual(len(closing.intents), 2)
        self.assertTrue(all(row.side == Side.SELL for row in closing.intents))
        self.assertTrue(all(row.verdict == Verdict.ALLOW for row in result.approvals))

        approvals = {item.order_intent_id: item for item in result.approvals}
        fills = [event for event in result.events if isinstance(event, FillEvent)]
        self.assertEqual(len(fills), 6)
        self.assertEqual(
            [(row.product, row.quantity) for row in fills],
            [
                (Product.SPOT, Decimal("0.04")),
                (Product.PERP, Decimal("4")),
                (Product.SPOT, Decimal("0.06")),
                (Product.PERP, Decimal("6")),
                (Product.SPOT, Decimal("0.1")),
                (Product.PERP, Decimal("10")),
            ],
        )
        for fill in fills:
            self.assertEqual(
                fill.decision_id, approvals[fill.order_intent_id].decision_id
            )
        partials = [
            event
            for event in result.events
            if isinstance(event, OrderUpdate) and event.status == OrderStatus.PARTIAL
        ]
        self.assertCountEqual(
            [(item.product, item.remaining_quantity) for item in partials],
            [(Product.SPOT, Decimal("0.06")), (Product.PERP, Decimal("6"))],
        )
        final = result.states[-1]
        self.assertEqual(final.account.equity, Decimal("9999"))
        self.assertEqual(final.account.cash, Decimal("8000"))
        self.assertEqual(final.account.collateral, Decimal("1999"))
        self.assertEqual(final.funding_cash_flow, Decimal("-1"))
        self.assertEqual(final.account.pending_orders, ())
        self.assertTrue(
            all(position.quantity == 0 for position in final.account.positions)
        )

    def test_replay_is_deterministic(self):
        first = replay(self.scenario)
        second = replay(load_scenario(FIXTURE))
        self.assertEqual(to_wire(first), to_wire(second))
        self.assertEqual(first.input_fingerprint, fingerprint(self.scenario))
        self.assertEqual(first.config_fingerprint, fingerprint(self.scenario.config))
        self.assertEqual(len(first.code_fingerprint), 64)

    def test_wrong_expected_fails_the_optional_acceptance_check(self):
        result = replay(self.scenario)
        changed = replace(
            self.scenario, expected=replace(self.scenario.expected, total_fills=7)
        )
        self.assertEqual(replay(changed).plans, result.plans)
        with self.assertRaisesRegex(ValueError, "total_fills"):
            verify_expected(changed, result)

    def test_last_verified_equity_cannot_pass_when_terminal_valuation_is_missing(self):
        scenario = replace(
            self.scenario,
            decision_times=self.scenario.decision_times[:1],
            signals=self.scenario.signals[:1],
            markets=(
                *self.scenario.markets[:-1],
                replace(self.scenario.markets[-1], mark=None),
            ),
            expected=replace(self.scenario.expected, total_fills=4),
        )
        result = replay(scenario)
        final = result.states[-1]
        self.assertEqual(final.account.mode, Mode.HALT)
        self.assertEqual(final.account.equity, Decimal("9999"))
        with self.assertRaisesRegex(ValueError, "最终净值缺少"):
            verify_expected(scenario, result)

    def test_expired_risk_snapshot_does_not_prevent_safe_flattening(self):
        scenario = replace(
            self.scenario,
            risk_snapshots=(
                replace(
                    self.scenario.risk_snapshots[0],
                    expires_at=datetime.fromisoformat("2026-01-01T10:30:00Z"),
                ),
            ),
        )
        result = replay(scenario)
        self.assertIsNone(result.decision_inputs[1].risk)
        self.assertEqual([row.verdict for row in result.approvals], [Verdict.ALLOW] * 4)
        verify_expected(scenario, result)

    def test_revision_is_visible_once_available_without_a_newer_market_event(self):
        original, revision = (
            item
            for item in self.scenario.markets
            if item.snapshot_id in {"spot-10-original", "spot-10-revision"}
        )
        self.assertIs(
            market_as_of(
                (original, revision), Product.SPOT, self.scenario.decision_times[0]
            ),
            original,
        )
        self.assertIs(
            market_as_of((original, revision), Product.SPOT, revision.available_at),
            revision,
        )

    def test_simulated_liquidation_is_booked_in_the_replay(self):
        spot, perp = self.scenario.markets[:2]
        perp = replace(perp, mark=Decimal("940"), last=Decimal("1050"))
        spot_rule, perp_rule = self.scenario.instruments
        perp_rule = replace(
            perp_rule,
            margin_tiers=(
                replace(
                    perp_rule.margin_tiers[0],
                    maintenance_rate=Decimal("50") / Decimal("940"),
                ),
            ),
        )
        initial = replace(
            self.scenario.initial_account,
            cash=Decimal("0"),
            collateral=Decimal("100"),
            equity=Decimal("100"),
            positions=(
                Position(
                    product=Product.PERP,
                    quantity=Decimal("100"),
                    average_entry=Decimal("1000"),
                ),
            ),
        )
        result = replay(
            replace(
                self.scenario,
                markets=(spot, perp),
                instruments=(spot_rule, perp_rule),
                initial_account=initial,
                decision_times=self.scenario.decision_times[:1],
                signals=(),
                funding_events=(),
                expected=None,
            )
        )
        (liquidation,) = (
            event for event in result.events if isinstance(event, LiquidationEvent)
        )
        self.assertEqual(
            (
                liquidation.status,
                liquidation.position_equity,
                liquidation.maintenance_margin,
            ),
            ("triggered", Decimal("40"), Decimal("50")),
        )
        self.assertEqual(result.states[-1].account.collateral, Decimal("40"))
        self.assertEqual(result.states[-1].account.positions, ())

    def test_recovery_in_replay_requires_explicit_reconciliation_after_mark_gap(self):
        first = self.scenario.decision_times[0]
        spot, perp = self.scenario.markets[:2]
        broken = replace(perp, mark=None)
        healed_at = first + timedelta(seconds=2)
        healed = replace(
            perp,
            snapshot_id="perp-healed",
            event_at=healed_at,
            available_at=healed_at,
            bid=Decimal("1000"),
            ask=Decimal("1000"),
            mark=Decimal("1000"),
        )
        recovered_at = healed_at + timedelta(seconds=2)
        next_quote_at = recovered_at + timedelta(seconds=2)
        next_quote = replace(
            healed,
            snapshot_id="perp-close-recovered",
            event_at=next_quote_at,
            available_at=next_quote_at,
        )
        initial = replace(
            self.scenario.initial_account,
            cash=Decimal("0"),
            equity=Decimal("100"),
            collateral=Decimal("100"),
            positions=(
                Position(
                    product=Product.PERP,
                    quantity=Decimal("10"),
                    average_entry=Decimal("1000"),
                ),
            ),
        )
        recovered = replace(
            initial,
            snapshot_id="confirmed-account",
            event_at=recovered_at,
            available_at=recovered_at,
        )
        flat = replace(
            self.scenario.signals[1],
            event_at=first,
            available_at=first,
        )
        scenario = replace(
            self.scenario,
            initial_account=initial,
            markets=(spot, broken, healed, next_quote),
            signals=(flat,),
            decision_times=(first, healed_at, recovered_at),
            funding_events=(),
            expected=None,
            reconciliations=(recovered,),
        )
        result = replay(scenario)
        self.assertEqual(
            [item.account.mode for item in result.decision_inputs],
            [Mode.HALT, Mode.HALT, Mode.NORMAL],
        )
        self.assertEqual(result.reconciliation_results[0].mode, Mode.NORMAL)
        self.assertEqual([item.verdict for item in result.approvals], [Verdict.ALLOW])
        self.assertEqual(result.states[-1].account.positions, ())
        self.assertEqual(to_wire(result), to_wire(replay(scenario)))

    def test_execution_uses_first_eligible_quote_after_latency(self):
        result = replay(self.scenario)
        fill_times = [
            event.event_at for event in result.events if isinstance(event, FillEvent)
        ]
        self.assertEqual(fill_times[0], datetime.fromisoformat("2026-01-01T10:00:06Z"))
        self.assertNotIn(datetime.fromisoformat("2026-01-01T10:00:04.500Z"), fill_times)

    def test_revision_never_changes_a_prior_decision(self):
        fixture = self.scenario
        early = datetime.fromisoformat("2026-01-01T10:00:02Z")
        fixture = replace(fixture, decision_times=(early, *fixture.decision_times))
        full = replay(fixture)
        without_revision = replay(
            replace(
                fixture,
                markets=tuple(
                    row
                    for row in fixture.markets
                    if row.snapshot_id != "spot-10-revision"
                ),
            )
        )
        self.assertEqual(full.plans[0].intents, ())
        self.assertTrue(full.plans[0].target.reasons)
        self.assertEqual(full.plans[1], without_revision.plans[1])
        self.assertEqual(full.plans[1].intents[0].limit_price, Decimal("10000"))
