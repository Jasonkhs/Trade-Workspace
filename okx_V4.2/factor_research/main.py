"""crypto-factor-lab 一键研究流水线入口。

用法（PowerShell）::

    .venv\\Scripts\\python.exe main.py --config configs/default.yaml
    .venv\\Scripts\\python.exe main.py --config configs/smoke.yaml   # 冒烟，不替代验收

流程：数据(PIT) -> 因子 -> 预处理 -> 标签 -> 单因子评估(FDR/增量/相关性)
-> 四模型滚动合成(equal/icir/fama_macbeth/lightgbm，含 ML 验证与 TreeSHAP)
-> 分段(训练/验证/OOS)指标 -> 回测与 baseline -> 场景敏感性(真实重跑)
-> reports.write_report 落盘 HTML/Markdown/csv/json。

纪律：合成数据 engineering-only；场景压力为类比冲击非历史回放；全样本指标
明确标注、绝不冒充 OOS；ML 历史不足时如实降级并记录，不伪造结果。
"""

from __future__ import annotations

import argparse
import copy
import importlib.metadata
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path[0:1]:
    sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd
import yaml

import combine
import evaluation
import preprocess
from offline_guard import install as install_offline_guard
from reports import write_report

METHODS = ["equal", "icir", "fama_macbeth", "lightgbm"]


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _load_config(path: Path) -> dict:
    with path.open(encoding="utf-8") as stream:
        cfg = yaml.safe_load(stream)
    if not isinstance(cfg, dict):
        raise TypeError(f"配置必须是映射：{path}")
    return cfg


def _resolved_config(cfg: dict) -> dict:
    """yaml + 各研究模块 default_config 的缺失键补全（记录用，不改语义）。"""
    out = copy.deepcopy(cfg)
    for section, default in (
        ("preprocess", preprocess.default_config()),
        ("evaluation", evaluation.default_config()),
        ("combine", combine.default_config()),
    ):
        merged = copy.deepcopy(default)
        merged.update(copy.deepcopy(cfg.get(section, {}) or {}))
        out[section] = merged
    return out


