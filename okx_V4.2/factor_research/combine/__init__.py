"""因子合成模块：equal / icir / fama_macbeth / lightgbm。

公开接口（architecture.md 契约）
--------------------------------
- ``combine(factor_z_dict, date, method='equal', *, labels=None, loader=None,
  config=None) -> pd.Series``
- ``combine_with_diagnostics(...) -> (pd.Series, dict)``
  combine 的完整版：诊断 dict 含各方法真实训练/验证指标，ML 结果（验证
  RankIC/RMSE、feature_importance、TreeSHAP 贡献摘要）可供 main/reports
  直接读取；combine = combine_with_diagnostics[0]。
- ``purged_matured_labels(labels, date, embargo_days, horizon) -> DataFrame``
  公开的时间纪律工具：只保留 available_at <= date 且 label_end + embargo
  <= date 的已成熟标签（组合训练的时间过滤，独立测试者可复用）。
- ``default_config() -> dict``。

时间纪律
--------
- 训练只用 ``labels.available_at <= date`` 的样本；同时对标签区间
  [entry_time, label_end] 施加 purge + embargo（embargo_days 默认=horizon），
  防止重叠标签泄漏。
- ICIR 权重只用「已实现且已成熟」的 IC（label_end + embargo <= date）。
- 历史不足时（成熟样本数/跨度低于阈值）：**明确诊断降级**为 equal 并打
  ``degraded='insufficient_history'`` 标记，绝不伪造 ML 结果、绝不用未来标签。

配置键（config['combine']）
---------------------------
embargo_days            7（默认=horizon）
equal.min_factors_per_symbol  1
icir.window             90（滚动 IC 期数）
icir.min_obs            30（成熟 IC 观察下限，不足降级 equal）
icir.clip_negative      True（方向已在 preprocess 统一，负 ICIR 权重截 0）
fama_macbeth.train_window   250（截面回归期数）
fama_macbeth.min_obs        60
fama_macbeth.ridge_alpha    1.0（WLS 截面回归的岭参数）
fama_macbeth.ewma_halflife  30（因子收益 EWMA 半衰期）
lightgbm.train_window       500（滚动训练的标签日期跨度上限）
lightgbm.min_train_dates    120（成熟标签日期数下限，不足降级）
lightgbm.min_train_rows     1000（行数下限）
lightgbm.cv_folds           3（按日期分组的Purged K-Fold）
lightgbm.label              'rank'|'excess_return'
lightgbm.params             {objective:'regression', learning_rate:0.05,
                             num_leaves:31, min_data_in_leaf:200,
                             feature_fraction:0.9, bagging_fraction:0.8,
                             bagging_freq:1, verbose:-1, seed:固定}
lightgbm.seed               20260101
random state 全部固定（seed 配置），保证可复现。
"""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd

from .validation import cross_validate, purged_kfold_splits

try:  # 可选依赖：由协调者安装；缺失时明确诊断降级，不静默
    import lightgbm as lgb

    _HAS_LGB = True
except ImportError:  # pragma: no cover
    lgb = None
    _HAS_LGB = False

__all__ = [
    "combine",
    "combine_with_diagnostics",
    "default_config",
    "purged_kfold_splits",
    "purged_matured_labels",
]

_DEFAULT = {
    "embargo_days": 7,
    "equal": {"min_factors_per_symbol": 1},
    "icir": {"window": 90, "min_obs": 30, "clip_negative": True},
    "fama_macbeth": {
        "train_window": 250,
        "min_obs": 60,
        "ridge_alpha": 1.0,
        "ewma_halflife": 30,
    },
    "lightgbm": {
        "train_window": 500,
        "min_train_dates": 120,
        "min_train_rows": 1000,
        "cv_folds": 3,
        "label": "rank",
        "params": {
            "objective": "regression",
            "learning_rate": 0.05,
            "num_leaves": 31,
            "min_data_in_leaf": 200,
            "feature_fraction": 0.9,
            "bagging_fraction": 0.8,
            "bagging_freq": 1,
            "verbose": -1,
        },
        "seed": 20260101,
    },
}


def default_config() -> dict:
    import copy

    return copy.deepcopy(_DEFAULT)


