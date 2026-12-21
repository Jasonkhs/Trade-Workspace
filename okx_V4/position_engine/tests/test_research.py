"""单 BTC 方向研究基准的合成用例。

所有数值均为合成值，只用于核对公式和边界，不代表历史业绩或样本外结果。
"""

import json
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from pme.contracts import (
    DecisionInput,
    Direction,
    ForecastBundle,
    RiskSnapshot,
    load_scenario,
    to_wire,
)
from pme.research import RESEARCH_SCOPE, ResearchAssumptions, evaluate

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "scenario.json"
DECISION_AT = datetime.fromisoformat("2026-01-01T10:00:04Z")
AVAILABLE_AT = datetime.fromisoformat("2026-01-01T10:00:03Z")
EXPIRES_AT = datetime.fromisoformat("2026-01-01T12:00:00Z")


class ResearchTest(unittest.TestCase):
    def setUp(self):
        self.scenario = load_scenario(FIXTURE)
        self.forecast = ForecastBundle(
            model_version="synthetic-forecast-1",
            available_at=AVAILABLE_AT,
            horizon_seconds=3600,
            expected_return=Decimal("0.02"),
            estimation_error=Decimal("0.005"),
        )
        self.risk = RiskSnapshot(
            snapshot_id="synthetic-risk",
            risk_version="synthetic-risk-1",
            available_at=AVAILABLE_AT,
            expires_at=EXPIRES_AT,
            basis_stress_fraction=Decimal("0.001"),
            volatility=Decimal("0.10"),
        )
        self.signal = self.scenario.signals[0]
        self.decision = DecisionInput(
            decision_at=DECISION_AT,
            config=self.scenario.config,
            instruments=self.scenario.instruments,
            markets=self.scenario.markets,
            signal=self.signal,
            account=self.scenario.initial_account,
            risk=self.risk,
            forecast=self.forecast,
        )
        self.assumptions = ResearchAssumptions(
            risk_horizon_seconds=3600,
            robust_z=Decimal("1.5"),
            volatility_target=Decimal("0.02"),
        )

    def evaluate(self, **changes: object):
        decision = replace(self.decision, **changes)
        return evaluate(decision, self.assumptions)

    def test_exact_frictionless_unconstrained_example(self):
        result = self.evaluate()

        # 全凯利 0.02 / 0.10² = 2；半凯利 1；稳健 μ = 0.02 − 1.5×0.005 = 0.0125，
        # 稳健半凯利 0.5×0.0125/0.01 = 0.625，未触发 0.8 的组合上限。
        self.assertEqual(result.full_kelly_fraction, Decimal("2"))
        self.assertEqual(result.half_kelly_fraction, Decimal("1"))
        self.assertEqual(result.robust_mu, Decimal("0.0125"))
        self.assertEqual(result.robust_half_kelly_fraction, Decimal("0.625"))
        self.assertEqual(result.cap_fraction, Decimal("0.8"))
        self.assertEqual(result.constrained_fraction, Decimal("0.625"))
        self.assertEqual(result.net_exposure_usdt, Decimal("6250"))
        self.assertEqual(result.target_btc, Decimal("0.625"))
        self.assertEqual(result.reasons, ())

        # 固定风险 1%×10000/500 = 0.2；波动目标 0.02/0.10 = 0.2，均为净敞口/权益。
        self.assertEqual(result.fixed_risk_net_fraction, Decimal("0.2"))
        self.assertEqual(result.volatility_target_net_fraction, Decimal("0.2"))
        self.assertEqual(result.expected_return, Decimal("0.02"))
        self.assertEqual(result.signed_expected_return, Decimal("0.02"))
        self.assertEqual(result.volatility, Decimal("0.10"))
        self.assertEqual(result.variance, Decimal("0.01"))
        self.assertEqual(result.input_fingerprint, self.decision.fingerprint)
        self.assertEqual(result.scope, RESEARCH_SCOPE)

    def test_constraint_shrinks_only_the_constrained_value(self):
        config = replace(self.scenario.config, max_abs_net_exposure=Decimal("0.3"))
        result = self.evaluate(config=config)

        self.assertEqual(result.cap_fraction, Decimal("0.3"))
        self.assertEqual(result.constrained_fraction, Decimal("0.3"))
        self.assertEqual(result.net_exposure_usdt, Decimal("3000"))
        self.assertEqual(result.target_btc, Decimal("0.3"))
        # 参考值本身不受约束影响。
        self.assertEqual(result.full_kelly_fraction, Decimal("2"))
        self.assertEqual(result.robust_half_kelly_fraction, Decimal("0.625"))
        self.assertTrue(
            any("净敞口上限" in reason for reason in result.reasons),
            result.reasons,
        )

    def test_gross_exposure_cap_can_bind(self):
        config = replace(self.scenario.config, max_gross_exposure=Decimal("0.4"))
        result = self.evaluate(config=config)

        self.assertEqual(result.cap_fraction, Decimal("0.4"))
        self.assertEqual(result.constrained_fraction, Decimal("0.4"))
        self.assertTrue(
            any("总敞口上限" in reason for reason in result.reasons),
            result.reasons,
        )

    def test_short_signal_uses_the_same_magnitude_with_negative_sign(self):
        signal = replace(
            self.signal, direction=Direction.SHORT, stop_price=Decimal("10500")
        )
        forecast = replace(
            self.forecast,
            expected_return=Decimal("-0.03"),
            estimation_error=Decimal("0.004"),
        )
        result = self.evaluate(signal=signal, forecast=forecast)

        self.assertEqual(result.direction, Direction.SHORT)
        self.assertEqual(result.signed_expected_return, Decimal("0.03"))
        self.assertEqual(result.robust_mu, Decimal("0.024"))
        self.assertEqual(result.full_kelly_fraction, Decimal("-3"))
        self.assertEqual(result.half_kelly_fraction, Decimal("-1.5"))
        self.assertEqual(result.robust_half_kelly_fraction, Decimal("-1.2"))
        self.assertEqual(result.constrained_fraction, Decimal("-0.8"))
        self.assertEqual(result.net_exposure_usdt, Decimal("-8000"))
        self.assertEqual(result.target_btc, Decimal("-0.8"))
        self.assertEqual(result.fixed_risk_net_fraction, Decimal("-0.2"))
        self.assertEqual(result.volatility_target_net_fraction, Decimal("-0.2"))

    def test_noise_makes_the_robust_target_exactly_zero(self):
        forecast = replace(
            self.forecast,
            expected_return=Decimal("0.001"),
            estimation_error=Decimal("0.002"),
        )
        result = self.evaluate(forecast=forecast)

        self.assertEqual(result.full_kelly_fraction, Decimal("0.1"))
        self.assertEqual(result.half_kelly_fraction, Decimal("0.05"))
        self.assertEqual(result.robust_mu, Decimal("0"))
        self.assertEqual(result.robust_half_kelly_fraction, Decimal("0"))
        self.assertEqual(result.constrained_fraction, Decimal("0"))
        self.assertEqual(result.net_exposure_usdt, Decimal("0"))
        self.assertEqual(result.target_btc, Decimal("0"))
        self.assertTrue(
            any("稳健 μ 非正" in reason for reason in result.reasons),
            result.reasons,
        )

    def test_unknown_fixed_risk_input_is_none_not_zero(self):
        signal = replace(self.signal, stop_price=None)
        result = self.evaluate(signal=signal)

        self.assertIsNone(result.fixed_risk_net_fraction)
        self.assertTrue(
            any("缺少止损价" in reason for reason in result.reasons),
            result.reasons,
        )
        # 固定风险参考值缺失不影响凯利结果。
        self.assertEqual(result.robust_half_kelly_fraction, Decimal("0.625"))

    def test_missing_volatility_target_is_none_not_zero(self):
        assumptions = replace(self.assumptions, volatility_target=None)
        result = evaluate(self.decision, assumptions)

        self.assertIsNone(result.volatility_target_net_fraction)
        self.assertTrue(
            any("未提供波动目标" in reason for reason in result.reasons),
            result.reasons,
        )

    def test_horizon_mismatch_requires_explicit_confirmation(self):
        assumptions = replace(self.assumptions, risk_horizon_seconds=1800)
        with self.assertRaises(ValueError) as context:
            evaluate(self.decision, assumptions)
        self.assertIn("期限口径不一致", str(context.exception))

        confirmed = replace(assumptions, confirm_horizon_mismatch=True)
        result = evaluate(self.decision, confirmed)
        self.assertTrue(result.horizon_mismatch_confirmed)
        self.assertEqual(result.risk_horizon_seconds, 1800)
        self.assertEqual(result.robust_half_kelly_fraction, Decimal("0.625"))
        self.assertTrue(
            any("显式确认" in reason for reason in result.reasons),
            result.reasons,
        )

    def test_unknown_volatility_is_rejected(self):
        for volatility in (None, Decimal("0"), Decimal("-0.1"), Decimal("NaN")):
            with self.subTest(volatility=volatility):
                risk = replace(self.risk, volatility=volatility)
                with self.assertRaises(ValueError) as context:
                    self.evaluate(risk=risk)
                self.assertIn("波动率", str(context.exception))

    def test_future_and_expired_snapshots_are_rejected(self):
        future = datetime.fromisoformat("2026-01-01T10:00:05Z")
        expired = DECISION_AT
        cases = (
            ("forecast", replace(self.forecast, available_at=future), "未来"),
            ("risk_available", replace(self.risk, available_at=future), "未来"),
            ("risk_expired", replace(self.risk, expires_at=expired), "过期"),
            ("signal_available", replace(self.signal, available_at=future), "未来"),
            ("signal_expired", replace(self.signal, expires_at=expired), "过期"),
        )
        for name, value, message in cases:
            with self.subTest(case=name):
                with self.assertRaises(ValueError) as context:
                    self.evaluate(**{name.split("_")[0]: value})
                self.assertIn(message, str(context.exception))

    def test_missing_components_are_rejected_not_zeroed(self):
        cases = (
            ("forecast", None, "ForecastBundle"),
            ("risk", None, "RiskSnapshot"),
            ("signal", None, "方向信号"),
            ("signal", replace(self.signal, direction=Direction.FLAT), "flat"),
        )
        for name, value, message in cases:
            with self.subTest(case=name):
                with self.assertRaises(ValueError) as context:
                    self.evaluate(**{name: value})
                self.assertIn(message, str(context.exception))

    def test_invalid_numbers_are_rejected(self):
        cases = (
            (replace(self.forecast, expected_return=Decimal("NaN")), "有限"),
            (replace(self.forecast, estimation_error=Decimal("-0.001")), "估计误差"),
            (replace(self.forecast, horizon_seconds=0), "预测期限"),
            (replace(self.risk, volatility=Decimal("0")), "波动率"),
        )
        for forecast_or_risk, message in cases:
            with self.subTest(message=message):
                changes = (
                    {"forecast": forecast_or_risk}
                    if isinstance(forecast_or_risk, ForecastBundle)
                    else {"risk": forecast_or_risk}
                )
                with self.assertRaises(ValueError) as context:
                    self.evaluate(**changes)
                self.assertIn(message, str(context.exception))

    def test_non_positive_equity_and_missing_price_are_rejected(self):
        account = replace(self.scenario.initial_account, equity=Decimal("0"))
        with self.assertRaises(ValueError) as context:
            self.evaluate(account=account)
        self.assertIn("净值", str(context.exception))

        with self.assertRaises(ValueError) as context:
            self.evaluate(markets=(), signal=replace(self.signal, entry_price=None))
        self.assertIn("价格", str(context.exception))

    def test_invalid_assumptions_are_rejected(self):
        cases = (
            replace(self.assumptions, risk_horizon_seconds=0),
            replace(self.assumptions, robust_z=Decimal("-1")),
            replace(self.assumptions, max_net_fraction=Decimal("0")),
            replace(self.assumptions, max_net_fraction=Decimal("1.5")),
            replace(self.assumptions, volatility_target=Decimal("0")),
        )
        for assumptions in cases:
            with self.subTest(assumptions=assumptions):
                with self.assertRaises(ValueError):
                    evaluate(self.decision, assumptions)

    def test_result_is_stable_and_wire_serializable(self):
        first = self.evaluate()
        second = self.evaluate()
        self.assertEqual(first, second)

        wire = to_wire(first)
        payload = json.dumps(wire, ensure_ascii=False)
        self.assertIn(RESEARCH_SCOPE, payload)
        self.assertEqual(wire["constrained_fraction"], "0.625")
        self.assertEqual(wire["decision_at"], "2026-01-01T10:00:04Z")
        self.assertEqual(wire["direction"], "long")
        self.assertEqual(wire["assumptions"]["risk_horizon_seconds"], 3600)
        self.assertEqual(wire["assumptions"]["robust_z"], "1.5")
        self.assertEqual(wire["net_exposure_usdt"], "6250")


if __name__ == "__main__":
    unittest.main()
