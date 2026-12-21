"""标签使用可执行价格，明确成熟时点。"""

from __future__ import annotations

import numpy as np
import pandas as pd


def test_labels_start_after_signal_and_mature_after_holding_period(panel_bundle):
    from evaluation import make_labels

    horizon = 7
    labels = make_labels(panel_bundle, horizon=horizon, execution_delay=1)
    assert {
        "return",
        "excess_return",
        "rank",
        "entry_time",
        "label_end",
        "available_at",
    }.issubset(labels.columns)
    date = pd.Timestamp("2023-04-01", tz="UTC")
    row = labels.loc[(date, "ALPHA")]
    assert row["entry_time"] > date
    assert row["label_end"] >= row["entry_time"] + pd.Timedelta(days=horizon)
    assert row["available_at"] >= row["label_end"]
    assert np.isfinite(row["return"])


def test_labels_depend_on_execution_open_not_signal_close(panel_bundle):
    import copy

    from evaluation import make_labels

    day = pd.Timestamp("2023-04-01", tz="UTC")
    changed = copy.deepcopy(panel_bundle)
    signal_mask = (changed.prices["date"] == day) & (
        changed.prices["symbol"] == "ALPHA"
    )
    changed.prices.loc[signal_mask, "close"] *= 50
    original = make_labels(panel_bundle, horizon=7, execution_delay=1)
    modified = make_labels(changed, horizon=7, execution_delay=1)
    assert (
        original.loc[(day, "ALPHA"), "return"] == modified.loc[(day, "ALPHA"), "return"]
    )


def test_longer_execution_delay_changes_entry_and_maturity(panel_bundle):
    from evaluation import make_labels

    day = pd.Timestamp("2023-04-01", tz="UTC")
    normal = make_labels(panel_bundle, horizon=7, execution_delay=1).loc[(day, "ALPHA")]
    delayed = make_labels(panel_bundle, horizon=7, execution_delay=2).loc[
        (day, "ALPHA")
    ]
    assert delayed["entry_time"] == normal["entry_time"] + pd.Timedelta(days=1)
    assert delayed["label_end"] == normal["label_end"] + pd.Timedelta(days=1)


def test_last_rows_without_completed_labels_are_not_training_samples(panel_bundle):
    from evaluation import make_labels

    labels = make_labels(panel_bundle, horizon=7, execution_delay=1)
    last_day = panel_bundle.prices["date"].max()
    complete = labels.dropna(subset=["return"])
    assert (complete["label_end"] <= last_day).all()
    assert (complete["available_at"] <= last_day).all()
    alive = complete.loc[complete.index.get_level_values("symbol") == "ALPHA"]
    signal_dates = alive.index.get_level_values("date")
    assert (signal_dates + pd.Timedelta(days=8) <= last_day).all(), (
        "存活标的样本末尾不能伪造退市标签"
    )


def test_missing_exit_price_does_not_use_unrelated_future_terminal_price(panel_bundle):
    import copy

    from evaluation import make_labels

    bundle = copy.deepcopy(panel_bundle)
    day = pd.Timestamp("2023-04-01", tz="UTC")
    planned_exit = day + pd.Timedelta(days=8)
    missing = (bundle.prices["date"] == planned_exit) & (
        bundle.prices["symbol"] == "ALPHA"
    )
    bundle.prices.loc[missing, "open"] = np.nan
    labels = make_labels(bundle, horizon=7, execution_delay=1)
    key = (day, "ALPHA")
    if key in labels.index:
        assert pd.isna(labels.loc[key, "return"]), "缺失退出价不能被全样本最后收盘填补"
