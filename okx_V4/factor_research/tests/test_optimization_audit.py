"""独立复算组合约束，不依赖求解器自报合法。"""

import numpy as np
import pandas as pd
import pytest
from execution_fixtures import diagonal_risk

from optimize import optimize_portfolio


def inputs():
    symbols = list("ABCDEF")
    return {
        "alpha": pd.Series([3.0, 2.0, 1.0, -1.0, -2.0, -3.0], index=symbols),
        "risk": diagonal_risk(symbols, [0.8, 1.0, 1.2, 0.8, 1.0, 1.2]),
        "previous_weights": pd.Series(0.0, index=symbols),
        "adv": pd.Series(100_000.0, index=symbols),
        "shortable": pd.Series(True, index=symbols),
        "sectors": pd.Series(
            ["L1", "L1", "DeFi", "DeFi", "Game", "Game"], index=symbols
        ),
        "funding": pd.Series(0.0, index=symbols),
        "nav": 1e6,
        "config": {
            "optimize": {
                "impact_coef": 0.0,
                "turnover_penalty": 0.0,
                "alpha_scale": 1.0,
                "participation_rate": 0.1,
                "max_turnover": 0.04,
            }
        },
    }


def test_nonzero_solution_respects_every_constraint_and_nav_units():
    case = inputs()
    case["shortable"]["F"] = False
    result = optimize_portfolio(**case)
    weights = result["weights"]
    assert result["diagnostics"]["feasible"]
    assert weights.abs().sum() > 0.001
    assert abs(weights.sum()) < 1e-6
    assert abs(weights @ case["risk"]["beta"]) < 1e-6
    assert weights.abs().max() <= 0.05 + 1e-6
    assert weights.abs().sum() <= 1.5 + 1e-6
    assert weights.groupby(case["sectors"]).sum().abs().max() <= 0.1 + 1e-6
    assert weights["F"] >= -1e-6
    assert (weights.abs() * case["nav"] <= 0.1 * case["adv"] + 1.0).all()
    assert weights.abs().sum() <= 0.04 + 1e-6


def test_infeasible_portfolio_does_not_fabricate_a_safe_solution():
    case = inputs()
    case["previous_weights"]["A"] = 0.5
    case["adv"]["A"] = 0.0
    result = optimize_portfolio(**case)
    assert result["status"] == "infeasible_hold_previous"
    assert not result["diagnostics"]["feasible"]
    assert result["diagnostics"]["execution_policy"] == "hold_no_trade"
    np.testing.assert_allclose(
        result["weights"].reindex(case["previous_weights"].index),
        case["previous_weights"],
    )


def test_excluded_short_position_can_be_bought_back_to_zero():
    case = inputs()
    case["alpha"] = case["alpha"].drop("A") * 0
    case["previous_weights"]["A"] = -0.04
    case["previous_weights"]["B"] = 0.04
    case["adv"] *= 100
    case["config"]["optimize"]["max_turnover"] = 1.0
    result = optimize_portfolio(**case)
    assert result["diagnostics"]["feasible"]
    assert abs(result["weights"]["A"]) < 1e-5, (
        "退出币池的空头必须允许买回，不能固定delta<=0"
    )


def test_btc_hedge_uses_btc_and_neutralizes_known_beta():
    from backtest.helpers import _baseline_targets, default_config

    scores = pd.Series({"BTC": 0.0, "ALPHA": 2.0, "BETA": 1.0, "C": -1.0, "D": -2.0})
    betas = pd.Series({"BTC": 1.0, "ALPHA": 1.5, "BETA": 0.5, "C": 0.8, "D": 1.2})
    weights, diagnostics = _baseline_targets(
        "long_hedged",
        scores,
        {"beta": betas},
        pd.Series(True, index=scores.index),
        default_config(),
    )
    assert diagnostics["hedge_symbol"] == "BTC"
    assert weights["BTC"] < 0
    assert weights @ betas == pytest.approx(0.0, abs=1e-12)
