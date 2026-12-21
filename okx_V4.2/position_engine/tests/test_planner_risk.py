"""规划器与独立风控的合成用例。所有数值来自 fixtures/scenario.json 或其变体。"""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from pme.contracts import (
    DecisionInput,
    Direction,
    Mode,
    OrderIntent,
    OrderStatus,
    PendingOrder,
    Position,
    Product,
    Side,
    TargetPortfolio,
    Verdict,
    load_scenario,
)
from pme.planner import plan
from pme.risk import RISK_RULE_VERSION, validate, validate_batch

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "scenario.json"
DECISION_AT = datetime.fromisoformat("2026-01-01T10:00:04Z")
CLOSE_AT = datetime.fromisoformat("2026-01-01T11:00:04Z")


class PlannerRiskTest(unittest.TestCase):
    def setUp(self):
        self.scenario = load_scenario(FIXTURE)
        self.decision = DecisionInput(
            decision_at=DECISION_AT,
            config=self.scenario.config,
            instruments=self.scenario.instruments,
            markets=self.scenario.markets,
            signal=self.scenario.signals[0],
            account=self.scenario.initial_account,
            risk=self.scenario.risk_snapshots[0],
        )

    def decision_at(self, at: datetime, **changes: object) -> DecisionInput:
        return replace(self.decision, decision_at=at, **changes)

    def target_of(self, decision: DecisionInput) -> TargetPortfolio:
        return plan(decision).target

    def manual_intent(
        self,
        target: TargetPortfolio,
        product: Product,
        side: Side,
        quantity: Decimal,
        limit_price: Decimal = Decimal("10000"),
        reduce_only: bool = False,
    ) -> OrderIntent:
        return OrderIntent(
            decision_id=target.decision_id,
            order_intent_id=f"manual:{product.value}:{side.value}:{quantity}",
            product=product,
            side=side,
            quantity=quantity,
            limit_price=limit_price,
            reduce_only=reduce_only,
            created_at=target.decision_at,
            expires_at=target.decision_at + timedelta(seconds=30),
        )

    def test_plan_splits_fixed_risk_across_spot_and_perp(self):
        result = plan(self.decision)
        quantities = {
            row.product: row.quantity for row in result.target.target_positions
        }
        # 风险预算 10000×1% = 100；止损距离 500；总仓位 0.2 BTC，按 0.5/0.5 拆分。
        self.assertEqual(quantities[Product.SPOT], Decimal("0.1"))
        self.assertEqual(quantities[Product.PERP], Decimal("10"))
        self.assertEqual(len(result.intents), 2)
        self.assertEqual(result.target.reasons, ())
        self.assertEqual(result.target.target_gross_exposure, Decimal("0.2"))
        self.assertEqual(result.target.input_fingerprint, self.decision.fingerprint)

    def test_plan_withholds_orders_until_market_is_available(self):
        early = self.decision_at(datetime.fromisoformat("2026-01-01T10:00:02Z"))
        result = plan(early)
        self.assertEqual(result.intents, ())
        self.assertTrue(any("行情" in reason for reason in result.target.reasons))

    def test_plan_reports_future_market_explicitly(self):
        early = self.decision_at(datetime.fromisoformat("2026-01-01T10:00:02Z"))
        result = plan(early)
        self.assertEqual(result.intents, ())
        self.assertTrue(any("未来行情" in reason for reason in result.target.reasons))

    def test_plan_routes_short_signal_to_perpetual_only(self):
        short_signal = replace(
            self.scenario.signals[0],
            direction=Direction.SHORT,
            stop_price=Decimal("10500"),
        )
        mixed = self.decision_at(DECISION_AT, signal=short_signal)
        self.assertEqual(plan(mixed).intents, ())
        self.assertTrue(any("空头" in reason for reason in plan(mixed).target.reasons))

        perp_only = replace(
            self.scenario.config,
            allocations=(
                replace(self.scenario.config.allocations[0], spot_weight=Decimal("0")),
            ),
        )
        result = plan(
            self.decision_at(DECISION_AT, signal=short_signal, config=perp_only)
        )
        quantities = {
            row.product: row.quantity for row in result.target.target_positions
        }
        self.assertEqual(quantities[Product.PERP], Decimal("-10"))
        # 权重是风险预算的绝对比例，不做归一化：现货腿权重 0 时只剩永续腿，风险减半。
        self.assertEqual(len(result.intents), 1)
        self.assertIs(result.intents[0].side, Side.SELL)

    def test_plan_withholds_orders_without_stop(self):
        signal = replace(self.scenario.signals[0], stop_price=None)
        result = plan(self.decision_at(DECISION_AT, signal=signal))
        self.assertEqual(result.intents, ())
        self.assertTrue(any("止损缺失" in reason for reason in result.target.reasons))

    def test_plan_shrinks_to_capacity_and_rounds_down(self):
        account = replace(self.scenario.initial_account, cash=Decimal("100"))
        result = plan(self.decision_at(DECISION_AT, account=account))
        quantities = {
            row.product: row.quantity for row in result.target.target_positions
        }
        # 现金 100 只够 0.01 BTC，等比缩小后两条腿各 0.01 BTC = 1 张。
        self.assertEqual(quantities[Product.SPOT], Decimal("0.01"))
        self.assertEqual(quantities[Product.PERP], Decimal("1"))
        self.assertTrue(any("缩小" in reason for reason in result.target.reasons))

    def test_plan_keeps_residual_when_flattening_below_step(self):
        account = replace(
            self.scenario.initial_account,
            positions=(Position(product=Product.SPOT, quantity=Decimal("0.1005")),),
        )
        decision = self.decision_at(
            CLOSE_AT, signal=self.scenario.signals[1], account=account
        )
        result = plan(decision)
        quantities = {
            row.product: row.quantity for row in result.target.target_positions
        }
        self.assertEqual(quantities[Product.SPOT], Decimal("0.0005"))
        self.assertEqual(len(result.intents), 1)
        self.assertEqual(result.intents[0].quantity, Decimal("0.1"))
        self.assertTrue(any("残余" in reason for reason in result.target.reasons))

    def test_validate_batch_approves_and_binds_group(self):
        result = plan(self.decision)
        approvals = validate_batch(result.target, result.intents, self.decision)
        self.assertEqual(len(approvals), len(result.intents))
        for intent, approval in zip(result.intents, approvals, strict=True):
            self.assertIs(approval.verdict, Verdict.ALLOW)
            self.assertEqual(approval.order_intent_id, intent.order_intent_id)
            self.assertEqual(approval.order_digest, intent.digest)
            self.assertEqual(approval.decision_id, result.target.decision_id)
            self.assertEqual(approval.snapshot_fingerprint, self.decision.fingerprint)
            self.assertIn(RISK_RULE_VERSION, approval.rule_versions)
            self.assertEqual(
                approval.expires_at, datetime.fromisoformat("2026-01-01T10:00:34Z")
            )

    def test_validate_batch_accepts_snapshot_sequence_and_empty_group(self):
        result = plan(self.decision)
        single = validate_batch(result.target, result.intents, self.decision)
        repeated = validate_batch(
            result.target, result.intents, (self.decision, self.decision)
        )
        self.assertEqual(single, repeated)
        self.assertEqual(validate_batch(result.target, (), self.decision), ())

    def test_validate_rejects_when_stop_is_missing(self):
        signal = replace(self.scenario.signals[0], stop_price=None)
        decision = self.decision_at(DECISION_AT, signal=signal)
        target = self.target_of(decision)
        intent = self.manual_intent(target, Product.PERP, Side.BUY, Decimal("10"))
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("止损缺失" in reason for reason in approval.reasons))

    def test_validate_rejects_bad_quality_market(self):
        markets = tuple(
            replace(market, quality="degraded")
            if market.product is Product.SPOT
            else market
            for market in self.scenario.markets
        )
        decision = self.decision_at(DECISION_AT, markets=markets)
        target = self.target_of(decision)
        intent = self.manual_intent(target, Product.SPOT, Side.BUY, Decimal("0.1"))
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("行情质量" in reason for reason in approval.reasons))

    def test_validate_rejects_stale_market(self):
        decision = self.decision_at(datetime.fromisoformat("2026-01-01T10:01:04Z"))
        target = self.target_of(decision)
        intent = self.manual_intent(target, Product.SPOT, Side.BUY, Decimal("0.1"))
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("过时" in reason for reason in approval.reasons))

    def test_validate_rejects_unreconciled_account(self):
        account = replace(self.scenario.initial_account, reconciled=False)
        decision = self.decision_at(DECISION_AT, account=account)
        target = self.target_of(decision)
        intent = self.manual_intent(target, Product.SPOT, Side.BUY, Decimal("0.1"))
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("对账异常" in reason for reason in approval.reasons))

    def test_validate_rejects_leverage_above_band(self):
        config = replace(self.scenario.config, configured_perp_leverage=31)
        decision = self.decision_at(DECISION_AT, config=config)
        target = self.target_of(decision)
        intent = self.manual_intent(target, Product.PERP, Side.BUY, Decimal("10"))
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("杠杆" in reason for reason in approval.reasons))

    def test_validate_rejects_misaligned_step_and_tick(self):
        result = plan(self.decision)
        bad_quantity = replace(result.intents[0], quantity=Decimal("0.1005"))
        approval_quantity = validate(result.target, bad_quantity, self.decision)
        self.assertIs(approval_quantity.verdict, Verdict.REJECT)
        self.assertTrue(
            any("交易步长" in reason for reason in approval_quantity.reasons)
        )

        bad_price = replace(result.intents[0], limit_price=Decimal("10000.05"))
        approval_price = validate(result.target, bad_price, self.decision)
        self.assertIs(approval_price.verdict, Verdict.REJECT)
        self.assertTrue(any("价格步长" in reason for reason in approval_price.reasons))

    def test_validate_rejects_spot_short(self):
        target = self.target_of(self.decision)
        intent = self.manual_intent(target, Product.SPOT, Side.SELL, Decimal("0.1"))
        approval = validate(target, intent, self.decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("现货不能卖空" in reason for reason in approval.reasons))

    def test_validate_rejects_mode_restricted_increase(self):
        account = replace(self.scenario.initial_account, mode=Mode.REDUCE_ONLY)
        decision = self.decision_at(DECISION_AT, account=account)
        target = self.target_of(decision)
        intent = self.manual_intent(target, Product.SPOT, Side.BUY, Decimal("0.1"))
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("只允许减仓" in reason for reason in approval.reasons))

    def test_validate_batch_is_atomic_across_group(self):
        config = replace(self.scenario.config, max_abs_net_exposure=Decimal("0.15"))
        decision = self.decision_at(DECISION_AT, config=config)
        result = plan(decision)
        spot_target = replace(
            result.target,
            target_positions=(
                Position(product=Product.SPOT, quantity=Decimal("0.1")),
                Position(product=Product.PERP, quantity=Decimal("0")),
            ),
            target_gross_exposure=None,
            target_net_exposure=None,
        )
        first = replace(
            self.manual_intent(spot_target, Product.SPOT, Side.BUY, Decimal("0.1")),
            order_intent_id="manual:spot:1",
        )
        second = replace(
            self.manual_intent(spot_target, Product.SPOT, Side.BUY, Decimal("0.1")),
            order_intent_id="manual:spot:2",
        )
        # 单笔都在 0.15 净敞口上限内，两笔合起来 0.2 越界，按原子规则一起拒绝。
        self.assertIs(validate(spot_target, first, decision).verdict, Verdict.ALLOW)
        self.assertIs(validate(spot_target, second, decision).verdict, Verdict.ALLOW)
        outcomes = validate_batch(spot_target, (first, second), decision)
        self.assertEqual(
            [row.verdict for row in outcomes], [Verdict.REJECT, Verdict.REJECT]
        )
        self.assertTrue(any("净敞口" in reason for reason in outcomes[0].reasons))

    def test_validate_counts_pending_orders_as_risk(self):
        pending = PendingOrder(
            order_intent_id="pending-1",
            product=Product.SPOT,
            side=Side.BUY,
            remaining_quantity=Decimal("0.5"),
            limit_price=Decimal("10000"),
            status=OrderStatus.CANCEL_PENDING,
        )
        config = replace(self.scenario.config, max_abs_net_exposure=Decimal("0.3"))
        account = replace(self.scenario.initial_account, pending_orders=(pending,))
        decision = self.decision_at(DECISION_AT, config=config, account=account)
        result = plan(decision)
        approvals = validate_batch(result.target, result.intents, decision)
        self.assertTrue(all(row.verdict is Verdict.REJECT for row in approvals))
        self.assertTrue(any("净敞口" in reason for reason in approvals[0].reasons))

    def test_validate_rejects_hedge_removal_that_amplifies_net(self):
        hedged = (
            Position(product=Product.SPOT, quantity=Decimal("0.2")),
            Position(product=Product.PERP, quantity=Decimal("-20")),
        )
        account = replace(
            self.scenario.initial_account,
            positions=hedged,
            used_margin=Decimal("40"),
            available_margin=Decimal("1960"),
        )
        config = replace(self.scenario.config, max_abs_net_exposure=Decimal("0.15"))
        decision = self.decision_at(DECISION_AT, config=config, account=account)
        result = plan(decision)
        target = replace(
            result.target,
            target_positions=(
                Position(product=Product.SPOT, quantity=Decimal("0.1")),
                Position(product=Product.PERP, quantity=Decimal("0")),
            ),
            target_gross_exposure=None,
            target_net_exposure=None,
        )
        sell_spot = replace(
            self.manual_intent(
                target, Product.SPOT, Side.SELL, Decimal("0.1"), reduce_only=True
            ),
            order_intent_id="manual:spot-sell",
        )
        close_perp = replace(
            self.manual_intent(
                target, Product.PERP, Side.BUY, Decimal("20"), reduce_only=True
            ),
            order_intent_id="manual:perp-close",
        )
        # 两腿都成交时净敞口 0.1 合规；若空头对冲先被平掉而现货没减，净敞口恶化到 0.2。
        approvals = validate_batch(target, (sell_spot, close_perp), decision)
        self.assertIs(approvals[0].verdict, Verdict.ALLOW)
        self.assertIs(approvals[1].verdict, Verdict.REJECT)
        self.assertTrue(any("净敞口" in reason for reason in approvals[1].reasons))

    def test_validate_measures_flip_open_leg_after_close(self):
        account = replace(
            self.scenario.initial_account,
            positions=(Position(product=Product.PERP, quantity=Decimal("-40")),),
            used_margin=Decimal("200"),
            available_margin=Decimal("1800"),
        )
        decision = self.decision_at(DECISION_AT, account=account)
        target = self.target_of(decision)
        close = self.manual_intent(
            target, Product.PERP, Side.BUY, Decimal("40"), reduce_only=True
        )
        opening = replace(
            self.manual_intent(target, Product.PERP, Side.BUY, Decimal("30")),
            order_intent_id="manual:flip-open",
        )
        # 先平掉空头再开多：开仓腿要按平仓后的零持仓计算风险，不能借用旧空头仓位。
        approvals = validate_batch(target, (close, opening), decision)
        self.assertIs(approvals[0].verdict, Verdict.ALLOW)
        self.assertIs(approvals[1].verdict, Verdict.REJECT)
        self.assertTrue(
            any("固定风险上限" in reason for reason in approvals[1].reasons)
        )

    def test_validate_allows_de_risking_with_stale_market(self):
        account = replace(
            self.scenario.initial_account,
            positions=(
                Position(product=Product.SPOT, quantity=Decimal("0.1")),
                Position(product=Product.PERP, quantity=Decimal("10")),
            ),
            cash=Decimal("7000"),
            collateral=Decimal("1999"),
            used_margin=Decimal("200"),
            available_margin=Decimal("1799"),
        )
        decision = self.decision_at(
            datetime.fromisoformat("2026-01-01T11:05:04Z"), account=account
        )
        target = self.target_of(decision)
        sell_spot = self.manual_intent(
            target, Product.SPOT, Side.SELL, Decimal("0.1"), reduce_only=True
        )
        # 行情已过时，但减仓不会被数据缺陷挡住。
        approval = validate(target, sell_spot, decision)
        self.assertIs(approval.verdict, Verdict.ALLOW)

    def test_validate_rejects_expired_order(self):
        result = plan(self.decision)
        expired = replace(result.intents[0], expires_at=DECISION_AT)
        approval = validate(result.target, expired, self.decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("过期" in reason for reason in approval.reasons))

    def test_validate_rejects_target_from_other_decision(self):
        other = self.decision_at(CLOSE_AT, signal=self.scenario.signals[1])
        stale_target = self.target_of(other)
        intent = self.manual_intent(
            stale_target, Product.SPOT, Side.BUY, Decimal("0.1")
        )
        approval = validate(stale_target, intent, self.decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("不一致" in reason for reason in approval.reasons))


if __name__ == "__main__":
    unittest.main()