def _dep_versions() -> dict[str, str]:
    deps = {}
    for name in (
        "pandas",
        "numpy",
        "scipy",
        "lightgbm",
        "statsmodels",
        "matplotlib",
        "PyYAML",
        "scikit-learn",
        "pyarrow",
    ):
        try:
            deps[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            deps[name] = "not-installed"
    return deps


def _seg_of(
    dates: pd.DatetimeIndex, cfg: dict
) -> dict[str, tuple[pd.Timestamp, pd.Timestamp]]:
    section = cfg.get("segments", {}) or {}
    n = len(dates)
    if str(section.get("mode", "fraction")) == "fixed":
        train_end = pd.Timestamp(section["train_end"], tz="UTC")
        val_end = pd.Timestamp(section["validation_end"], tz="UTC")
        if not (dates[0] < train_end < val_end <= dates[-1]):
            raise ValueError(
                "segments.fixed 边界必须落在样本内且严格递增："
                f"{dates[0]} < {train_end} < {val_end} <= {dates[-1]}"
            )
        return {
            "train": (dates[0], train_end),
            "validation": (train_end, val_end),
            "oos": (val_end, dates[-1]),
        }
    tr = float(section.get("train_frac", 0.6))
    va = float(section.get("validation_frac", 0.2))
    i_tr, i_va = int(n * tr), int(n * (tr + va))
    return {
        "train": (dates[0], dates[min(i_tr, n - 1)]),
        "validation": (dates[min(i_tr, n - 1)], dates[min(i_va, n - 1)]),
        "oos": (dates[min(i_va, n - 1)], dates[-1]),
    }


def _segment_of_date(d, segs) -> str:
    for name, (lo, hi) in segs.items():
        if d <= hi:
            return name
    return "oos"


# --------------------------------------------------------------------------- #
# 各阶段
# --------------------------------------------------------------------------- #
def _stage_data(cfg: dict, errors: list):
    from data import PITDataLoader, generate_synthetic, load_bundle_from_csv

    src = str(cfg.get("data", {}).get("source", "synthetic"))
    extras: dict = {}
    if src == "synthetic":
        bundle = generate_synthetic(cfg)
    elif src == "csv":
        bundle = load_bundle_from_csv(cfg["data"]["csv"]["dir"], cfg)
    elif src == "binance":
        from data.archive import BinanceVisionArchive
        from data.ingest import (
            build_bundle,
            load_cohort,
            select_liquidity_cohort,
            write_cohort,
        )

        bcfg = dict(cfg["data"]["binance"])
        cohort_path = Path(bcfg["cohort_path"])
        archive = BinanceVisionArchive(
            bcfg.get("raw_dir", "data_store/real/raw"),
            min_interval=float(bcfg.get("min_interval_seconds", 0.12)),
            retries=int(bcfg.get("retries", 4)),
        )
        if not cohort_path.is_file():
            payload = select_liquidity_cohort(
                archive,
                start=str(bcfg.get("select_start", "2022-09")),
                end=str(bcfg.get("select_end", "2022-12")),
                top_n=int(bcfg.get("cohort_size", 30)),
                benchmark=str(bcfg.get("benchmark", "BTCUSDT")),
            )
            write_cohort(payload, cohort_path)
        cohort = load_cohort(cohort_path)
        bundle, quality = build_bundle(
            archive,
            cohort,
            start=str(bcfg.get("warmup_start", "2022-09")),
            end=str(bcfg.get("data_end", "2025-12")),
            execution_delay_days=int(
                cfg.get("labels", {}).get("execution_delay_days", 2)
            ),
            max_gap_days=int(bcfg.get("max_gap_days", 1)),
        )
        extras["quality"] = quality
        extras["cohort"] = cohort
        extras["archive"] = archive.asdict()
    else:
        raise ValueError(f"未知 data.source: {src}")
    loader = PITDataLoader(bundle)
    dates = pd.DatetimeIndex(sorted(bundle.prices["date"].unique()))
    if src == "binance":
        bcfg = cfg["data"]["binance"]
        start = pd.Timestamp(bcfg.get("eval_start", "2023-01-02"), tz="UTC")
        end = pd.Timestamp(bcfg.get("eval_end", "2025-12-31"), tz="UTC")
        dates = dates[(dates >= start) & (dates <= end)]
        if dates.empty:
            raise ValueError(f"评估区间 {start.date()}~{end.date()} 内没有价格日期")
    return bundle, loader, dates, extras


def _stage_factors(loader, dates, cfg, errors):
    from factors import compute_factors, factor_metadata_frame

    facs = compute_factors(loader, dates, cfg)
    meta = factor_metadata_frame()
    return facs, meta


def _rolling_scores(
    z: dict, dates: pd.DatetimeIndex, labels, loader, cfg, errors: list, methods: list
) -> dict[str, dict]:
    """四模型在调仓日的滚动打分（score 只在需要日期计算并缓存于返回宽表）。"""
    horizon = int(cfg.get("labels", {}).get("horizon_days", 7))
    reb = int(cfg.get("backtest", {}).get("rebalance_days", 7))
    reb_dates = dates[::reb]
    out: dict[str, dict] = {}
    for method in methods:
        scores = pd.DataFrame(
            index=reb_dates,
            columns=sorted({s for df in z.values() for s in df.columns}),
            dtype=float,
        )
        diags = []
        for d in reb_dates:
            try:
                s, dg = combine.combine_with_diagnostics(
                    z,
                    d,
                    method,
                    labels=labels,
                    loader=loader,
                    config=cfg,
                    horizon=horizon,
                )
                scores.loc[d] = s.reindex(scores.columns).to_numpy()
                dg["segment"] = _segment_of_date(d, _SEGS) if _SEGS else None
                diags.append(dg)
            except (KeyError, TypeError, ValueError, AttributeError) as e:
                errors.append(f"combine[{method}] @{d}: {e}")
                diags.append({"date": str(d), "error": str(e)})
        out[method] = {"scores": scores.dropna(how="all"), "diagnostics": diags}
    return out


_SEGS: dict | None = None
_SEG_RETURNS: dict[str, tuple[str, str]] | None = None


def _evaluate_models(
    models: dict, labels, loader, cfg
) -> tuple[dict, pd.DataFrame, pd.DataFrame]:
    """各模型得分当因子评估 + 分段指标。"""
    per = {}
    for m, r in models.items():
        res = evaluation.evaluate_factor(r["scores"], labels, loader, cfg)
        per[m] = res
    comp_rows = {}
    turnover_lag = int(
        (cfg.get("evaluation", {}).get("turnover", {}).get("lags", [7]) or [7])[-1]
    )
    for m, res in per.items():
        s = res["summary"]
        qkeys = sorted(
            res["quantile_returns"].keys(),
            key=lambda k: int(str(k).split("=")[-1]) if "=" in str(k) else 0,
        )
        ls = (
            res["quantile_returns"].get(qkeys[-1], {}).get("long_short", {})
            if qkeys
            else {}
        )
        to = res["turnover"].get(f"lag={turnover_lag}", {})
        comp_rows[m] = {
            "ic_mean": s.get("ic_mean"),
            "icir": s.get("icir"),
            "t_hac": s.get("t_hac"),
            "ls_ann_return": ls.get("ann_return"),
            "ls_sharpe": ls.get("sharpe"),
            "ls_max_drawdown": ls.get("max_drawdown"),
            "turnover_1_minus_corr": to.get("turnover_1_minus_corr"),
            "n_ic_obs": s.get("n_ic_obs"),
        }
    comp = pd.DataFrame(comp_rows).T
    # 分段指标
    segs = _SEGS or {}
    rows = {}
    for m, res in per.items():
        ics = res["ic_series"]
        if not len(ics):
            continue
        seg_of = {}
        for name, (lo, hi) in segs.items():
            sel = (
                ics[(ics.index > lo) & (ics.index <= hi)]
                if name != "train"
                else ics[ics.index <= hi]
            )
            seg_of[name] = {
                "ic_mean": float(sel.mean()) if sel.notna().any() else np.nan,
                "icir": float(sel.mean() / sel.std(ddof=0))
                if sel.notna().sum() > 1 and sel.std(ddof=0) > 0
                else np.nan,
                "n_obs": int(sel.notna().sum()),
            }
        seg_of["full_sample(非OOS)"] = {
            "ic_mean": float(ics.mean()),
            "icir": float(ics.mean() / ics.std(ddof=0))
            if ics.std(ddof=0) > 0
            else np.nan,
            "n_obs": int(ics.notna().sum()),
        }
        for seg, vals in seg_of.items():
            rows[(m, seg)] = vals
    seg_df = pd.DataFrame(rows).T
    seg_df.index = pd.MultiIndex.from_tuples(seg_df.index, names=["model", "segment"])
    return per, comp, seg_df


def _ml_diag_summary(models: dict) -> dict:
    diags = models.get("lightgbm", {}).get("diagnostics", [])
    n_calls = len(diags)
    trained = [d for d in diags if d.get("lightgbm", {}).get("ml_trained")]
    degraded = [d for d in diags if d.get("degraded")]
    reasons: dict[str, int] = {}
    for d in degraded:
        r = str(d.get("reason"))
        reasons[r] = reasons.get(r, 0) + 1
    val_ics = [
        d["lightgbm"].get("val_daily_ic_mean")
        for d in trained
        if pd.notna(d["lightgbm"].get("val_daily_ic_mean"))
    ]
    shap_acc: dict[str, list] = {}
    for d in trained:
        sh = d.get("lightgbm_shap", {}).get("mean_abs_contribution")
        if isinstance(sh, dict):
            for k, v in sh.items():
                shap_acc.setdefault(k, []).append(float(v))
    return {
        "n_calls": n_calls,
        "n_trained": len(trained),
        "n_degraded": len(degraded),
        "degrade_reasons": reasons,
        "mean_val_daily_ic": float(np.mean(val_ics)) if val_ics else None,
        "val_daily_ic_n": len(val_ics),
        "validation_strategy": "purged_kfold",
        "cv_history": [
            {
                "date": d.get("date"),
                "cv_folds": d["lightgbm"].get("cv_folds"),
                "cv_folds_completed": d["lightgbm"].get("cv_folds_completed"),
                "fold_metrics": d["lightgbm"].get("cv_fold_metrics", []),
            }
            for d in trained
        ],
        "shap_mean": {k: float(np.mean(v)) for k, v in shap_acc.items()},
    }


# --------------------------------------------------------------------------- #
# 回测与场景（契约接口；执行层未就绪时如实记录）
# --------------------------------------------------------------------------- #
def _bt_metrics(bt: dict | None) -> dict:
    if not isinstance(bt, dict):
        return {}
    m = bt.get("metrics", {})
    return {
        k: v
        for k, v in (m or {}).items()
        if not isinstance(v, (pd.DataFrame, pd.Series))
        and pd.notna(pd.Series([v])).iloc[0]
    }


def _nav_of(bt: dict | None) -> pd.Series | None:
    if not isinstance(bt, dict):
        return None
    m = bt.get("metrics", {})
    if isinstance(m, dict):
        nav = m.get("nav")
        if isinstance(nav, pd.Series):
            return nav
    led = bt.get("ledger")
    if isinstance(led, pd.DataFrame) and "nav" in led.columns:
        idx = led["date"] if "date" in led.columns else led.index
        return pd.Series(led["nav"].to_numpy(dtype=float), index=idx)
    return None


def _run_backtest_safe(loader, scores, cfg, method, errors, tag):
    try:
        from backtest import run_backtest
    except ImportError:
        msg = f"backtest[{tag}]: 执行层 backtest 模块尚未就绪（契约 run_backtest）"
        if msg not in errors:
            errors.append(msg)
        return {"status": "unavailable", "reason": "backtest module not importable"}
    try:
        bt = run_backtest(loader, scores, cfg, portfolio_method=method)
        return {"status": "ok", **bt}
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        NameError,
        ArithmeticError,
        np.linalg.LinAlgError,
    ) as e:
        errors.append(f"backtest[{tag}]: {type(e).__name__}: {e}")
        return {"status": "error", "reason": f"{type(e).__name__}: {e}"}


