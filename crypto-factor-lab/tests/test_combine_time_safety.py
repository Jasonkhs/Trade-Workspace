"""有足够历史时，成熟标签筛选仍必须阻断未来收益污染。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest


def research_matrix():
    random = np.random.default_rng(101)
    dates = pd.date_range("2022-01-01", periods=110, tz="UTC")
    symbols = [f"ASSET{position:02d}" for position in range(16)]
    factors = {
        name: pd.DataFrame(
            random.normal(size=(len(dates), len(symbols))), index=dates, columns=symbols
        )
        for name in ["first", "second"]
    }
    rows = []
    for date in dates:
        outcomes = 0.1 * factors["first"].loc[date] + random.normal(
            0, 0.15, len(symbols)
        )
        ranks = outcomes.rank(pct=True)
        for symbol in symbols:
            rows.append(
                {
                    "date": date,
                    "symbol": symbol,
                    "return": outcomes[symbol],
                    "excess_return": outcomes[symbol] - outcomes.mean(),
                    "rank": ranks[symbol],
                    "entry_time": date + pd.Timedelta(days=1),
                    "label_end": date + pd.Timedelta(days=8),
                    "available_at": date + pd.Timedelta(days=8),
                }
            )
    return factors, pd.DataFrame(rows).set_index(["date", "symbol"]), dates[90]


def test_purge_and_embargo_remove_boundary_overlap():
    from combine import purged_matured_labels

    _, labels, decision = research_matrix()
    kept = purged_matured_labels(labels, decision, embargo_days=7, horizon=7)
    assert len(kept) > 0
    assert (kept["available_at"] <= decision).all()
    assert (kept["label_end"] + pd.Timedelta(days=7) <= decision).all()
    rejected = labels.loc[labels["label_end"] > decision - pd.Timedelta(days=7)]
    assert kept.index.intersection(rejected.index).empty


@pytest.mark.parametrize("method", ["icir", "fama_macbeth", "lightgbm"])
def test_unmatured_labels_cannot_change_predictions(method, panel_bundle):
    import copy

    from combine import combine_with_diagnostics
    from data import PITDataLoader

    factors, labels, decision = research_matrix()
    config = {
        "combine": {
            "embargo_days": 7,
            "icir": {"min_obs": 5},
            "fama_macbeth": {"min_obs": 5},
            "lightgbm": {
                "min_train_rows": 100,
                "min_train_dates": 20,
                "params": {"n_estimators": 10, "verbosity": -1, "n_jobs": 1},
            },
        }
    }
    loader = PITDataLoader(panel_bundle)
    original, diagnostics = combine_with_diagnostics(
        factors, decision, method=method, labels=labels, loader=loader, config=config
    )
    changed = copy.deepcopy(labels)
    immature = changed["available_at"] > decision
    changed.loc[immature, "excess_return"] = (
        changed.loc[immature, "excess_return"] * -1000
    )
    changed.loc[immature, "rank"] = 1 - changed.loc[immature, "rank"]
    after, _ = combine_with_diagnostics(
        factors, decision, method=method, labels=changed, loader=loader, config=config
    )
    pd.testing.assert_series_equal(original, after)
    assert not diagnostics.get("degraded", False), diagnostics
