"""风控最坏路径与规划容量的极端情形用例（合成数据）。"""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from pme.contracts import (
    DecisionInput,
    Direction,
    MarginTier,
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
from pme.risk import validate, validate_batch

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "scenario.json"
DECISION_AT = datetime.fromisoformat("2026-01-01T10:00:04Z")


class RiskExtremesTest(unittest.TestCase):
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

    def test_leverage_bounds_in_planner_and_independent_risk(self):
        for leverage in (0, 1, 30, 31):
            with self.subTest(leverage=leverage):
                decision = replace(
                    self.decision,
                    config=replace(
                        self.decision.config, configured_perp_leverage=leverage
                    ),
                )
                planned = plan(decision)
                if leverage in (1, 30):
                    reviews = validate_batch(planned.target, planned.intents, decision)
                    self.assertEqual(
                        [review.verdict for review in reviews], [Verdict.ALLOW] * 2
                    )
                else:
                    self.assertEqual(planned.intents, ())
                    self.assertTrue(
                        any("1–30" in reason for reason in planned.target.reasons)
                    )
                    target = self.target_with(decision, Decimal("0"), Decimal("10"))
                    intent = self.manual_intent(
                        target, Product.PERP, Side.BUY, Decimal("10")
                    )
                    review = validate(target, intent, decision)
                    self.assertEqual(review.verdict, Verdict.REJECT)
                    self.assertTrue(any("1–30" in reason for reason in review.reasons))

    def test_30x_leverage_does_not_relax_account_gross_limit(self):
        config = replace(
            self.decision.config,
            configured_perp_leverage=30,
            max_gross_exposure=Decimal("0.05"),
        )
        decision = replace(self.decision, config=config)
        target = self.target_with(decision, Decimal("0"), Decimal("10"))
        intent = self.manual_intent(target, Product.PERP, Side.BUY, Decimal("10"))
        review = validate(target, intent, decision)
        self.assertEqual(review.verdict, Verdict.REJECT)
        self.assertTrue(any("总敞口" in reason for reason in review.reasons))

    def decision_at(self, at: datetime, **changes: object) -> DecisionInput:
        return replace(self.decision, decision_at=at, **changes)

    def manual_intent(
        self,
        target: TargetPortfolio,
        product: Product,
        side: Side,
        quantity: Decimal,
        *,
        limit_price: Decimal = Decimal("10000"),
        reduce_only: bool = False,
        name: str = "manual",
    ):
        return OrderIntent(
            decision_id=target.decision_id,
            order_intent_id=f"{name}:{product.value}:{side.value}",
            product=product,
            side=side,
            quantity=quantity,
            limit_price=limit_price,
            reduce_only=reduce_only,
            created_at=target.decision_at,
            expires_at=target.decision_at + timedelta(seconds=30),
        )

    def target_with(
        self, decision: DecisionInput, spot: Decimal, perp: Decimal
    ) -> TargetPortfolio:
        base = plan(decision).target
        return replace(
            base,
            target_positions=(
                Position(product=Product.SPOT, quantity=spot),
                Position(product=Product.PERP, quantity=perp),
            ),
            target_gross_exposure=None,
            target_net_exposure=None,
        )

    def pending_spot(self, quantity: Decimal, *, side: Side = Side.BUY) -> PendingOrder:
        return PendingOrder(
            order_intent_id=f"pending-spot-{side.value}-{quantity}",
            product=Product.SPOT,
            side=side,
            remaining_quantity=quantity,
            limit_price=Decimal("10000"),
            status=OrderStatus.CANCEL_PENDING,
        )

    def pending_perp(self, quantity: Decimal, *, side: Side = Side.BUY) -> PendingOrder:
        return PendingOrder(
            order_intent_id=f"pending-perp-{side.value}-{quantity}",
            product=Product.PERP,
            side=side,
            remaining_quantity=quantity,
            limit_price=Decimal("10000"),
            status=OrderStatus.ACCEPTED,
        )

    def test_opposite_same_leg_orders_do_not_net_away_risk(self):
        account = replace(
            self.scenario.initial_account,
            positions=(Position(product=Product.SPOT, quantity=Decimal("0.5")),),
        )
        pending = (
            self.pending_spot(Decimal("0.4")),
            self.pending_spot(Decimal("0.4"), side=Side.SELL),
        )
        config = replace(
            self.scenario.config,
            max_gross_exposure=Decimal("0.9"),
            max_abs_net_exposure=Decimal("0.9"),
            max_directional_btc=Decimal("0.9"),
        )
        decision = self.decision_at(
            DECISION_AT, config=config, account=replace(account, pending_orders=pending)
        )
        target = self.target_with(decision, Decimal("0.6"), Decimal("0"))
        intent = self.manual_intent(target, Product.SPOT, Side.BUY, Decimal("0.1"))
        # 净额只有 0.1，但挂买 0.4 与挂卖 0.4 可能只成交一侧，最坏 0.5+0.4+0.1=1.0。
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("总敞口" in reason for reason in approval.reasons))

    def test_cash_does_not_use_unfilled_sell_proceeds(self):
        account = replace(
            self.scenario.initial_account,
            cash=Decimal("500"),
            positions=(Position(product=Product.SPOT, quantity=Decimal("0.4")),),
            pending_orders=(
                self.pending_spot(Decimal("0.08")),
                self.pending_spot(Decimal("0.4"), side=Side.SELL),
            ),
        )
        decision = self.decision_at(DECISION_AT, account=account)
        target = self.target_with(decision, Decimal("0.42"), Decimal("0"))
        intent = self.manual_intent(target, Product.SPOT, Side.BUY, Decimal("0.02"))
        # 单笔现金需求 200 ≤ 500；加上挂买 0.08 后需 1000，卖出 0.4 的预期收入不能抵扣。
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("现货买入" in reason for reason in approval.reasons))

    def test_margin_tier_uses_highest_possible_notional(self):
        tiers = (
            MarginTier(
                max_notional=Decimal("1000"),
                max_leverage=10,
                maintenance_rate=Decimal("0.01"),
            ),
            MarginTier(
                max_notional=Decimal("10000"),
                max_leverage=5,
                maintenance_rate=Decimal("0.01"),
            ),
        )
        perp = replace(self.scenario.instruments[1], margin_tiers=tiers)
        instruments = (self.scenario.instruments[0], perp)
        config = replace(self.scenario.config, configured_perp_leverage=6)
        account = replace(
            self.scenario.initial_account,
            pending_orders=(self.pending_perp(Decimal("40")),),
        )
        decision = self.decision_at(
            DECISION_AT, config=config, instruments=instruments, account=account
        )
        target = self.target_with(decision, Decimal("0.1"), Decimal("10"))
        intent = self.manual_intent(target, Product.PERP, Side.BUY, Decimal("10"))
        # 单笔名义 1000 落在 10 倍档，加上挂单后最坏 5000 落在 5 倍档，配置 6 倍越界。
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("档位" in reason for reason in approval.reasons))

    def test_stop_risk_counts_all_new_orders(self):
        decision = self.decision_at(DECISION_AT)
        target = self.target_with(decision, Decimal("0.3"), Decimal("0"))
        orders = tuple(
            self.manual_intent(
                target, Product.SPOT, Side.BUY, Decimal("0.1"), name=f"buy-{index}"
            )
            for index in range(3)
        )
        # 每笔都在 0.1 BTC 的固定风险上限内，三笔合计止损风险 150 超过预算 100。
        approvals = validate_batch(target, orders, decision)
        self.assertEqual([row.verdict for row in approvals], [Verdict.REJECT] * 3)
        self.assertTrue(any("止损风险" in reason for reason in approvals[0].reasons))

    def test_stop_risk_does_not_stack_already_closed_leg(self):
        account = replace(
            self.scenario.initial_account,
            positions=(Position(product=Product.SPOT, quantity=Decimal("0.5")),),
        )
        decision = self.decision_at(DECISION_AT, account=account)
        target = self.target_with(decision, Decimal("0.4"), Decimal("0"))
        intent = self.manual_intent(
            target, Product.SPOT, Side.SELL, Decimal("0.1"), reduce_only=True
        )
        # 当前持仓本身已超过 100 USDT 止损预算，但减仓不会新增风险。
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.ALLOW)

    def test_stop_direction_must_match_signal(self):
        long_signal = replace(self.scenario.signals[0], stop_price=Decimal("10500"))
        long_decision = self.decision_at(DECISION_AT, signal=long_signal)
        long_plan = plan(long_decision)
        self.assertEqual(long_plan.intents, ())
        self.assertTrue(
            any("止损方向" in reason for reason in long_plan.target.reasons)
        )
        long_target = self.target_with(long_decision, Decimal("0"), Decimal("0"))
        long_intent = self.manual_intent(
            long_target, Product.SPOT, Side.BUY, Decimal("0.1")
        )
        self.assertIs(
            validate(long_target, long_intent, long_decision).verdict, Verdict.REJECT
        )

        short_signal = replace(
            self.scenario.signals[0],
            direction=Direction.SHORT,
            stop_price=Decimal("9000"),
        )
        perp_only = replace(
            self.scenario.config,
            allocations=(
                replace(self.scenario.config.allocations[0], spot_weight=Decimal("0")),
            ),
        )
        short_decision = self.decision_at(
            DECISION_AT, signal=short_signal, config=perp_only
        )
        short_plan = plan(short_decision)
        self.assertEqual(short_plan.intents, ())
        self.assertTrue(
            any("止损方向" in reason for reason in short_plan.target.reasons)
        )
        short_target = self.target_with(short_decision, Decimal("0"), Decimal("0"))
        short_intent = self.manual_intent(
            short_target, Product.PERP, Side.SELL, Decimal("10")
        )
        self.assertIs(
            validate(short_target, short_intent, short_decision).verdict, Verdict.REJECT
        )

    def test_flip_closes_then_reopens_in_order(self):
        account = replace(
            self.scenario.initial_account,
            positions=(Position(product=Product.PERP, quantity=Decimal("-40")),),
            used_margin=Decimal("200"),
            available_margin=Decimal("1800"),
        )
        decision = self.decision_at(DECISION_AT, account=account)
        result = plan(decision)
        perp_intents = [
            intent for intent in result.intents if intent.product is Product.PERP
        ]
        self.assertEqual(len(perp_intents), 2)
        self.assertEqual(perp_intents[0].side, Side.BUY)
        self.assertEqual(perp_intents[0].quantity, Decimal("40"))
        self.assertTrue(perp_intents[0].reduce_only)
        self.assertEqual(perp_intents[1].quantity, Decimal("10"))
        self.assertFalse(perp_intents[1].reduce_only)
        approvals = validate_batch(result.target, result.intents, decision)
        self.assertEqual(
            [row.verdict for row in approvals], [Verdict.ALLOW] * len(result.intents)
        )

    def test_single_intent_validation_covers_siblings(self):
        account = replace(
            self.scenario.initial_account,
            pending_orders=(self.pending_spot(Decimal("0.01")),),
        )
        decision = self.decision_at(DECISION_AT, account=account)
        result = plan(decision)
        # 单看一笔都在预算内；带上计划兄弟腿与挂单后合计 105 USDT 超过 100。
        for intent in result.intents:
            approval = validate(result.target, intent, decision)
            self.assertIs(approval.verdict, Verdict.REJECT)
            self.assertTrue(any("止损风险" in reason for reason in approval.reasons))

    def test_capacity_uses_only_incremental_exposure(self):
        account = replace(
            self.scenario.initial_account,
            cash=Decimal("1000"),
            positions=(Position(product=Product.SPOT, quantity=Decimal("0.5")),),
        )
        config = replace(self.scenario.config, fixed_risk_fraction=Decimal("0.06"))
        decision = self.decision_at(DECISION_AT, config=config, account=account)
        result = plan(decision)
        quantities = {
            row.product: row.quantity for row in result.target.target_positions
        }
        # 目标 0.6 BTC 现货，已有 0.5，只需新增 0.1 的现金。
        self.assertEqual(quantities[Product.SPOT], Decimal("0.6"))
        self.assertFalse(any("缩小" in reason for reason in result.target.reasons))

    def test_capacity_uses_conservative_buy_price(self):
        spot = replace(
            self.scenario.markets[0], bid=Decimal("10000"), ask=Decimal("10100")
        )
        markets = (spot, *self.scenario.markets[1:])
        account = replace(self.scenario.initial_account, cash=Decimal("1005"))
        decision = self.decision_at(DECISION_AT, markets=markets, account=account)
        result = plan(decision)
        quantities = {
            row.product: row.quantity for row in result.target.target_positions
        }
        # 按卖一 10100 计算，1005 只够 0.0995 BTC，取整后 0.099。
        self.assertEqual(quantities[Product.SPOT], Decimal("0.099"))
        self.assertTrue(any("缩小" in reason for reason in result.target.reasons))

    def test_basis_stress_above_cap_is_rejected(self):
        risk = replace(
            self.scenario.risk_snapshots[0], basis_stress_fraction=Decimal("0.02")
        )
        decision = self.decision_at(DECISION_AT, risk=risk)
        target = self.target_with(decision, Decimal("0.1"), Decimal("10"))
        intent = self.manual_intent(target, Product.SPOT, Side.BUY, Decimal("0.1"))
        # 快照基差压力 2% 高于配置上限 1%，不能悄悄按 1% 计算。
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("基差压力" in reason for reason in approval.reasons))

    def test_basis_stress_below_cap_uses_snapshot_value(self):
        risk = replace(
            self.scenario.risk_snapshots[0],
            basis_stress_fraction=Decimal("0.009"),
        )
        decision = self.decision_at(DECISION_AT, risk=risk)
        target = self.target_with(decision, Decimal("0.1"), Decimal("10"))
        intent = self.manual_intent(target, Product.SPOT, Side.BUY, Decimal("0.1"))
        self.assertIs(validate(target, intent, decision).verdict, Verdict.ALLOW)

    def test_allocation_absolute_sum_must_stay_within_budget(self):
        config = replace(
            self.scenario.config,
            allocations=(
                replace(
                    self.scenario.config.allocations[0],
                    spot_weight=Decimal("0.9"),
                    perp_weight=Decimal("0.5"),
                ),
            ),
        )
        decision = self.decision_at(DECISION_AT, config=config)
        result = plan(decision)
        self.assertEqual(result.intents, ())
        self.assertTrue(any("配比" in reason for reason in result.target.reasons))

    def hedge_config(self):
        return replace(
            self.scenario.config,
            allocations=(
                replace(
                    self.scenario.config.allocations[0],
                    spot_weight=Decimal("0.5"),
                    perp_weight=Decimal("-0.5"),
                ),
            ),
        )

    def hedge_signal(self):
        return replace(
            self.scenario.signals[0],
            perp_entry_price=Decimal("10000"),
            perp_stop_price=Decimal("10500"),
        )

    def test_hedge_route_generates_and_approves_both_legs(self):
        decision = self.decision_at(
            DECISION_AT, config=self.hedge_config(), signal=self.hedge_signal()
        )
        result = plan(decision)
        quantities = {
            row.product: row.quantity for row in result.target.target_positions
        }
        # 预算 100；现货风险 500 → 0.1 BTC，空头永续风险 500 → 0.1 BTC = 10 张。
        self.assertEqual(quantities[Product.SPOT], Decimal("0.1"))
        self.assertEqual(quantities[Product.PERP], Decimal("-10"))
        self.assertEqual(len(result.intents), 2)
        sides = {intent.product: intent.side for intent in result.intents}
        self.assertIs(sides[Product.SPOT], Side.BUY)
        self.assertIs(sides[Product.PERP], Side.SELL)
        approvals = validate_batch(result.target, result.intents, decision)
        self.assertEqual(
            [row.verdict for row in approvals], [Verdict.ALLOW, Verdict.ALLOW]
        )

    def test_hedge_route_without_per_leg_stop_is_visible(self):
        decision = self.decision_at(DECISION_AT, config=self.hedge_config())
        result = plan(decision)
        self.assertEqual(result.intents, ())
        self.assertTrue(
            any(
                "对冲腿" in reason and "perp_entry_price" in reason
                for reason in result.target.reasons
            )
        )
        target = self.target_with(decision, Decimal("0.1"), Decimal("0"))
        intent = self.manual_intent(target, Product.PERP, Side.SELL, Decimal("10"))
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(
            any("对冲腿缺少独立止损" in reason for reason in approval.reasons)
        )

    def test_hedge_leg_stop_must_be_above_entry(self):
        signal = replace(self.hedge_signal(), perp_stop_price=Decimal("9500"))
        decision = self.decision_at(
            DECISION_AT, config=self.hedge_config(), signal=signal
        )
        result = plan(decision)
        self.assertEqual(result.intents, ())
        self.assertTrue(
            any("永续腿止损方向" in reason for reason in result.target.reasons)
        )
        target = self.target_with(decision, Decimal("0.1"), Decimal("0"))
        intent = self.manual_intent(target, Product.PERP, Side.SELL, Decimal("10"))
        approval = validate(target, intent, decision)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertTrue(any("对冲腿止损方向" in reason for reason in approval.reasons))

    def test_degraded_plan_marks_reasons_and_keeps_mode_binding(self):
        early = self.decision_at(datetime.fromisoformat("2026-01-01T10:00:02Z"))
        result = plan(early)
        self.assertEqual(result.intents, ())
        self.assertTrue(result.target.reasons)
        self.assertTrue(
            all(reason.startswith("规划降级：") for reason in result.target.reasons)
        )
        self.assertEqual(result.target.mode, early.account.mode)
        intent = self.manual_intent(
            result.target, Product.SPOT, Side.BUY, Decimal("0.1")
        )
        approval = validate(result.target, intent, early)
        self.assertIs(approval.verdict, Verdict.REJECT)
        self.assertFalse(any("模式" in reason for reason in approval.reasons))


if __name__ == "__main__":
    unittest.main()
