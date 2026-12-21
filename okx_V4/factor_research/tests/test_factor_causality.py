"""因子验收：未来扰动不影响已发布因子。"""

from __future__ import annotations

import copy

import numpy as np
import pandas as pd


def test_all_eight_factors_are_invariant_to_future_values(
    panel_bundle, research_config
):
    from data import PITDataLoader
    from factors import compute_factors

    day = pd.Timestamp("2023-04-20", tz="UTC")
    dates = pd.DatetimeIndex([day - pd.Timedelta(days=1), day])
    mutated = copy.deepcopy(panel_bundle)
    for name in ("prices", "market", "derivs", "unlocks"):
        table = getattr(mutated, name)
        future = table["date"] > day
        for column in table.select_dtypes(include=np.number).columns:
            table.loc[future, column] = table.loc[future, column] * 100 + 12345
    baseline = compute_factors(PITDataLoader(panel_bundle), dates, research_config)
    actual = compute_factors(PITDataLoader(mutated), dates, research_config)
    assert len(baseline) == 8
    assert baseline.keys() == actual.keys()
    for name in baseline:
        assert isinstance(baseline[name], pd.DataFrame), name
        pd.testing.assert_frame_equal(baseline[name], actual[name], obj=name)


def test_factors_ignore_future_publication_of_historical_revisions(
    panel_bundle, research_config
):
    from data import PITDataLoader
    from factors import compute_factors

    day = pd.Timestamp("2023-04-20", tz="UTC")
    mutated = copy.deepcopy(panel_bundle)
    revision = mutated.prices.loc[
        (mutated.prices["symbol"] == "ALPHA") & (mutated.prices["date"] < day)
    ].copy()
    revision["close"] *= 100
    revision["available_at"] = day + pd.Timedelta(days=2)
    mutated.prices = pd.concat([mutated.prices, revision], ignore_index=True)
    dates = pd.DatetimeIndex([day])
    baseline = compute_factors(PITDataLoader(panel_bundle), dates, research_config)
    actual = compute_factors(PITDataLoader(mutated), dates, research_config)
    for name in baseline:
        pd.testing.assert_frame_equal(baseline[name], actual[name], obj=name)


def test_equal_combine_uses_only_current_cross_section():
    from combine import combine

    dates = pd.date_range("2023-01-01", periods=3, tz="UTC")
    first = pd.DataFrame(
        [[1.0, 3.0, -1.0], [2.0, 4.0, -2.0], [5.0, 6.0, 7.0]],
        index=dates,
        columns=["A", "B", "C"],
    )
    second = first * 2
    expected = (first.loc[dates[1]] + second.loc[dates[1]]) / 2
    score = combine({"first": first, "second": second}, dates[1], method="equal")
    np.testing.assert_allclose(
        score.reindex(expected.index).to_numpy(), expected.to_numpy()
    )
    first.loc[dates[2]] = 100_000
    second.loc[dates[2]] = -200_000
    after = combine({"first": first, "second": second}, dates[1], method="equal")
    pd.testing.assert_series_equal(score, after)
