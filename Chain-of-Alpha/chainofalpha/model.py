"""按附录 D 拟合 LightGBM。只有冻结的入选表达式重新计算测试期特征。"""

from __future__ import annotations

import math
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from .config import Config
from .expressions import evaluate

EVALUATE_EVERY = 10


def _matrix(
    fields: dict[str, pd.DataFrame],
    mask: np.ndarray,
    selected: list[dict],
) -> tuple[np.ndarray, np.ndarray]:
    """逐列计算，避免同时常驻 K 张完整面板；不因某个滚动窗口缺失就丢掉全部特征。"""
    features = np.empty((int(mask.sum()), len(selected)), dtype=np.float32, order="F")
    for index, item in enumerate(selected):
        signal = evaluate(item["factor_expression"], fields).to_numpy(dtype=float)[mask]
        if (np.abs(signal) > np.finfo(np.float32).max).any():
            raise ValueError(
                f"提案 {item['id']} 的数值超出模型范围，请检查单位或表达式"
            )
        features[:, index] = signal
    usable = ~np.isnan(features).all(axis=1)
    if not usable.any():
        raise ValueError("当前区间没有可预测的股票，请检查股票池、字段和因子窗口")
    if not usable.all():
        features = features[usable]
    return features, usable


def _fit(
    fields: dict[str, pd.DataFrame],
    returns: pd.DataFrame,
    universe: pd.DataFrame,
    selected: list[dict],
    config: Config,
    output: Path,
) -> tuple[lgb.Booster, dict]:
    # 标签是否成熟只能用于拟合和验证，绝不用于确定测试期预测范围。
    candidates = (universe & returns.notna()).to_numpy(dtype=bool)
    features, usable = _matrix(fields, candidates, selected)
    labels = returns.to_numpy(dtype=float)[candidates][usable]
    by_day = np.nonzero(candidates)[0][usable]
    dates = returns.index.take(by_day)
    split = int((dates <= pd.Timestamp(config.train_end)).sum())
    if not 0 < split < len(labels):
        raise ValueError("训练期或验证期没有同时具备特征与已成熟标签的样本")
    names = [f"f{item['id']:04d}" for item in selected]
    train = lgb.Dataset(features[:split], label=labels[:split], feature_name=names)
    valid = lgb.Dataset(features[split:], label=labels[split:], reference=train)
    params = {
        "objective": "regression",
        "metric": "l2",
        "num_leaves": 24,
        "max_depth": 8,
        "learning_rate": 0.005,
        "lambda_l1": 0.1,
        "lambda_l2": 0.1,
        "seed": config.seed,
        "deterministic": True,
        "force_col_wise": True,
        "num_threads": 2,
        "verbosity": -1,
    }
    checks = []
    best_round, best_loss, best_results = 0, math.inf, None

    def validate(env):
        # 每十轮才允许验证结果影响模型选择。耐心以实际训练轮数而非检查次数计。
        nonlocal best_round, best_loss, best_results
        current = env.iteration + 1
        if current % EVALUATE_EVERY and current != env.end_iteration:
            return
        loss = float(env.evaluation_result_list[0][2])
        if not math.isfinite(loss):
            raise ValueError("验证损失不是有限值，请核对行情与标签尺度")
        checks.append({"round": current, "valid_mse": loss})
        if loss < best_loss:
            best_round, best_loss = current, loss
            best_results = env.evaluation_result_list
        if (
            current - best_round >= config.early_stopping
            or current == env.end_iteration
        ):
            raise lgb.callback.EarlyStopException(best_round - 1, best_results)

    model = lgb.train(
        params,
        train,
        num_boost_round=config.rounds,
        valid_sets=[valid],
        valid_names=["valid"],
        callbacks=[validate],
    )
    model.save_model(str(output / "model.txt"), num_iteration=best_round)
    pd.DataFrame(checks).to_csv(output / "validation.csv", index=False)
    details = {
        "params": params,
        "library_version": lgb.__version__,
        "validation_interval": EVALUATE_EVERY,
        "best_iteration": best_round,
        "trained_rounds": checks[-1]["round"],
        "validation_mse": best_loss,
        "train_rows": split,
        "valid_rows": len(labels) - split,
        "last_train_signal": dates[split - 1].date().isoformat(),
        "last_valid_signal": dates[-1].date().isoformat(),
        "features": names,
        "split_counts": model.feature_importance(importance_type="split").tolist(),
    }
    return model, details


def fit_predict(
    fields: dict[str, pd.DataFrame],
    returns: pd.DataFrame,
    universe: pd.DataFrame,
    all_fields: dict[str, pd.DataFrame],
    all_universe: pd.DataFrame,
    selected: list[dict],
    config: Config,
    output: Path,
) -> tuple[pd.DataFrame, dict]:
    model, details = _fit(fields, returns, universe, selected, config, output)
    # 保留前期行情给滚动窗口预热，但只对当日可见、在池股票打分。
    mask = all_universe.to_numpy(dtype=bool, copy=True)
    mask[: len(returns)] = False
    features, usable = _matrix(all_fields, mask, selected)
    predicted = model.predict(
        features, num_iteration=details["best_iteration"], num_threads=2
    )
    if not np.isfinite(predicted).all():
        raise ValueError("模型返回非有限预测分数")
    details["predicted_rows"] = len(predicted)
    test = all_universe.iloc[len(returns) :]
    values = np.full(test.shape, np.nan)
    positions = np.flatnonzero(mask[len(returns) :])[usable]
    values.ravel()[positions] = predicted
    return pd.DataFrame(values, index=test.index, columns=test.columns), details
