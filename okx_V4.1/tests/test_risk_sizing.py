import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from risk.risk_sizing import (
    StrictSizingResult,
    dynamic_leverage_ceiling,
    size_position,
    strict_half_kelly,
)


def _high_edge_returns(n=200):
    return np.array([0.1, 0.1002] * (n // 2))


def test_dynamic_leverage_ceiling_is_between_1_and_50():
    for trend, vol in [(0.0, 3.0), (0.2, 1.5), (0.5, 1.2), (0.9, 0.5), (1.0, 0.1)]:
        lev = dynamic_leverage_ceiling(trend, vol, exchange_max=50, runtime_cap=50)
        assert 1 <= lev <= 50


def test_dynamic_leverage_ceiling_respects_runtime_and_exchange_caps():
    assert dynamic_leverage_ceiling(1.0, 0.05, exchange_max=50, runtime_cap=2) == 2
    assert dynamic_leverage_ceiling(1.0, 0.05, exchange_max=50, runtime_cap=50) == 50
    assert dynamic_leverage_ceiling(0.1, 0.05, exchange_max=50, runtime_cap=50) == 1
    assert dynamic_leverage_ceiling(1.0, 0.05, exchange_max=999, runtime_cap=999) == 50
    assert dynamic_leverage_ceiling(1.0, 0.05, exchange_max=3, runtime_cap=50) == 3


def test_strict_half_kelly_insufficient_observations():
    r = strict_half_kelly(np.array([0.001] * 10), min_obs=150)
    assert r["fraction"] == 0.0 and r["reason"] == "insufficient_observations"


def test_strict_half_kelly_non_positive_edge():
    r = strict_half_kelly(np.full(200, -0.001), min_obs=150)
    assert r["fraction"] == 0.0 and r["reason"] == "non_positive_edge"


def test_strict_half_kelly_unstable_variance():
    r = strict_half_kelly(np.full(200, 0.001), min_obs=150)
    assert r["fraction"] == 0.0 and r["reason"] == "unstable_variance"


def test_strict_half_kelly_matches_half_shrink_formula():
    rets = np.array([-1.0, 1.0002] * 250)
    mu = rets.mean()
    var = rets.var(ddof=1)
    assert mu > 0
    r = strict_half_kelly(
        rets, min_obs=150, shrink=0.25,
        max_fraction_of_equity=0.30, max_leverage=50.0,
    )
    assert r["reason"] == "ok"
    assert abs(r["fraction"] - 0.5 * 0.25 * (mu / var)) < 1e-12
    assert r["fraction"] < 0.30


def test_strict_half_kelly_clipped_to_cap():
    r = strict_half_kelly(
        _high_edge_returns(200), min_obs=150, shrink=0.25,
        max_fraction_of_equity=0.30, max_leverage=2.0,
    )
    assert r["reason"] == "ok"
    assert r["fraction"] == 0.30


def test_strict_half_kelly_rejects_shrink_above_one():
    with pytest.raises(ValueError):
        strict_half_kelly(np.array([0.1] * 200), shrink=1.5)


def test_size_position_fails_closed_on_insufficient_kelly():
    res = size_position(np.array([0.001] * 10), 10000.0, 0.5, 0.5, 0.01, 0.002, min_obs=150)
    assert res.notional == 0.0
    assert res.reason == "insufficient_observations"


def test_size_position_respects_stop_risk_budget():
    rets = _high_edge_returns(200)
    res = size_position(
        rets, 10000.0, 0.5, 0.5, 0.01, 0.002,
        risk_pct=0.0025, max_instrument_pct=1.0, min_obs=150,
    )
    assert res.reason == "ok"
    assert abs(res.notional - (10000.0 * 0.0025) / (0.01 + 0.002)) < 1e-9


def test_size_position_respects_dynamic_leverage_ceiling():
    rets = _high_edge_returns(200)
    low = size_position(
        rets, 10000.0, 0.1, 0.1, 0.01, 0.002,
        risk_pct=10.0, max_instrument_pct=10.0, max_fraction_of_equity=10.0,
        min_obs=150, shrink=1.0, runtime_cap=50,
    )
    high = size_position(
        rets, 10000.0, 0.99, 0.1, 0.01, 0.002,
        risk_pct=10.0, max_instrument_pct=10.0, max_fraction_of_equity=10.0,
        min_obs=150, shrink=1.0, runtime_cap=50,
    )
    assert low.leverage == 1 and low.dynamic_leverage_cap == 1
    assert high.leverage == 50 and high.dynamic_leverage_cap == 50
    assert abs(low.notional - 10000.0) < 1e-9
    assert abs(high.notional - 10000.0 * 10.0) < 1e-9
    assert abs(high.margin_required - high.notional / 50.0) < 1e-9


def test_size_position_result_fields_consistent():
    res = size_position(_high_edge_returns(200), 10000.0, 0.5, 0.5, 0.01, 0.002)
    assert isinstance(res, StrictSizingResult)
    assert res.dynamic_leverage_cap == res.leverage
    assert abs(res.margin_required - res.notional / res.leverage) < 1e-12


def test_size_position_below_minimum_notional():
    res = size_position(
        _high_edge_returns(200), 100.0, 0.5, 0.5, 0.01, 0.002,
        risk_pct=0.0025, max_instrument_pct=0.15, min_obs=150, min_notional=1000.0,
    )
    assert res.notional == 0.0
    assert res.reason == "below_minimum_notional"


def test_size_position_rejects_invalid_equity():
    with pytest.raises(ValueError):
        size_position(np.array([0.1] * 200), 0.0, 0.5, 0.5, 0.01, 0.002)


def test_size_position_rejects_negative_stop():
    with pytest.raises(ValueError):
        size_position(np.array([0.1] * 200), 10000.0, 0.5, 0.5, -0.01, 0.002)
