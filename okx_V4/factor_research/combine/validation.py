"""日期分组的 Purged K-Fold；仅接受外层已筛选成熟的标签。"""

from __future__ import annotations

import numpy as np
import pandas as pd


def purged_kfold_splits(
    labels: pd.DataFrame, n_splits: int = 3, embargo_days: int = 7
) -> list[tuple[pd.Index, pd.Index]]:
    """按连续日期块验证，返回去除持有期重叠和验证后隔离期的训练/验证索引。"""
    if isinstance(n_splits, bool) or not isinstance(n_splits, int) or n_splits < 2:
        raise ValueError("cv_folds必须为至少2的整数")
    if embargo_days < 0:
        raise ValueError("embargo_days不得为负")
    if not labels.index.is_unique:
        raise ValueError("标签索引必须唯一")
    sample_dates = pd.DatetimeIndex(labels.index.get_level_values("date"))
    dates = sample_dates.unique().sort_values()
    if len(dates) < n_splits:
        raise ValueError("成熟日期数不足以划分cv_folds")
    entries = pd.to_datetime(labels["entry_time"], utc=True)
    ends = pd.to_datetime(labels["label_end"], utc=True)
    if entries.isna().any() or ends.isna().any() or (ends < entries).any():
        raise ValueError("标签持有区间无效")
    splits = []
    for positions in np.array_split(np.arange(len(dates)), n_splits):
        validation_dates = dates[positions]
        validation = sample_dates.isin(validation_dates)
        first_entry, last_end = entries[validation].min(), ends[validation].max()
        overlaps = (entries <= last_end) & (ends >= first_entry)
        embargo = (sample_dates > validation_dates.max()) & (
            sample_dates <= last_end + pd.Timedelta(days=embargo_days)
        )
        training = ~validation & ~overlaps.to_numpy() & ~embargo
        splits.append((labels.index[training], labels.index[validation]))
    return splits


def prediction_metrics(target: pd.Series, prediction: pd.Series) -> dict:
    """从真实折外预测计算RMSE、整体RankIC和每日RankIC（跳过常数截面）。"""
    frame = pd.DataFrame({"target": target, "prediction": prediction}).dropna()
    frame = frame.loc[np.isfinite(frame).all(axis=1)]
    daily = []
    for _, group in frame.groupby(level="date"):
        if len(group) >= 3 and group.nunique().min() > 1:
            daily.append(group.target.rank().corr(group.prediction.rank()))
    return {
        "n_val_rows": len(frame),
        "val_rmse": float(np.sqrt(((frame.target - frame.prediction) ** 2).mean())),
        "val_rank_ic": float(frame.target.rank().corr(frame.prediction.rank()))
        if len(frame) >= 3 and frame.nunique().min() > 1
        else np.nan,
        "val_daily_ic_mean": float(np.mean(daily)) if daily else np.nan,
        "val_daily_ic_n": len(daily),
    }


def cross_validate(features, targets, labels, model_factory, n_splits, embargo_days):
    """逐折重新训练并返回兼容旧诊断键的折外指标和每折时间/样本统计。"""
    predictions = pd.Series(np.nan, index=features.index, dtype=float)
    folds = []
    for fold, (training, validation) in enumerate(
        purged_kfold_splits(labels, n_splits, embargo_days), start=1
    ):
        train_dates = training.get_level_values("date")
        val_dates = validation.get_level_values("date")
        record = {
            "fold": fold,
            "n_train_rows": len(training),
            "n_val_rows": len(validation),
            "train_start": str(train_dates.min()),
            "train_end": str(train_dates.max()),
            "validation_start": str(val_dates.min()),
            "validation_end": str(val_dates.max()),
            "max_train_label_end": str(labels.loc[training, "label_end"].max()),
            "max_train_available_at": str(labels.loc[training, "available_at"].max()),
        }
        if len(training) < 2:
            record.update(status="skipped", reason="insufficient_after_purge")
        else:
            model = model_factory()
            model.fit(
                features.loc[training].to_numpy(),
                targets.loc[training].to_numpy(),
                feature_name=[str(name) for name in features.columns],
            )
            predicted = pd.Series(
                model.booster_.predict(features.loc[validation].to_numpy()),
                index=validation,
            )
            predictions.loc[validation] = predicted
            record.update(
                status="ok", **prediction_metrics(targets.loc[validation], predicted)
            )
        folds.append(record)
    return {
        "validation_strategy": "purged_kfold",
        "cv_folds": n_splits,
        "cv_folds_completed": sum(fold["status"] == "ok" for fold in folds),
        "cv_fold_metrics": folds,
        **prediction_metrics(targets, predictions),
    }