def _scenario_row(tag: str, run: dict) -> dict:
    from backtest.metrics import segment_performance

    m = _bt_metrics(run)
    row = {
        "scenario": tag,
        "status": run.get("status"),
        "total_return": m.get("total_return", np.nan),
        "sharpe": m.get("sharpe", np.nan),
        "max_drawdown": m.get("max_drawdown", np.nan),
        "turnover_ann": m.get("turnover_annualized", np.nan),
        "impact_total": m.get("impact_total", np.nan),
    }
    nav = _nav_of(run)
    if nav is not None and _SEG_RETURNS:
        oos = segment_performance(
            nav, {"oos": (_SEG_RETURNS["oos"][0], _SEG_RETURNS["oos"][1])}
        )
        if len(oos):
            row.update(
                oos_return=float(oos.loc["oos", "total_return"]),
                oos_sharpe=float(oos.loc["oos", "sharpe"]),
                oos_max_drawdown=float(oos.loc["oos", "max_drawdown"]),
                oos_n_returns=int(oos.loc["oos", "n_returns"]),
            )
    return row


def _scenario_oos(scen: pd.DataFrame) -> pd.DataFrame:
    cols = [
        "scenario",
        "status",
        "oos_return",
        "oos_sharpe",
        "oos_max_drawdown",
        "oos_n_returns",
    ]
    if scen is None or scen.empty or "oos_return" not in scen.columns:
        return pd.DataFrame(columns=cols)
    return scen.reset_index()[cols].set_index("scenario")