def _sub(config: dict | None) -> dict:
    import copy

    cfg = copy.deepcopy(_DEFAULT)
    if config:
        user = config.get("combine", config) if isinstance(config, dict) else {}
        if isinstance(user, dict):
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    if k == "lightgbm" and isinstance(v.get("params"), dict):
                        cfg[k]["params"].update(copy.deepcopy(v["params"]))
                        v = {kk: vv for kk, vv in v.items() if kk != "params"}
                    cfg[k].update(copy.deepcopy(v))
                else:
                    cfg[k] = copy.deepcopy(v)
    return cfg


# --------------------------------------------------------------------------- #
# 时间纪律
# --------------------------------------------------------------------------- #
def purged_matured_labels(
    labels: pd.DataFrame,
    date: pd.Timestamp,
    embargo_days: int,
    horizon: int,
) -> pd.DataFrame:
    """已成熟且通过 purge/embargo 的标签：available_at <= date 且
    label_end + embargo <= date。embargo_days<=0 时回退 horizon。"""
    if len(labels) == 0:
        return labels
    if embargo_days is None or embargo_days <= 0:
        embargo_days = horizon
    date = pd.Timestamp(date)
    av = pd.to_datetime(labels["available_at"], utc=True)
    end = pd.to_datetime(labels["label_end"], utc=True)
    ok = (av <= date) & (end + pd.Timedelta(days=int(embargo_days)) <= date)
    return labels[ok]


def _factor_row_at(factor_z_dict, date):
    cols = {}
    for name, df in factor_z_dict.items():
        if df is not None and date in df.index:
            cols[name] = df.loc[date].astype(float)
    return cols


def _equal_score(cols: dict, min_factors: int) -> pd.Series:
    if not cols:
        return pd.Series(dtype=float)
    mat = pd.DataFrame(cols)
    cnt = mat.notna().sum(axis=1)
    score = mat.mean(axis=1, skipna=True)
    score[cnt < max(1, int(min_factors))] = np.nan
    return score.astype(float)


def _ic_series_from_labels(
    factor: pd.DataFrame, labels: pd.DataFrame, min_cs: int = 10
) -> pd.Series:
    """labels 已过滤为可用集合；逐日期 RankIC。"""
    from scipy import stats as sps

    out = {}
    for T, y in labels["excess_return"].groupby(level="date"):
        if T not in factor.index:
            continue
        x = factor.loc[T].dropna()
        yv = y.droplevel("date").astype(float).dropna()
        common = x.index.intersection(yv.index)
        if len(common) < min_cs:
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # 常数截面 spearmanr -> NaN
            rho, _ = sps.spearmanr(x.reindex(common), yv.reindex(common))
        if np.isfinite(rho):
            out[T] = float(rho)
    return pd.Series(out, dtype=float).sort_index()


# --------------------------------------------------------------------------- #
# 各方法
# --------------------------------------------------------------------------- #
def _method_equal(factor_z_dict, date, cfg, diag, **_):
    score = _equal_score(
        _factor_row_at(factor_z_dict, date), cfg["equal"]["min_factors_per_symbol"]
    )
    diag["method"] = "equal"
    diag["n_factors"] = len(factor_z_dict)
    diag["n_scored"] = int(score.notna().sum())
    return score


def _method_icir(factor_z_dict, date, cfg, diag, labels, loader, horizon):
    if labels is None or len(labels) == 0:
        diag.update(degraded=True, reason="no_labels", fallback="equal")
        return _method_equal(factor_z_dict, date, cfg, diag)
    matured = purged_matured_labels(
        labels, date, cfg.get("embargo_days", horizon), horizon
    )
    ics_by_factor = {}
    for name, df in factor_z_dict.items():
        ics = _ic_series_from_labels(df, matured)
        if len(ics):
            ics = ics.tail(int(cfg["icir"]["window"]))
        ics_by_factor[name] = ics
    weights = {}
    detail = {}
    for name, ics in ics_by_factor.items():
        n = int(ics.notna().sum())
        if n < int(cfg["icir"]["min_obs"]):
            detail[name] = {"n_obs": n, "status": "insufficient"}
            continue
        mu = float(ics.mean())
        sd = float(ics.std(ddof=0))
        if sd is None or sd <= 0:
            detail[name] = {"n_obs": n, "status": "zero_variance"}
            continue
        w = mu / sd
        if cfg["icir"]["clip_negative"]:
            w = max(0.0, w)
        weights[name] = w
        detail[name] = {"n_obs": n, "icir": w, "status": "ok"}
    diag["icir_detail"] = detail
    diag["method"] = "icir"
    if not weights or sum(weights.values()) <= 0:
        diag.update(degraded=True, reason="insufficient_matured_ic", fallback="equal")
        return _method_equal(factor_z_dict, date, cfg, diag)
    cols = _factor_row_at(factor_z_dict, date)
    mat = pd.DataFrame({n: cols[n] for n in cols if n in weights})
    wser = pd.Series({n: weights[n] for n in mat.columns}, dtype=float)
    score = (mat * wser).sum(axis=1, skipna=True) / wser.sum()
    diag["weights"] = {k: float(v) for k, v in weights.items()}
    diag["n_matured_label_rows"] = len(matured)
    return score.astype(float)


