import sys
import os

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest.backtest_engine import run_signal_backtest
from backtest.data_loader import align_funding_events_to_bars, clean_ohlcv_frame
from backtest.performance import summarize
from backtest.walk_forward import walk_forward_splits


def test_funding_charges_position_held_at_settlement_open():
    # A long established at open[1] is held at open[1]'s settlement, so the
    # rate at open[1] is charged immediately rather than one bar later.
    bars = pd.DataFrame({
        "open": [10.0, 11.0, 12.0, 13.0],
        "signal": [1, 1, 1, 1],
        "funding": [0.0, 0.01, 0.0, 0.0],
    })
    result = run_signal_backtest(bars, funding_rate_col="funding")
    assert result.position.tolist() == [0, 1, 1, 1]
    assert result.funding_cost.iloc[0] == 0.0
    assert abs(result.funding_cost.iloc[1] - 0.01) < 1e-12
    assert result.funding_cost.iloc[2] == 0.0


def test_funding_skips_position_exited_at_settlement_open():
    # A long closed at open[2] is not held at open[2]'s settlement, so the
    # settlement rate there must not be charged.
    bars = pd.DataFrame({
        "open": [10.0, 11.0, 12.0, 13.0],
        "signal": [1, 0, 0, 0],
        "funding": [0.0, 0.0, 0.01, 0.0],
    })
    result = run_signal_backtest(bars, funding_rate_col="funding")
    assert result.position.tolist() == [0, 1, 0, 0]
    assert result.funding_cost.iloc[2] == 0.0


def test_funding_alignment_feeds_engine_settlement_snapshot():
    bars = pd.DataFrame({
        "ts": [0, 3_600_000, 7_200_000, 10_800_000],
        "open": [10.0, 11.0, 12.0, 13.0],
        "high": [11.0, 12.0, 13.0, 14.0],
        "low": [9.0, 10.0, 11.0, 12.0],
        "close": [10.5, 11.5, 12.5, 13.5],
        "volume": [1.0, 1.0, 1.0, 1.0],
    })
    funding = pd.DataFrame({
        "fundingTime": [0, 3_600_000, 7_200_000, 10_800_000],
        "realizedRate": [0.001, 0.002, -0.003, 0.004],
    })
    aligned = align_funding_events_to_bars(bars, funding)
    assert not aligned.funding_rate.isna().any()
    aligned = aligned.assign(signal=[1, -1, -1, -1])
    result = run_signal_backtest(aligned, funding_rate_col="funding_rate")
    # Long held at the 3.6M settlement pays its positive rate.
    assert abs(result.funding_cost.iloc[1] - 0.002) < 1e-12
    # Short held at the 7.2M settlement receives the negative rate as a credit.
    assert abs(result.funding_cost.iloc[2] - 0.003) < 1e-12


def test_walk_forward_splits_embargo_and_step():
    splits = list(walk_forward_splits(12, 4, 2, step_size=2, embargo=1))
    assert splits == [
        (slice(0, 4), slice(5, 7)),
        (slice(2, 6), slice(7, 9)),
        (slice(4, 8), slice(9, 11)),
    ]


def test_walk_forward_splits_rejects_invalid_inputs():
    for args in [(10, 0, 2), (10, 4, 0), (10, 4, 2, 0), (10, 4, 2, 2, -1)]:
        with pytest.raises(ValueError):
            list(walk_forward_splits(*args))
    with pytest.raises(ValueError):
        list(walk_forward_splits(10, 4.5, 2))
    with pytest.raises(ValueError):
        list(walk_forward_splits(10, True, 2))


def test_clean_ohlcv_require_contiguous_needs_interval():
    frame = pd.DataFrame({
        "ts": [0, 3_600_000], "open": [10.0, 11.0], "high": [11.0, 12.0],
        "low": [9.0, 10.0], "close": [10.5, 11.5], "volume": [1.0, 1.0],
    })
    with pytest.raises(ValueError, match="require_contiguous"):
        clean_ohlcv_frame(frame, require_contiguous=True)


def test_performance_reports_annualized_stats():
    stats = summarize([0.01, 0.01, 0.01, 0.01], periods_per_year=4)
    expected_total = (1.01 ** 4) - 1
    assert abs(stats["total_return"] - expected_total) < 1e-12
    assert abs(stats["annualized_return"] - expected_total) < 1e-12
    assert stats["annualized_volatility"] == 0.0
    assert stats["annualized_sharpe"] == 0.0