def _named_stress_run(loader, scores, cfg, method, spec, errors):
    """自定义命名类比冲击（复制 bundle 施加窗口冲击后真实重跑）。
    声明：类比情景，非 2020-03 等真实历史回放。"""
    try:
        from data import PITDataLoader

        bundle = loader.bundle
        prices = bundle.prices.copy()
        dates = pd.DatetimeIndex(sorted(prices["date"].unique()))
        start = dates[int(len(dates) * 0.6)]
        dur = int(spec.get("duration_days", 7))
        end = start + pd.Timedelta(days=dur)
        mask = (prices["date"] >= start) & (prices["date"] <= end)
        shock = float(spec.get("shock_return", -0.3)) / max(1, dur)
        mult = float(spec.get("shock_vol_multiplier", 2.0))
        seed = int(cfg.get("project", {}).get("random_seed", 0))
        rng = np.random.default_rng(seed)
        for col in ("open", "high", "low", "close"):
            arr = prices.loc[mask, col].astype(float)
            noise = (
                rng.normal(
                    0.0,
                    max(1e-9, (mult - 1.0) * float(arr.std()) * 0.01),
                    size=arr.shape,
                )
                if mult > 1
                else 0.0
            )
            prices.loc[mask, col] = ((arr * (1.0 + shock)) * (1.0 + noise)).to_numpy()
        stressed = copy.copy(bundle)
        stressed.prices = prices
        return _run_backtest_safe(
            PITDataLoader(stressed),
            scores,
            cfg,
            method,
            errors,
            f"stress_{spec.get('name')}",
        )
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        NameError,
        ArithmeticError,
        np.linalg.LinAlgError,
    ) as e:
        errors.append(f"stress[{spec.get('name')}]: {type(e).__name__}: {e}")
        return {"status": "error", "reason": f"{type(e).__name__}: {e}"}