def _daily_mcap(loader, date) -> pd.Series:
    """截至 date 的 PIT 市值：取每个 symbol 最近已知记录（不未来填补）。"""
    try:
        mk = loader.get_table("market", date)
        mk = mk[mk["date"] <= date].sort_values("date")
        mk = mk.drop_duplicates(subset=["symbol"], keep="last")
        return mk.set_index("symbol")["circ_mcap"].astype(float)
    except (AttributeError, KeyError, TypeError, ValueError):
        return pd.Series(dtype=float)


def _method_fama_macbeth(factor_z_dict, date, cfg, diag, labels, loader, horizon):
    if labels is None or len(labels) == 0:
        diag.update(degraded=True, reason="no_labels", fallback="equal")
        return _method_equal(factor_z_dict, date, cfg, diag)
    fm = cfg["fama_macbeth"]
    matured = purged_matured_labels(
        labels, date, cfg.get("embargo_days", horizon), horizon
    )
    dates = sorted(matured.index.get_level_values("date").unique())
    dates = [
        d
        for d in dates
        if any(
            d in (df.index if df is not None else []) for df in factor_z_dict.values()
        )
    ]
    dates = dates[-int(fm["train_window"]) :]
    names = list(factor_z_dict.keys())
    alpha = float(fm["ridge_alpha"])
    factor_rets = []
    used_dates = []
    for T in dates:
        yv = (
            matured.loc[T]["excess_return"].astype(float).dropna()
            if T in matured.index.get_level_values("date")
            else None
        )
        if yv is None or len(yv) < 10:
            continue
        X = pd.DataFrame(
            {
                n: factor_z_dict[n].loc[T]
                for n in names
                if factor_z_dict[n] is not None and T in factor_z_dict[n].index
            }
        )
        if X.empty:
            continue
        common = X.index.intersection(yv.index)
        if len(common) < 10:
            continue
        Xc = X.reindex(common)[names].to_numpy(dtype=float)
        Yc = yv.reindex(common).to_numpy(dtype=float)
        # 完备样本：任一因子缺失的行不进截面回归（NaN 会使解非有限）
        finite = np.isfinite(Xc).all(axis=1) & np.isfinite(Yc)
        if int(finite.sum()) < 10:
            continue
        Xc, Yc = Xc[finite], Yc[finite]
        mc = _daily_mcap(loader, T).reindex(common[finite])
        wts = np.sqrt(
            mc.clip(lower=1e-6).fillna(mc.clip(lower=1e-6).mean() or 1.0)
        ).to_numpy(dtype=float)
        if not np.all(np.isfinite(wts)) or wts.min() <= 0:
            wts = np.ones(len(common))
        # WLS + Ridge: sqrt(w) 加权 + 岭列（无截距惩罚）
        Xw = Xc * np.sqrt(wts)[:, None]
        Yw = Yc * np.sqrt(wts)
        A = Xw.T @ Xw + alpha * np.eye(Xw.shape[1])
        b = Xw.T @ Yw
        try:
            beta = np.linalg.solve(A, b)
        except np.linalg.LinAlgError:
            continue
        if np.all(np.isfinite(beta)):
            factor_rets.append(beta)
            used_dates.append(T)
    diag["fama_macbeth"] = {"n_reg_dates": len(used_dates)}
    diag["method"] = "fama_macbeth"
    if len(factor_rets) < int(fm["min_obs"]):
        diag["fama_macbeth"]["n_reg_dates"] = len(factor_rets)
        diag.update(
            degraded=True,
            reason="insufficient_history",
            fallback="equal",
            required_min_obs=int(fm["min_obs"]),
        )
        return _method_equal(factor_z_dict, date, cfg, diag)
    FR = pd.DataFrame(factor_rets, index=pd.DatetimeIndex(used_dates), columns=names)
    hl = float(fm["ewma_halflife"])
    beta_hat = FR.ewm(halflife=hl, min_periods=max(2, len(FR) // 4)).mean().iloc[-1]
    cols = _factor_row_at(factor_z_dict, date)
    X = pd.DataFrame({n: cols[n] for n in cols})
    X = X[[n for n in X.columns if n in beta_hat.index]]
    score = (X * beta_hat.reindex(X.columns)).sum(axis=1, skipna=True)
    diag["fama_macbeth"].update(
        ewma_beta={k: float(v) for k, v in beta_hat.items()},
        ewma_halflife=hl,
    )
    return score.astype(float)


def _build_ml_matrix(factor_z_dict, labels, names):
    """行=(date,symbol)，列=因子 z；只保留全标签信息。"""
    frames = []
    for T, sub in labels.groupby(level="date"):
        row_x = {}
        ok = True
        for n in names:
            df = factor_z_dict.get(n)
            if df is None or T not in df.index:
                ok = False
                break
            row_x[n] = df.loc[T].astype(float)
        if not ok:
            continue
        X = pd.DataFrame(row_x)
        idx = sub.index
        X = X.reindex(idx.get_level_values("symbol"))
        X.index = idx
        frames.append(X)
    if not frames:
        return pd.DataFrame(), pd.Series(dtype=float)
    X = pd.concat(frames).sort_index()
    y = labels.reindex(X.index)["rank"]
    return X, y


def _method_lightgbm(factor_z_dict, date, cfg, diag, labels, loader, horizon):
    mcfg = cfg["lightgbm"]
    diag["method"] = "lightgbm"
    if labels is None or len(labels) == 0:
        diag.update(
            degraded=True, reason="no_labels", fallback="equal", ml_trained=False
        )
        return _method_equal(factor_z_dict, date, cfg, diag)
    if not _HAS_LGB:
        diag.update(
            degraded=True,
            reason="lightgbm_not_installed",
            fallback="equal",
            ml_trained=False,
        )
        return _method_equal(factor_z_dict, date, cfg, diag)
    names = [n for n, df in factor_z_dict.items() if df is not None]
    matured = purged_matured_labels(
        labels, date, cfg.get("embargo_days", horizon), horizon
    )
    # 滚动窗口：最近 train_window 个标签日
    all_dates = sorted(matured.index.get_level_values("date").unique())
    keep = all_dates[-int(mcfg["train_window"]) :]
    matured = matured[matured.index.get_level_values("date").isin(set(keep))]
    X, y = _build_ml_matrix(factor_z_dict, matured, names)
    label_col = str(mcfg.get("label", "rank"))
    if label_col != "rank":
        y = matured.reindex(X.index)[label_col]
    n_dates = int(X.index.get_level_values("date").nunique()) if len(X) else 0
    diag["lightgbm"] = {
        "n_train_rows": len(X),
        "n_train_dates": n_dates,
        "label": label_col,
        "ml_trained": False,
    }
    if len(X) < int(mcfg["min_train_rows"]) or n_dates < int(mcfg["min_train_dates"]):
        diag.update(
            degraded=True,
            reason="insufficient_history",
            fallback="equal",
            required_min_rows=int(mcfg["min_train_rows"]),
            required_min_dates=int(mcfg["min_train_dates"]),
        )
        diag["lightgbm"]["ml_trained"] = False
        return _method_equal(factor_z_dict, date, cfg, diag)

    # 每个日期的整个截面留在同一折；折内重新训练，外层标签仍严格成熟。
    params = dict(mcfg["params"])
    params.update(seed=int(mcfg.get("seed", 20260101)), verbose=-1)
    val_diag = cross_validate(
        X,
        y,
        matured.reindex(X.index),
        lambda: lgb.LGBMRegressor(**params),
        mcfg.get("cv_folds", 3),
        int(cfg.get("embargo_days", horizon)),
    )
    # CV仅用于诊断，不改变目标/超参数；最终当日预测使用全部合格成熟历史。
    X_tr = X
    model = lgb.LGBMRegressor(**params)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(
            X.to_numpy(dtype=float),
            y.to_numpy(dtype=float),
            feature_name=[str(column) for column in X.columns],
        )
    booster = model.booster_

    def _native_predict(mat: np.ndarray, contrib: bool = False) -> np.ndarray:
        return booster.predict(mat, pred_contrib=contrib)

    # 打分（当日截面）+ 原生 pred_contrib（TreeSHAP）
    cols = _factor_row_at(factor_z_dict, date)
    Xd = pd.DataFrame({n: cols[n] for n in names if n in cols})
    Xd = Xd[[n for n in Xd.columns if n in X_tr.columns]]
    valid = Xd.dropna(how="all")
    score = pd.Series(np.nan, index=Xd.index, dtype=float)
    contrib_summary: dict = {}
    if len(valid):
        mat = valid.to_numpy(dtype=float)
        pred_d = _native_predict(mat)
        score.loc[valid.index] = pred_d
        try:
            contribs = _native_predict(mat, contrib=True)
            # 最后一列是 bias
            cdf = pd.DataFrame(
                contribs[:, :-1], index=valid.index, columns=list(X_tr.columns)
            )
            contrib_summary = {
                "mean_abs_contribution": {
                    k: float(v)
                    for k, v in cdf.abs().mean().sort_values(ascending=False).items()
                },
                "n_explained": len(cdf),
            }
            diag["lightgbm_contributions_sample"] = cdf.head(20)
        except (TypeError, ValueError, RuntimeError) as e:  # pragma: no cover
            contrib_summary = {"error": str(e)}
    diag["lightgbm"].update(
        ml_trained=True,
        **val_diag,
        feature_importance_gain={
            str(k): float(v)
            for k, v in zip(X_tr.columns, model.booster_.feature_importance("gain"))
        },
    )
    diag["lightgbm_shap"] = contrib_summary
    return score.astype(float)


_METHODS = {
    "equal": _method_equal,
    "icir": _method_icir,
    "fama_macbeth": _method_fama_macbeth,
    "lightgbm": _method_lightgbm,
}


def combine_with_diagnostics(
    factor_z_dict: dict[str, pd.DataFrame],
    date: pd.Timestamp,
    method: str = "equal",
    *,
    labels: pd.DataFrame | None = None,
    loader=None,
    config: dict | None = None,
    horizon: int = 7,
) -> tuple[pd.Series, dict]:
    """合成当日截面得分，并返回完整诊断（含 ML 验证与 TreeSHAP 摘要）。

    诊断 dict 键：method, degraded(可选), reason(可选), fallback(可选)，
    以及各方法子 dict（icir_detail / fama_macbeth / lightgbm / lightgbm_shap）。
    历史不足时降级为 equal 且 ``degraded=True``，绝不伪造 ML 结果。
    """
    cfg = _sub(config)
    if method not in _METHODS:
        raise ValueError(f"unknown method: {method}; choose from {list(_METHODS)}")
    date = pd.Timestamp(date)
    diag: dict = {
        "requested_method": method,
        "date": str(date),
        "horizon": horizon,
        "embargo_days": cfg.get("embargo_days", horizon),
    }
    fn = _METHODS[method]
    score = fn(
        factor_z_dict, date, cfg, diag, labels=labels, loader=loader, horizon=horizon
    )
    diag["n_scored"] = int(score.notna().sum()) if len(score) else 0
    return score.astype(float), diag


def combine(
    factor_z_dict: dict[str, pd.DataFrame],
    date: pd.Timestamp,
    method: str = "equal",
    *,
    labels: pd.DataFrame | None = None,
    loader=None,
    config: dict | None = None,
) -> pd.Series:
    """architecture 契约入口：返回当日截面得分 Series（index=symbol）。"""
    score, _ = combine_with_diagnostics(
        factor_z_dict, date, method, labels=labels, loader=loader, config=config
    )
    return score
