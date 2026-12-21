"""日期分组、标签持有期剔除及真实LightGBM折外验证。"""

import numpy as np
import pandas as pd
import pytest
from test_combine_time_safety import research_matrix

from combine import combine_with_diagnostics, purged_kfold_splits, purged_matured_labels


def test_kfold_groups_dates_and_covers_each_validation_row_once():
    _, labels, _ = research_matrix()
    splits = purged_kfold_splits(labels, n_splits=3, embargo_days=7)
    validation_rows = []
    for training, validation in splits:
        training_dates = set(training.get_level_values("date"))
        validation_dates = set(validation.get_level_values("date"))
        assert training.intersection(validation).empty
        assert training_dates.isdisjoint(validation_dates)
        # 同一个日期的全部标的都属于同一个验证折。
        expected = labels.index[
            labels.index.get_level_values("date").isin(validation_dates)
        ]
        assert set(validation) == set(expected)
        validation_rows.extend(validation.tolist())
    assert len(validation_rows) == len(set(validation_rows)) == len(labels)
    assert set(validation_rows) == set(labels.index)


def test_kfold_purges_holding_overlap_and_applies_post_validation_embargo():
    _, labels, _ = research_matrix()
    bare = purged_kfold_splits(labels, n_splits=3, embargo_days=0)
    isolated = purged_kfold_splits(labels, n_splits=3, embargo_days=7)
    extra_removed = 0
    for (bare_training, _), (training, validation) in zip(bare, isolated):
        train = labels.loc[training]
        valid = labels.loc[validation]
        # 逐个验证样本核对真实持有区间，而非复制切分实现的布尔掩码。
        for entry, end in (
            valid[["entry_time", "label_end"]].drop_duplicates().itertuples(index=False)
        ):
            assert not ((train.entry_time <= end) & (train.label_end >= entry)).any()
        removed = bare_training.difference(training)
        extra_removed += len(removed)
        if len(removed):
            decision_dates = removed.get_level_values("date")
            assert (decision_dates > valid.label_end.max()).all()
            assert (
                decision_dates <= valid.label_end.max() + pd.Timedelta(days=7)
            ).all()
    assert extra_removed > 0, "必须实际剔除验证之后的embargo样本"


@pytest.mark.parametrize("folds", [1, True, 1.5, 200])
def test_kfold_rejects_invalid_fold_count(folds):
    _, labels, _ = research_matrix()
    with pytest.raises(ValueError):
        purged_kfold_splits(labels, n_splits=folds)


@pytest.mark.parametrize("embargo_days", [3, 7])
def test_real_lightgbm_kfold_diagnostics_and_final_mature_history_fit(embargo_days):
    factors, labels, decision = research_matrix()
    config = {
        "combine": {
            "embargo_days": embargo_days,
            "lightgbm": {
                "cv_folds": 3,
                "min_train_rows": 100,
                "min_train_dates": 20,
                "params": {"n_estimators": 8, "min_data_in_leaf": 5, "n_jobs": 1},
            },
        }
    }
    scores, diagnostics = combine_with_diagnostics(
        factors,
        decision,
        method="lightgbm",
        labels=labels,
        config=config,
    )
    detail = diagnostics["lightgbm"]
    matured = purged_matured_labels(
        labels, decision, embargo_days=embargo_days, horizon=7
    )
    assert diagnostics["embargo_days"] == embargo_days
    assert detail["ml_trained"]
    assert detail["validation_strategy"] == "purged_kfold"
    assert detail["cv_folds_completed"] == 3
    assert detail["n_train_rows"] == len(matured)
    assert detail["n_val_rows"] == len(matured)
    assert np.isfinite(scores).all()
    assert np.isfinite(detail["val_rmse"])
    for fold in detail["cv_fold_metrics"]:
        assert fold["status"] == "ok"
        assert fold["n_train_rows"] > 0 and fold["n_val_rows"] > 0
        assert pd.Timestamp(fold["max_train_available_at"]) <= decision
        assert (
            pd.Timestamp(fold["max_train_label_end"]) + pd.Timedelta(days=embargo_days)
            <= decision
        )
        assert np.isfinite(fold["val_daily_ic_mean"])
    assert diagnostics["lightgbm_shap"]["n_explained"] == len(scores)

    from main import _ml_diag_summary

    summary = _ml_diag_summary({"lightgbm": {"diagnostics": [diagnostics]}})
    assert summary["validation_strategy"] == "purged_kfold"
    assert summary["cv_history"][0]["date"] == diagnostics["date"]
    assert len(summary["cv_history"][0]["fold_metrics"]) == 3