def _stage_backtest(bundle, loader, z, models, labels, dates, cfg, errors, methods):
    """四模型 optimized 回测 + baseline + 场景敏感性（全部真实重跑）。"""
    scen_cfg = cfg.get("reports", {}).get("scenarios", {}) or {}
    sens_method = str(scen_cfg.get("sensitivity_method", "equal"))
    if sens_method not in models:
        sens_method = next(iter(models))
    sens_scores = models[sens_method]["scores"]
    bt_all: dict[str, dict] = {}
    scen_rows: list[dict] = []

    # 1) 基准：启用的模型 optimized
    for m in methods:
        run = _run_backtest_safe(
            loader, models[m]["scores"], cfg, "optimized", errors, f"base_{m}"
        )
        bt_all[f"optimized__{m}"] = run
        scen_rows.append(_scenario_row(f"base/{m}", run))
    # 2) baseline 对照（契约基线：前后分位等权 long_short）
    run = _run_backtest_safe(
        loader, sens_scores, cfg, "long_short", errors, f"baseline_{sens_method}"
    )
    bt_all[f"baseline__{sens_method}"] = run
    scen_rows.append(_scenario_row(f"baseline_long_short/{sens_method}", run))

    # 3) 敏感性：默认真实重跑 cost_x2 / delay_plus_1（保留逐日账本，便于算 OOS）
    try:
        if bool(scen_cfg.get("manual_sensitivity", True)):
            from backtest.helpers import _params

            for case, override in (
                (
                    "cost_x2",
                    {
                        "fee_bps": float(cfg["backtest"]["fee_bps"]) * 2.0,
                        "slippage_bps": float(cfg["backtest"]["slippage_bps"]) * 2.0,
                        "impact_coef": float(cfg["backtest"].get("impact_coef", 1.0))
                        * 2.0,
                    },
                ),
                (
                    "delay_plus_1",
                    {
                        "execution_delay": int(_params(cfg)["execution_delay"]) + 1,
                    },
                ),
            ):
                cfg_case = copy.deepcopy(cfg)
                cfg_case.setdefault("backtest", {}).update(override)
                run = _run_backtest_safe(
                    loader,
                    sens_scores,
                    cfg_case,
                    "optimized",
                    errors,
                    f"sensitivity_{case}",
                )
                bt_all[f"scenario__sensitivity_{case}"] = run
                scen_rows.append(_scenario_row(f"sensitivity/{case}", run))
        else:
            from backtest import run_sensitivity

            sens = run_sensitivity(loader, sens_scores, cfg)
            sens_tbl = sens.get("table")
            bt_all["scenario__sensitivity"] = {"status": "ok", **sens}
            if isinstance(sens_tbl, pd.DataFrame):
                for _, r in sens_tbl.iterrows():
                    scen_rows.append(
                        {
                            "scenario": f"sensitivity/{r['case']}",
                            "status": "ok",
                            "total_return": r.get("total_return"),
                            "sharpe": r.get("sharpe"),
                            "max_drawdown": r.get("max_drawdown"),
                            "turnover_ann": np.nan,
                            "impact_total": r.get("impact_total"),
                        }
                    )
    except ImportError:
        errors.append("sensitivity: backtest.run_sensitivity 不可用")
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        NameError,
        ArithmeticError,
        np.linalg.LinAlgError,
    ) as e:
        errors.append(f"sensitivity: {type(e).__name__}: {e}")

    # 4) 原生容量曲线
    try:
        from backtest import run_capacity_analysis

        cap = (
            run_capacity_analysis(
                loader,
                sens_scores,
                cfg,
                nav_grid=[float(x) for x in scen_cfg.get("capital_navs", [])],
            )
            if scen_cfg.get("run_capacity", True)
            else {"table": None}
        )
        bt_all["scenario__capacity"] = {"status": "ok", **cap}
        cap_tbl = cap.get("table")
        if isinstance(cap_tbl, pd.DataFrame):
            for _, r in cap_tbl.iterrows():
                scen_rows.append(
                    {
                        "scenario": f"capacity/nav={r['nav']:,.0f}",
                        "status": "ok",
                        "total_return": r.get("total_return"),
                        "sharpe": r.get("sharpe"),
                        "max_drawdown": r.get("max_drawdown"),
                        "turnover_ann": r.get("turnover_annualized"),
                        "impact_total": r.get("impact_total"),
                    }
                )
    except ImportError:
        errors.append("capacity: backtest.run_capacity_analysis 不可用")
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        NameError,
        ArithmeticError,
        np.linalg.LinAlgError,
    ) as e:
        errors.append(f"capacity: {type(e).__name__}: {e}")

    # 5) 压力窗口（类比冲击，非历史真实回放）
    try:
        from backtest import run_stress_scenarios

        st = (
            run_stress_scenarios(loader, sens_scores, cfg)
            if scen_cfg.get("run_native_stress", True)
            else {"table": None}
        )
        bt_all["scenario__stress_native"] = {"status": "ok", **st}
        st_tbl = st.get("table")
        if isinstance(st_tbl, pd.DataFrame):
            for _, r in st_tbl.iterrows():
                scen_rows.append(
                    {
                        "scenario": f"stress/{r['scenario']}",
                        "status": "ok",
                        "total_return": r.get("total_return"),
                        "sharpe": np.nan,
                        "max_drawdown": r.get("max_drawdown"),
                        "turnover_ann": np.nan,
                        "impact_total": np.nan,
                    }
                )
    except ImportError:
        errors.append("stress: backtest.run_stress_scenarios 不可用")
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        NameError,
        ArithmeticError,
        np.linalg.LinAlgError,
    ) as e:
        errors.append(f"stress: {type(e).__name__}: {e}")
    # 命名类比冲击（2020-03/2021-05/2022-05/2022-11 类比，参数来自配置）
    for spec in scen_cfg.get("stress_windows", []):
        run = _named_stress_run(loader, sens_scores, cfg, "optimized", spec, errors)
        tag = f"stress_analog/{spec.get('name')}"
        bt_all[f"scenario__{tag}"] = run
        scen_rows.append(_scenario_row(tag, run))

    # 6) 币池变化：完整重跑因子链（sensitivity_method，真实重跑不缩放）
    top_alt = scen_cfg.get("universe_top_n_alt")
    if top_alt:
        try:
            from factors import compute_factors

            cfg_uni = copy.deepcopy(cfg)
            cfg_uni.setdefault("universe", {})["top_n"] = int(top_alt)
            facs_alt = compute_factors(loader, dates, cfg_uni)
            z_alt, _cov = preprocess.preprocess_factors(facs_alt, loader, cfg_uni)
            rows = {}
            for d in sens_scores.index:
                rows[d] = combine.combine(
                    z_alt, d, sens_method, labels=labels, loader=loader, config=cfg_uni
                )
            sc = pd.DataFrame.from_dict(rows, orient="index").sort_index()
            run = _run_backtest_safe(
                loader,
                sc.dropna(how="all"),
                cfg_uni,
                "optimized",
                errors,
                f"universe_top{top_alt}",
            )
            bt_all[f"scenario__universe_top{int(top_alt)}"] = run
            scen_rows.append(_scenario_row(f"universe top_n={int(top_alt)}", run))
        except (
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            NameError,
            ArithmeticError,
            np.linalg.LinAlgError,
        ) as e:
            errors.append(f"universe_alt: {type(e).__name__}: {e}")

    # 5b) 零回收真实场景：同一信号/成本，只把退市结算价改为 0，重跑引擎
    zero_info: dict = {}
    if bool(scen_cfg.get("run_zero_recovery", True)):
        cfg_zero = copy.deepcopy(cfg)
        cfg_zero.setdefault("backtest", {})["delist_recovery"] = "zero"
        run_zero = _run_backtest_safe(
            loader, sens_scores, cfg_zero, "optimized", errors, "zero_recovery"
        )
        bt_all["scenario__zero_recovery"] = run_zero
        row = _scenario_row("zero_recovery", run_zero)
        scen_rows.append(row)
        base_row = next(
            (item for item in scen_rows if item["scenario"] == f"base/{sens_method}"),
            {},
        )
        settlements = (run_zero.get("diagnostics") or {}).get("delist_settlements", [])
        base_oos = base_row.get("oos_return")
        zero_oos = row.get("oos_return")
        zero_info = {
            "settlements": settlements,
            "n_settlements": len(settlements),
            "base_oos_return": base_oos,
            "zero_oos_return": zero_oos,
            "oos_delta": (
                float(zero_oos) - float(base_oos)
                if base_oos is not None and zero_oos is not None
                else None
            ),
            "assumption": (
                "zero 场景只改退市结算价，不改信号/成本；结算发生在末根 bar 次日缺价时，"
                "空头在零回收下为正收益"
            ),
        }

    scen = pd.DataFrame(scen_rows).set_index("scenario")
    return bt_all, scen, _scenario_oos(scen), zero_info


