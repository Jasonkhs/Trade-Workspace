"""从已保存产物重建报告（不重跑回测）。

用途：修改报告口径/免责声明/事实章节后，重新渲染 ``report.md`` / ``report.html`` /
``data/*``，而无需重跑回测。回测账本、持仓、成交、归因直接读 ``data/`` 下的 CSV；
因子评估在内存中重算（仅用于图表与单因子表，不产生新回测）。

用法::

    .venv\\Scripts\\python.exe tools\\rebuild_report.py --config configs/real_binance.yaml
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd
import yaml

import evaluation
import preprocess
from data import PITDataLoader
from data.archive import BinanceVisionArchive
from data.ingest import build_bundle, load_cohort
from factors import compute_factors
from reports import write_report


def _load_frame(path: Path, index_col=0) -> pd.DataFrame | None:
    if not path.is_file():
        return None
    return pd.read_csv(path, index_col=index_col, parse_dates=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="重建报告（不重跑回测）")
    parser.add_argument("--config", default="configs/real_binance.yaml")
    parser.add_argument("--no-recompute", action="store_true", help="只用已保存 CSV")
    args = parser.parse_args(argv)

    t0 = time.time()
    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    out = Path(cfg["paths"]["reports_dir"])
    data_dir = out / "data"

    meta = json.loads((data_dir / "meta.json").read_text(encoding="utf-8"))
    history_path = Path("data_store/real/frozen/config_history.json")
    version = "v1"
    if history_path.is_file():
        history = json.loads(history_path.read_text(encoding="utf-8"))
        for item in history:
            if item.get("sha256") == (meta.get("config_frozen") or {}).get("sha256"):
                version = item.get("version", "v1")
    meta["config_frozen"] = {**(meta.get("config_frozen") or {}), "version": version}
    # 旧运行按裁决标记为无效：非 8h 资金费事件被剔除，现金流不完整。
    meta["run_status"] = "invalidated_pending_funding_fix"
    meta["run_mode"] = (
        "first_run_2023_2025（已作废；修复后重跑属于纠错验证，不是全新未见 OOS）"
    )
    bcfg = cfg["data"]["binance"]
    archive = BinanceVisionArchive(bcfg["raw_dir"], min_interval=0.01)
    cohort = load_cohort(bcfg["cohort_path"])
    bundle, _quality = build_bundle(
        archive,
        cohort,
        start=bcfg["warmup_start"],
        end=bcfg["data_end"],
        execution_delay_days=int(cfg["labels"]["execution_delay_days"]),
    )
    loader = PITDataLoader(bundle)
    dates = pd.DatetimeIndex(sorted(bundle.prices["date"].unique()))
    dates = dates[
        (dates >= pd.Timestamp(cfg["data"]["binance"]["eval_start"], tz="UTC"))
        & (dates <= pd.Timestamp(cfg["data"]["binance"]["eval_end"], tz="UTC"))
    ]

    factor_metadata = pd.read_csv(data_dir / "factor_metadata.csv")
    coverage = pd.read_csv(data_dir / "coverage.csv", index_col=0)
    fdr = pd.read_csv(data_dir / "fdr.csv", index_col=0)
    correlation = pd.read_csv(data_dir / "correlation.csv", index_col=0)
    incremental = pd.read_csv(data_dir / "incremental_ic.csv", index_col=0)
    model_comparison = pd.read_csv(data_dir / "model_comparison.csv", index_col=0)
    segment_metrics = pd.read_csv(data_dir / "segment_metrics.csv", index_col=[0, 1])
    scenarios = pd.read_csv(data_dir / "scenarios.csv", index_col=0)

    horizon = int(cfg["labels"]["horizon_days"])
    delay = int(cfg["labels"]["execution_delay_days"])
    labels = evaluation.make_labels(bundle, horizon, delay)

    per_factor: dict = {}
    if not args.no_recompute:
        facs = compute_factors(loader, dates, cfg)
        z, _cov = preprocess.preprocess_factors(facs, loader, cfg)
        for name in facs:
            per_factor[name] = evaluation.evaluate_factor(z[name], labels, loader, cfg)
        correlation = evaluation.factor_correlation(z)
        incremental = pd.DataFrame(
            {
                n: {
                    "inc_ic_mean": evaluation.incremental_ic(
                        z[n],
                        labels,
                        {k: v for k, v in z.items() if k != n},
                        loader,
                        cfg,
                    )["ic_mean"],
                }
                for n in z
            }
        ).T
    else:
        summary = (
            pd.read_csv(data_dir / "factor_summary.csv", index_col=0)
            if (data_dir / "factor_summary.csv").is_file()
            else pd.DataFrame()
        )
        for path in sorted(data_dir.glob("ic_series__*.csv")):
            name = path.stem.replace("ic_series__", "")
            if name not in set(factor_metadata["name"]):
                continue
            series = pd.read_csv(path, index_col=0, parse_dates=True).iloc[:, 0]
            per_factor[name] = {
                "summary": summary.loc[name].dropna().to_dict()
                if name in summary.index
                else {},
                "ic_series": series,
                "stability": {},
                "decay": None,
                "quantile_returns": {},
            }

    models: dict = {}
    for path in sorted(data_dir.glob("scores__*.csv")):
        name = path.stem.replace("scores__", "")
        scores = pd.read_csv(path, index_col=0, parse_dates=True)
        ic_path = data_dir / f"ic_series__{name}.csv"
        ic = (
            pd.read_csv(ic_path, index_col=0, parse_dates=True).iloc[:, 0]
            if ic_path.is_file()
            else pd.Series(dtype=float)
        )
        models[name] = {"scores": scores, "ic_series": ic, "diagnostics": []}

    bt_summary = json.loads(
        (data_dir / "backtest_summary.json").read_text(encoding="utf-8")
    )
    backtest: dict = {}
    for key, payload in bt_summary.items():
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(key))
        entry = {
            "status": payload.get("status"),
            "metrics": dict(payload.get("metrics") or {}),
            "diagnostics": payload.get("diagnostics") or {},
        }
        for name in ("ledger", "positions", "trades", "attribution"):
            frame = _load_frame(data_dir / f"backtest__{safe}__{name}.csv")
            if frame is not None:
                entry[name] = frame
        if isinstance(entry.get("ledger"), pd.DataFrame) and "nav" in entry["ledger"]:
            entry["metrics"]["nav"] = entry["ledger"]["nav"].astype(float)
        backtest[key] = entry

    benchmark = pd.read_csv(out / "benchmark.csv", index_col=0)
    benchmark_note = benchmark.loc["note"].iloc[0] if "note" in benchmark.index else ""
    benchmark = benchmark.drop(index="note", errors="ignore")
    bench = {name: row.dropna().to_dict() for name, row in benchmark.iterrows()}
    bench["note"] = benchmark_note

    quality_path = data_dir / "data_quality.json"
    if not quality_path.is_file():
        quality_path = out / "data_quality.json"
    quality_json = (
        json.loads(quality_path.read_text(encoding="utf-8"))
        if quality_path.is_file()
        else {}
    )
    funding_gap = (
        json.loads((out / "funding_gap.json").read_text(encoding="utf-8"))
        if (out / "funding_gap.json").is_file()
        else {}
    )
    if funding_gap:
        impact = funding_gap.get("impact") or {}
        funding_gap["impact_note"] = (
            "现有估算未成功匹配持仓（时区对齐问题，匹配数="
            f"{impact.get('n_dropped_matched', 0)}），因此**不能**说影响为 0；"
            "缺口现金流未计入账本，待修复后重算。"
        )
    segment_performance = (
        pd.read_csv(out / "segment_performance.csv", index_col=[0, 1])
        if (out / "segment_performance.csv").is_file()
        else None
    )

    caveats = [
        (
            "zero_recovery.json 的金额用 positions CSV 列 × 最后 close 计算；"
            "该 CSV 实测存的是权重（sum|pos|≈gross_leverage≈1.16），不是 units，"
            "因此其“最坏损益/占 NAV 比例”不可用，**不得**当作最坏界限或“影响可忽略”。"
        ),
        (
            "2025 OOS 切片含 2026-01-01 结算标签（对应 2025-12-31 那根 bar），n_days=366；"
            "年化分母口径待复核。"
        ),
        (
            "非 8h funding 事件被剔除后，相关时段的资金费现金流为缺口；"
            "缺口金额估计当前不可用（见上），未计入账本。"
        ),
    ]

    pipeline_errors = (
        json.loads((data_dir / "pipeline_errors.json").read_text(encoding="utf-8"))
        if (data_dir / "pipeline_errors.json").is_file()
        else []
    )

    real_facts = {
        "cohort": cohort,
        "quality": quality_json,
        "execution": quality_json.get("execution_audit", {}),
        "funding_gaps": funding_gap,
        "segment_performance": segment_performance,
        "caveats": caveats,
        "archive": {
            "n_files": len(
                (Path("data_store/real/provenance.jsonl"))
                .read_text(encoding="utf-8")
                .strip()
                .splitlines()
            )
            if Path("data_store/real/provenance.jsonl").is_file()
            else None,
            "n_requests": None,
            "n_cache_hits": None,
        },
    }

    results = {
        "meta": meta,
        "resolved_config": json.loads(
            (data_dir / "resolved_config.json").read_text(encoding="utf-8")
        ),
        "factor_metadata": factor_metadata,
        "coverage": coverage,
        "evaluation": {"fdr": fdr},
        "correlation": correlation,
        "incremental": incremental,
        "segments": {
            "train": ["2023-01-02", "2023-12-31"],
            "validation": ["2023-12-31", "2024-12-31"],
            "oos": ["2024-12-31", "2025-12-31"],
        },
        "benchmark": bench,
        "real_facts": real_facts,
        "models": models,
        "model_comparison": model_comparison,
        "segment_metrics": segment_metrics,
        "model_diagnostics": json.loads(
            (data_dir / "model_diagnostics.json").read_text(encoding="utf-8")
        ),
        "backtest": backtest,
        "scenarios": scenarios,
        "pipeline_errors": pipeline_errors,
    }
    results["evaluation"]["per_factor"] = per_factor

    written = write_report(results, out, cfg)
    # 重建后补写真实数据事实文件（write_report 不认识这些键）
    (out / "real_facts.json").write_text(
        json.dumps(
            {
                "cohort_id": cohort.get("cohort_id"),
                "execution": real_facts["execution"],
                "funding_gaps": {
                    k: v for k, v in funding_gap.items() if k != "symbols"
                },
                "caveats": caveats,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"[rebuild] {len(written)} files -> {out}；{time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
