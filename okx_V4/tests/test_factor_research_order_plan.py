"""验证因子筛查的时间边界与订单闸门的失败关闭行为。"""

import json

import numpy as np
import pandas as pd
import pytest

from backtest.factor_screen import screen_factors
from backtest.run_backtest import synthetic_ohlcv
from execution.factor_order_plan import plan_factor_order


def test_factor_screen_ignores_prices_after_validation_end():
    bars = synthetic_ohlcv(bars=3000, seed=11)
    interval_ms = 3_600_000
    train_end = 1800 * interval_ms
    valid_end = 2500 * interval_ms
    kwargs = {"train_end_ms": train_end, "valid_end_ms": valid_end,
              "horizon": 6, "min_observations": 30}
    baseline = screen_factors(bars, **kwargs)

    changed = bars.copy()
    changed.loc[changed.ts >= valid_end, ["open", "high", "low", "close"]] *= 5.0
    changed.loc[changed.ts >= valid_end, "volume"] *= 4.0
    altered = screen_factors(changed, **kwargs)

    assert baseline == altered
    assert baseline["status"] == "research_only_no_order_approval"
    assert baseline["candidate_trials"] == 12
    assert "z_rsi_reversal_14" in baseline["factors"]
    assert "z_low_atr_pct_14" in baseline["factors"]
    assert baseline["limitations"][0] == "funding_not_included"


def test_factor_screen_rejects_invalid_boundaries_and_costs():
    bars = synthetic_ohlcv(bars=300)
    with pytest.raises(ValueError, match="train_end_ms"):
        screen_factors(bars, train_end_ms=100, valid_end_ms=100)
    with pytest.raises(ValueError, match="fees"):
        screen_factors(bars, train_end_ms=100, valid_end_ms=200,
                       fee_per_side=-0.01)


def test_factor_screen_constant_market_produces_valid_json_without_claims():
    count = 500
    bars = pd.DataFrame({
        "ts": np.arange(count, dtype="int64") * 3_600_000,
        "open": 100.0, "high": 101.0, "low": 99.0,
        "close": 100.0, "volume": 10.0,
    })
    result = screen_factors(bars, train_end_ms=300 * 3_600_000,
                            valid_end_ms=450 * 3_600_000, min_observations=2)
    assert all(row["valid"]["status"] == "insufficient_observations"
               for row in result["factors"].values())
    json.dumps(result, allow_nan=False)


def test_order_plan_requires_approval_forecast_and_complete_costs():
    kwargs = {"desired_direction": 1, "current_direction": 0,
              "expected_directional_return": 0.004}
    assert plan_factor_order(**kwargs).reason == "research_not_approved"
    assert plan_factor_order(**kwargs, research_approved=True).reason == "risk_not_approved"
    approved = {**kwargs, "research_approved": True, "risk_approved": True}
    assert plan_factor_order(**approved).reason == "missing_cost_or_forecast"
    assert plan_factor_order(**approved, conservative_funding_cost=0.003).reason == (
        "insufficient_after_cost_edge"
    )
    order = plan_factor_order(**approved, conservative_funding_cost=0.0004,
                              edge_buffer=0.0005)
    assert order.action == "open"
    assert order.side == "buy"
    assert order.estimated_edge == pytest.approx(0.0017)


def test_order_plan_closes_before_reversal_even_without_forecast():
    plan = plan_factor_order(-1, 1)
    assert (plan.action, plan.side) == ("close", "sell")
    assert plan_factor_order(0, -1).side == "buy"
    assert plan_factor_order(1, 1).action == "hold"
    assert plan_factor_order(0, 0).action == "hold"


def test_order_plan_rejects_invalid_numbers_and_direction():
    with pytest.raises(ValueError, match="directions"):
        plan_factor_order(True, 0)
    with pytest.raises(ValueError, match="fee_per_side"):
        plan_factor_order(1, 0, fee_per_side=np.nan)
    with pytest.raises(ValueError, match="conservative_funding_cost"):
        plan_factor_order(1, 0, research_approved=True, risk_approved=True,
                          expected_directional_return=0.01,
                          conservative_funding_cost=-0.001)
    with pytest.raises(ValueError, match="expected_directional_return"):
        plan_factor_order(1, 0, research_approved=True, risk_approved=True,
                          expected_directional_return=True,
                          conservative_funding_cost=0.0)


def test_order_plan_does_not_infer_return_from_factor_score():
    # 因子分数不是收益率；没有单独校准的方向收益预测，始终不允许开仓。
    plan = plan_factor_order(-1, 0, research_approved=True, risk_approved=True,
                             conservative_funding_cost=0.0)
    assert plan.action == "hold"
    assert plan.estimated_edge is None