# --------------------------------------------------------------------------- #
# 基准（BTC 买入持有 + 等权 cohort），只用于同期对照，不参与选参
# --------------------------------------------------------------------------- #
def _series_stats(series: pd.Series, annual_days: int = 365) -> dict:
    s = series.dropna().astype(float)
    if len(s) < 2 or float(s.iloc[0]) <= 0:
        return {}
    total = float(s.iloc[-1] / s.iloc[0] - 1.0)
    returns = s.pct_change().dropna()
    vol = float(returns.std(ddof=0) * np.sqrt(annual_days))
    ann = float((1.0 + total) ** (annual_days / len(s)) - 1.0)
    drawdown = float((s / s.cummax() - 1.0).min())
    return {
        "total_return": total,
        "annualized_return": ann,
        "vol": vol,
        "sharpe": ann / vol if vol > 0 else np.nan,
        "max_drawdown": drawdown,
        "n_days": len(s),
    }


def _benchmark_block(bundle, dates: pd.DatetimeIndex) -> dict:
    """BTC 买入持有与等权 cohort 的同期基准（同一评估日、同一收盘口径）。"""

    prices = bundle.prices
    close = (
        prices.pivot_table(
            index="date", columns="symbol", values="close", aggfunc="last"
        )
        .reindex(dates)
        .astype(float)
    )
    out: dict = {}
    if "BTCUSDT" in close.columns:
        out["btc_buy_hold"] = _series_stats(close["BTCUSDT"])
    returns = close.pct_change(fill_method=None)
    equal_weight = (1.0 + returns.mean(axis=1, skipna=True).fillna(0.0)).cumprod()
    out["equal_weight_cohort"] = _series_stats(equal_weight)
    if "BTCUSDT" in close.columns and _SEG_RETURNS:
        from backtest.metrics import segment_performance

        btc_nav = close["BTCUSDT"].dropna()
        if len(btc_nav):
            btc_nav = btc_nav / float(btc_nav.iloc[0])
            out["segment_performance"] = segment_performance(
                btc_nav, _SEG_RETURNS
            ).to_dict("index")
    out["note"] = (
        "同期对照，仅用于说明市场 beta；BTC 为 buy&hold、无交易成本；不参与任何参数选择"
    )
    return out


def _zero_recovery_sensitivity(bundle, bt: dict) -> dict:
    """末端缺数据的零回收敏感性：按最后持仓名义额估计“最后一根 close 归零”的损益。

    不修改价格、不重跑；只把“按最后 close 结算”这一乐观假设的敞口显式量化，
    结果以最后一日 NAV 的百分比表示。
    """

    positions = bt.get("positions") if isinstance(bt, dict) else None
    ledger = bt.get("ledger") if isinstance(bt, dict) else None
    if not isinstance(positions, pd.DataFrame) or positions.empty:
        return {"available": False, "reason": "no positions"}
    meta = getattr(bundle, "meta", None)
    if meta is None or "delisting_date" not in meta.columns:
        return {"available": False, "reason": "no meta"}
    terminal = sorted(meta.loc[meta["delisting_date"].notna(), "symbol"].unique())
    if not terminal:
        return {"available": False, "reason": "no terminal symbols"}
    prices = bundle.prices
    rows = []
    total = 0.0
    for symbol in terminal:
        sub = prices.loc[prices["symbol"] == symbol]
        if sub.empty:
            continue
        last_row = sub.sort_values("date").iloc[-1]
        last_date = pd.Timestamp(last_row["date"])
        if last_date not in positions.index or symbol not in positions.columns:
            continue
        units = float(positions.loc[last_date, symbol])
        notional = units * float(last_row["close"])
        total += notional
        rows.append(
            {
                "symbol": symbol,
                "last_date": str(last_date.date()),
                "units": units,
                "last_close": float(last_row["close"]),
                "notional_usd": notional,
            }
        )
    nav = None
    if isinstance(ledger, pd.DataFrame) and "nav" in ledger.columns:
        nav = float(ledger["nav"].iloc[-1])
    return {
        "available": True,
        "assumption": "按最后 close 结算 vs 最后 close 归零；不重跑价格，仅量化敞口",
        "rows": rows,
        "worst_case_pnl_usd": float(total),
        "worst_case_pct_of_final_nav": (float(total) / nav) if nav else None,
    }


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    global _SEGS, _SEG_RETURNS
    install_offline_guard()
    t0 = time.time()
    parser = argparse.ArgumentParser(description="crypto-factor-lab 研究流水线")
    parser.add_argument("--config", default="configs/default.yaml")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    cfg_path = Path(args.config)
    cfg = _load_config(cfg_path)
    errors: list[str] = []

    frozen: dict = {}
    if str(cfg.get("data", {}).get("source")) == "binance":
        from data.ingest import freeze_config

        frozen = freeze_config(
            cfg,
            cfg.get("paths", {}).get("frozen_dir", "data_store/real/frozen"),
            allow_new_version=bool(
                cfg.get("project", {}).get("allow_config_new_version", False)
            ),
            run_id=pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ"),
        )
        print(
            f"[main] 配置已冻结：{frozen.get('version')} sha256={frozen['sha256'][:16]}… "
            f"-> {frozen['path']}"
        )

    seed = int(cfg.get("project", {}).get("random_seed", 20261126))
    np.random.seed(seed % (2**32))

    bundle, loader, dates, extras = _stage_data(cfg, errors)
    _SEGS = _seg_of(dates, cfg)
    if str(cfg.get("segments", {}).get("mode", "fraction")) == "fixed":
        _SEG_RETURNS = {
            "train": (str(dates[0].date()), "2023-12-31"),
            "validation": ("2024-01-01", "2024-12-31"),
            "oos": ("2025-01-01", "2025-12-31"),
        }
    methods = list(cfg.get("models", {}).get("enabled") or METHODS)
    unsupported = [m for m in methods if m not in METHODS]
    if unsupported:
        raise ValueError(f"models.enabled 含未知模型：{unsupported}")

    facs, factor_meta = _stage_factors(loader, dates, cfg, errors)
    z, cov = preprocess.preprocess_factors(facs, loader, cfg)
    horizon = int(cfg.get("labels", {}).get("horizon_days", 7))
    delay = int(cfg.get("labels", {}).get("execution_delay_days", 1))
    labels = evaluation.make_labels(bundle, horizon, delay)
    benchmark = _benchmark_block(bundle, dates)

    coverage = pd.DataFrame(
        {n: c.mean(axis=1).mean() for n, c in cov.items()} | {"__index__": 0},
        index=["mean_coverage"],
    ).T.drop(index="__index__")

    panel = evaluation.evaluate_factor_panel(z, labels, loader, cfg)
    corr = evaluation.factor_correlation(z)
    inc_rows = {}
    for n in z:
        others = {k: v for k, v in z.items() if k != n}
        inc_rows[n] = evaluation.incremental_ic(z[n], labels, others, loader, cfg)
    incremental = pd.DataFrame(
        {
            n: {
                "inc_ic_mean": r["ic_mean"],
                "inc_icir": r["icir"],
                "inc_t_hac": r["t_hac"],
            }
            for n, r in inc_rows.items()
        }
    ).T

    models = _rolling_scores(z, dates, labels, loader, cfg, errors, methods)
    per_model, comp, seg_df = _evaluate_models(models, labels, loader, cfg)

    bt_all, scen, scen_oos, zero_info = _stage_backtest(
        bundle, loader, z, models, labels, dates, cfg, errors, methods
    )

    segment_table = None
    base_run = bt_all.get(f"optimized__{methods[0]}", {})
    if _SEG_RETURNS:
        from backtest.metrics import segment_performance

        base_nav = _nav_of(base_run)
        if base_nav is not None:
            segment_table = segment_performance(base_nav, _SEG_RETURNS)

    # 模型比较并入回测真实交易指标（实际换手/成本，非排名相关性替代）
    bt_cols = {
        "bt_total_return": "total_return",
        "bt_annualized_return": "annualized_return",
        "bt_sharpe": "sharpe",
        "bt_max_drawdown": "max_drawdown",
        "bt_turnover_ann": "turnover_annualized",
        "bt_avg_gross_leverage": "avg_gross_leverage",
        "bt_beta_to_market": "beta_to_market",
        "bt_funding_pnl_total": "funding_pnl_total",
    }
    for m in comp.index:
        run = bt_all.get(f"optimized__{m}", {})
        metrics = run.get("metrics", {}) if run.get("status") == "ok" else {}
        for new_col, key in bt_cols.items():
            comp.loc[m, new_col] = metrics.get(key, np.nan)
        comp.loc[m, "bt_status"] = run.get("status", "unavailable")

    output_dir = Path(cfg.get("paths", {}).get("reports_dir", "reports/output"))
    quality = extras.get("quality")
    cohort = extras.get("cohort", {})
    quality_checks = quality.checks if quality is not None else {}
    real_facts = {
        "cohort": cohort,
        "quality": quality_checks,
        "execution": quality_checks.get("execution_audit", {}),
        "funding_audit": quality_checks.get("funding_audit", {}),
        "funding_missing_days_total": quality_checks.get(
            "funding_missing_days_total", 0
        ),
        "segment_breaks": quality_checks.get("segment_breaks", []),
        "segment_performance": segment_table,
        "caveats": [
            (
                "退市/断档按“末根 bar 次日缺价后结算”的显式假设；"
                "断档旧段按最后 close 结算，不把价格单位跳变当收益。"
            ),
            (
                "零回收是同一信号/成本下的真实引擎重跑，结算记录见 "
                "zero_recovery.json，空头在零回收下为正收益。"
            ),
            (
                "资金费保留全部真实结算事件，非 8h 事件不删除；"
                "缺失日期为质量告警，不等于 0 费率。"
            ),
        ],
    }
    results = {
        "meta": {
            "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
            "run_seconds": round(time.time() - t0, 1),
            "config_path": str(cfg_path),
            "seed": seed,
            "data_source": cfg.get("data", {}).get("source"),
            "n_days": len(dates),
            "n_symbols": int(bundle.prices["symbol"].nunique()),
            "date_range": f"{dates[0].date()} ~ {dates[-1].date()}",
            "deps": _dep_versions(),
            "sensitivity_method": cfg.get("reports", {})
            .get("scenarios", {})
            .get("sensitivity_method", "equal"),
            "labels_rows": len(labels),
            "config_frozen": frozen,
            "run_status": str(cfg.get("project", {}).get("run_status", "valid")),
            "run_mode": str(cfg.get("project", {}).get("run_mode", "first_run")),
            "cohort_id": cohort.get("cohort_id"),
            "cohort_size": len(cohort.get("selected", []) or []),
            "disabled_factors": list(cfg.get("factors", {}).get("disabled", []) or []),
            "universe_rank_by": cfg.get("universe", {}).get("rank_by", "circ_mcap"),
            "pool_label": (
                f"liq_adv_top{int(cfg.get('universe', {}).get('top_n', 100))}"
                "_frozen_usdt"
            ),
            "execution_delay_days": delay,
            "data_quality": (quality.checks if quality is not None else {}),
        },
        "resolved_config": _resolved_config(cfg),
        "factor_metadata": factor_meta,
        "coverage": coverage,
        "evaluation": panel,
        "correlation": corr,
        "incremental": incremental,
        "segments": {
            k: (str(v[0].date()), str(v[1].date())) for k, v in (_SEGS or {}).items()
        },
        "benchmark": benchmark,
        "models": {
            m: {
                "scores": models[m]["scores"],
                "ic_series": per_model[m]["ic_series"],
                "diagnostics": models[m]["diagnostics"],
            }
            for m in models
        },
        "model_comparison": comp,
        "segment_metrics": seg_df,
        "model_diagnostics": {
            m: _ml_diag_summary(models)
            if m == "lightgbm"
            else {"n_calls": len(models[m]["diagnostics"])}
            for m in models
        },
        "backtest": bt_all,
        "scenarios": scen,
        "scenarios_oos": scen_oos,
        "segment_performance": segment_table,
        "zero_recovery": zero_info,
        "real_facts": real_facts,
        "pipeline_errors": errors,
    }
    written = write_report(results, output_dir, cfg)

    # 真实数据附加产物：质量表、cohort 副本、基准、冻结签名（不覆盖 synthetic 目录）
    output_dir.mkdir(parents=True, exist_ok=True)
    if quality is not None:
        quality.frame().to_csv(output_dir / "data_quality.csv", index=False)
        (output_dir / "data_quality.json").write_text(
            json.dumps(quality.checks, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        (output_dir / "missing_months.json").write_text(
            json.dumps(quality.missing, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        written["data_quality.csv"] = str(output_dir / "data_quality.csv")
    if cohort:
        (output_dir / "cohort.json").write_text(
            json.dumps(cohort, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        written["cohort.json"] = str(output_dir / "cohort.json")
    pd.DataFrame(benchmark).T.to_csv(output_dir / "benchmark.csv")
    written["benchmark.csv"] = str(output_dir / "benchmark.csv")
    if frozen:
        (output_dir / "config_frozen.json").write_text(
            (Path(frozen["path"])).read_text(encoding="utf-8"), encoding="utf-8"
        )
        (output_dir / "config_frozen.sha256").write_text(
            frozen["sha256"] + "\n", encoding="utf-8"
        )
        written["config_frozen.json"] = str(output_dir / "config_frozen.json")
    if zero_info:
        (output_dir / "zero_recovery.json").write_text(
            json.dumps(zero_info, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        written["zero_recovery.json"] = str(output_dir / "zero_recovery.json")
    if isinstance(segment_table, pd.DataFrame) and len(segment_table):
        segment_table.to_csv(output_dir / "segment_performance.csv")
        written["segment_performance.csv"] = str(output_dir / "segment_performance.csv")
    if quality_checks.get("funding_audit"):
        (output_dir / "funding_audit.json").write_text(
            json.dumps(
                {
                    "audit": quality_checks["funding_audit"],
                    "missing_days_total": quality_checks.get(
                        "funding_missing_days_total", 0
                    ),
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        written["funding_audit.json"] = str(output_dir / "funding_audit.json")

    tail_lines = [
        (
            f"[main] 完成：{len(dates)} 天 × {bundle.prices['symbol'].nunique()} 币；"
            f"标签 {len(labels)} 行；模型 {list(models)}"
        ),
    ]
    if errors:
        tail_lines.append(f"[main] 运行错误 {len(errors)} 项（详见报告第六节）：")
        tail_lines.extend(f"  - {e}" for e in errors[:10])
    tail_lines.append(f"[main] 报告：{output_dir / 'report.html'}")
    tail_lines.append(f"[main] 产物 {len(written)} 个文件 -> {output_dir}")
    tail_lines.append(
        "[main] 声明：合成数据 engineering-only；真实数据为公开归档可核验基线，"
        "未接入交易 API，未验证实盘可执行性，不宣称盈利。"
    )
    for line in tail_lines:
        print(line)
    with (output_dir / "run_console.log").open("w", encoding="utf-8") as handle:
        handle.write(
            f"# generated_at={pd.Timestamp.now(tz='UTC').isoformat()} "
            f"config={cfg_path} data_source={cfg.get('data', {}).get('source')}\n"
        )
        handle.write("\n".join(tail_lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
