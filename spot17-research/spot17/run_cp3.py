"""C-P3 orchestrator: strict ex-ante weekly Monday C05 (M_C: 4 -> 5), cumulative N=5 DSR."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .backtest import (
    BacktestConfig,
    BacktestResult,
    load_panel_dataset,
    run_backtest,
    verify_prefix_zero_diff,
)
from .contract import (
    DEFAULT_PROJECT_ROOT,
    DEFAULT_SOURCE_ROOT,
    DISCLAIMER,
    MODE,
    STRICT_ACCESS,
    SURVIVOR_BIAS_DISCLOSURE,
)
from .fence import activate_fence
from .metrics import (
    compute_deflated_sharpe_ratio,
    compute_fold_metrics,
    compute_pnl_attribution_and_hhi,
    evaluate_f01_c_gates,
    metrics_from_result,
)
from .panel import _sha256_file
from .protocol import (
    CAPACITY_PCTS,
    COST_TIERS_ONE_WAY_BPS,
    DELAY_MINUTES,
    DROP_TOP_KS,
    EVAL_DAYS,
    EXPECTED_C_P3_SHA256SUMS_FILES,
    MAX_M_C_V3_BUDGET,
    PREFIX_CUTOFF_MS,
    REBALANCE_SLICES_REL,
    TRIALS_V2_LEDGER_REL,
    TRIALS_V3_LEDGER_REL,
    load_signed_f01_c_v3,
)
from .strategies import CP3_PREREGISTERED_STRATEGIES


def _ms_to_date_utc(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def _load_archived_prior_daily_returns(
    project_root: Path,
) -> tuple[dict[str, list[float]], dict[str, list[float]]]:
    """Load archived C01..C04 1x & 2x daily returns from C-P1 and C-P2 CSVs for cumulative N=5 DSR."""
    rets_1x: dict[str, list[float]] = {"C01": [], "C02": [], "C03": [], "C04": []}
    rets_2x: dict[str, list[float]] = {"C01": [], "C02": [], "C03": [], "C04": []}

    with (project_root / "evidence" / "c_p1" / "c_p1_daily_returns.csv").open(
        "r", encoding="utf-8", newline=""
    ) as fh:
        for row in csv.DictReader(fh):
            rets_1x["C01"].append(float(row["C01_1x"]))
            rets_2x["C01"].append(float(row["C01_2x"]))
            rets_1x["C02"].append(float(row["C02_1x"]))
            rets_2x["C02"].append(float(row["C02_2x"]))

    with (project_root / "evidence" / "c_p2" / "c_p2_daily_returns.csv").open(
        "r", encoding="utf-8", newline=""
    ) as fh:
        for row in csv.DictReader(fh):
            rets_1x["C03"].append(float(row["C03_1x"]))
            rets_2x["C03"].append(float(row["C03_2x"]))
            rets_1x["C04"].append(float(row["C04_1x"]))
            rets_2x["C04"].append(float(row["C04_2x"]))

    for cid in ("C01", "C02", "C03", "C04"):
        if len(rets_1x[cid]) != EVAL_DAYS or len(rets_2x[cid]) != EVAL_DAYS:
            raise ValueError(f"archived daily returns length mismatch for {cid}")
    return rets_1x, rets_2x


def _render_cp3_summary_markdown(report: dict[str, Any]) -> str:
    cdata = report["candidates"]["C05"]
    m1 = cdata["cost_tiers"]["1x"]
    m2 = cdata["cost_tiers"]["2x"]
    m3 = cdata["cost_tiers"]["3x"]
    d1_1x = cdata["survivor_stress"]["drop_top_1"]["1x"]["net_annualized_return_pct"]
    d1_2x = cdata["survivor_stress"]["drop_top_1"]["2x"]["net_annualized_return_pct"]
    hhi = cdata["attribution_and_hhi"]["positive_pnl_hhi"]
    dsr1 = report["dsr_cumulative_n5"]["1x_vs_0pct"]["results"]["C05"]["dsr"]
    dsr2 = report["dsr_cumulative_n5"]["2x_vs_0pct"]["results"]["C05"]["dsr"]
    dsr1_4 = report["dsr_cumulative_n5"]["1x_vs_4pct"]["results"]["C05"]["dsr"]
    dsr2_4 = report["dsr_cumulative_n5"]["2x_vs_4pct"]["results"]["C05"]["dsr"]
    verdict = "PASS" if cdata["gate_verdict"]["all_passed"] else "FAIL"

    delay_parts = [
        f"{d}m={cdata['delay_stress_1x'][f'{d}m']['net_annualized_return_pct']:.2f}%"
        for d in DELAY_MINUTES
    ]
    cap_parts = [
        f"{c}%={cdata['capacity_stress_1x'][f'{c}pct']['net_annualized_return_pct']:.2f}% (clipped={cdata['capacity_stress_1x'][f'{c}pct']['capacity_clipped_trades']})"
        for c in CAPACITY_PCTS
    ]
    fold_parts = [
        f"{f['fold_id']}={f['annualized_return_pct']:.2f}% (MDD {f['max_drawdown_hourly_pct']:.2f}%)"
        for f in cdata["walk_forward_folds_2x"]
    ]

    lines = [
        "# 路线 C `C-P3` 严格事前因果周频单候选（`C05`）历史仿真报告",
        "",
        f"> **强制声明**：{report['disclaimer']}（`{report['mode']}`）。  ",
        f"> **协议状态**：`{report['protocol_status']}`（`F01-C-v3` SHA-256: `{report['protocol_sha256'][:16]}...`）｜**累计试验计数**：`M_C = {report['M_C']} / {report['M_C_total_budget_max']}`（继承 `C-P1/C-P2` 4 项 + 本轮单候选 1 项，零扫参）｜**MF 系列**：`M = 71` / `ARCHIVE_I05` 未触碰。  ",
        f"> **执行模式**：`{report['execution_causality_mode']}` + `WEEKLY_MONDAY_00_00_UTC`。  ",
        f"> **幸存者偏差提示**：{SURVIVOR_BIAS_DISCLOSURE}",
        "",
        f"## 一、总体裁决：`{report['overall_verdict']}`",
        "",
        f"- 评估区间：`{report['eval_window']['start_inclusive']}` 至 `{report['eval_window']['end_exclusive']}`（`{report['eval_window']['eval_days']}` 天）。",
        f"- 优胜候选：`{report['winner_candidate_id']}`。",
        "",
        "## 二、`C05` 核心指标（全账户净收益口径，绑定累计 `N = 5` DSR）",
        "",
        "| 候选 | 1x 净年化 | 2x 净年化 | 3x 净年化 | 1x / 2x 最大回撤 | 1x 日均换手 | 1x / 2x 夏普 | 1x / 2x DSR (N=5, vs 0%) | 1x / 2x DSR (N=5, vs 4%) | Drop-Top-1 (1x / 2x) | HHI | 触线 | 门禁裁决 |",
        "|---|---:|---:|---:|---|---:|---|---|---|---|---:|---:|---|",
        f"| `C05` ({cdata['name']}) | {m1['net_annualized_return_pct']:.2f}% | {m2['net_annualized_return_pct']:.2f}% | {m3['net_annualized_return_pct']:.2f}% | {m1['max_drawdown_hourly_pct']:.2f}% / {m2['max_drawdown_hourly_pct']:.2f}% | {m1['daily_avg_gross_turnover_pct']:.2f}% | {m1['sharpe_annualized']:.3f} / {m2['sharpe_annualized']:.3f} | {dsr1:.4f} / {dsr2:.4f} | {dsr1_4:.4f} / {dsr2_4:.4f} | {d1_1x:.2f}% / {d1_2x:.2f}% | {hhi:.4f} | {m1['margin_touch_count']} | **{verdict}** |",
        "",
        "## 三、压力测试、四折表现与门禁明细",
        "",
        f"- 门禁判定：`{verdict}`；未过项：`{cdata['gate_verdict']['failed_gates']}`",
        f"- 因果前缀零差（截断 2024-01-01Z）：`passed={cdata['prefix_zero_diff']['passed']}`（核对 {cdata['prefix_zero_diff']['checked_hours']} 小时，最大偏差 `{cdata['prefix_zero_diff']['max_abs_equity_diff']}`）",
        f"- Decimal/float64 双账本误差：`1x={m1['double_ledger_max_rel_err']:.3e}`，`2x={m2['double_ledger_max_rel_err']:.3e}`",
        f"- 幸存者压力：`Top1={cdata['attribution_and_hhi']['top1_symbols']}`，`Drop-Top-3 (1x/2x)={cdata['survivor_stress']['drop_top_3']['1x']['net_annualized_return_pct']:.2f}% / {cdata['survivor_stress']['drop_top_3']['2x']['net_annualized_return_pct']:.2f}%`，`Drop-Top-5 (1x/2x)={cdata['survivor_stress']['drop_top_5']['1x']['net_annualized_return_pct']:.2f}% / {cdata['survivor_stress']['drop_top_5']['2x']['net_annualized_return_pct']:.2f}%`",
        f"- 事前异常小时敏感性（跳过前一时段异常 1x 净年化）：`{cdata['anomaly_sensitivity_1x']['net_annualized_return_pct']:.2f}%`（跳过交易 {cdata['anomaly_sensitivity_1x']['anomaly_skipped_trades']} 笔）",
        f"- 延迟敏感性（1x 净年化）：{', '.join(delay_parts)}",
        f"- 分钟成交额容量压力（1x 净年化）：{', '.join(cap_parts)}",
        f"- Walk-Forward 4 折（2x 年化 / 最大回撤）：{', '.join(fold_parts)}",
        "",
    ]
    return "\n".join(lines)


def run_c_p3(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> dict[str, Any]:
    """Execute strict ex-ante weekly Monday C05 (M_C: 4 -> 5) and write signed C-P3 evidence."""
    activate_fence(source_root=source_root, output_root=project_root, allow_writes=True)

    proto_doc, proto_sha = load_signed_f01_c_v3(project_root)

    pred_ledger_path = project_root / TRIALS_V2_LEDGER_REL
    pred_ledger_sha = _sha256_file(pred_ledger_path)
    pred_lines = [
        line
        for line in pred_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(pred_lines) != 4:
        raise ValueError(
            f"predecessor C-P2 ledger must have 4 lines, got {len(pred_lines)}"
        )

    slice_path = project_root / REBALANCE_SLICES_REL
    sconn = sqlite3.connect(
        slice_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        smeta = dict(sconn.execute("SELECT key, value FROM slice_meta").fetchall())
    finally:
        sconn.close()
    slices_rows_sha = smeta["rows_sha256"]
    slices_meta = {
        "path": REBALANCE_SLICES_REL,
        "file_sha256": _sha256_file(slice_path),
        "row_count": int(smeta["row_count"]),
        "rows_sha256": slices_rows_sha,
    }

    dataset = load_panel_dataset(project_root=project_root, load_slices=True)
    prior_1x, prior_2x = _load_archived_prior_daily_returns(project_root)

    strategy = CP3_PREREGISTERED_STRATEGIES[0]
    cid = strategy.strategy_id

    cost_metrics: dict[str, dict[str, Any]] = {}
    res_by_cost: dict[str, BacktestResult] = {}
    for tier, bps in COST_TIERS_ONE_WAY_BPS.items():
        cfg = BacktestConfig(
            cost_one_way_bps=bps,
            delay_minutes=0,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        )
        res = run_backtest(dataset, strategy, cfg)
        res_by_cost[tier] = res
        cost_metrics[tier] = metrics_from_result(res)

    res_1x = res_by_cost["1x"]
    res_2x = res_by_cost["2x"]

    prefix_check = verify_prefix_zero_diff(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            delay_minutes=0,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
        PREFIX_CUTOFF_MS,
        res_1x,
    )

    folds_1x = compute_fold_metrics(res_1x)
    folds_2x = compute_fold_metrics(res_2x)
    attribution = compute_pnl_attribution_and_hhi(res_1x.symbol_pnl_dec)

    survivor_stress: dict[str, Any] = {}
    for k in DROP_TOP_KS:
        excluded = frozenset(attribution[f"top{k}_symbols"])
        r_drop_1x = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                excluded_symbols=excluded,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        r_drop_2x = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=20,
                excluded_symbols=excluded,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        survivor_stress[f"drop_top_{k}"] = {
            "excluded_symbols": sorted(excluded),
            "1x": metrics_from_result(r_drop_1x),
            "2x": metrics_from_result(r_drop_2x),
        }

    delay_1x: dict[str, Any] = {"0m": cost_metrics["1x"]}
    delay_2x: dict[str, Any] = {"0m": cost_metrics["2x"]}
    for dmin in DELAY_MINUTES:
        if dmin == 0:
            continue
        r_d1 = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                delay_minutes=dmin,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        r_d2 = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=20,
                delay_minutes=dmin,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        delay_1x[f"{dmin}m"] = metrics_from_result(r_d1)
        delay_2x[f"{dmin}m"] = metrics_from_result(r_d2)

    cap_1x: dict[str, Any] = {}
    for cpct in CAPACITY_PCTS:
        r_cap = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                delay_minutes=0,
                capacity_pct=cpct,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        m_cap = metrics_from_result(r_cap)
        m_cap["capacity_clipped_trades"] = r_cap.capacity_clipped_trades
        cap_1x[f"{cpct}pct"] = m_cap

    r_anom = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            skip_anomaly_hours=True,
            run_float_shadow=False,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    m_anom = metrics_from_result(r_anom)
    m_anom["anomaly_skipped_trades"] = r_anom.anomaly_skipped_trades

    # Binding cumulative N=5 DSR (C01..C04 archived + C05 new)
    cum_1x = {**prior_1x, cid: res_1x.daily_returns}
    cum_2x = {**prior_2x, cid: res_2x.daily_returns}
    dsr_cum_n5 = {
        "1x_vs_0pct": compute_deflated_sharpe_ratio(cum_1x, annual_hurdle_rate=0.0),
        "2x_vs_0pct": compute_deflated_sharpe_ratio(cum_2x, annual_hurdle_rate=0.0),
        "1x_vs_4pct": compute_deflated_sharpe_ratio(cum_1x, annual_hurdle_rate=0.04),
        "2x_vs_4pct": compute_deflated_sharpe_ratio(cum_2x, annual_hurdle_rate=0.04),
    }

    gv = evaluate_f01_c_gates(
        metrics_1x=cost_metrics["1x"],
        metrics_2x=cost_metrics["2x"],
        drop_top1_1x=survivor_stress["drop_top_1"]["1x"],
        drop_top1_2x=survivor_stress["drop_top_1"]["2x"],
        prefix_check=prefix_check,
        dsr_1x_entry=dsr_cum_n5["1x_vs_0pct"]["results"].get(cid),
        dsr_2x_entry=dsr_cum_n5["2x_vs_0pct"]["results"].get(cid),
    )

    candidate_payload = {
        "candidate_id": cid,
        "name": strategy.name,
        "rebalance_weekday_utc": 0,
        "cost_tiers": cost_metrics,
        "walk_forward_folds_1x": folds_1x,
        "walk_forward_folds_2x": folds_2x,
        "attribution_and_hhi": attribution,
        "survivor_stress": survivor_stress,
        "delay_stress_1x": delay_1x,
        "delay_stress_2x": delay_2x,
        "capacity_stress_1x": cap_1x,
        "anomaly_sensitivity_1x": m_anom,
        "prefix_zero_diff": prefix_check,
        "gate_verdict": gv,
    }

    if gv["all_passed"]:
        overall_verdict = "PASS_CANDIDATE_FOUND"
        winner_id: str | None = cid
    else:
        overall_verdict = "ARCHIVE_C_P3_NO_PASSING_CANDIDATE"
        winner_id = None

    # Chained cumulative ledger registry/spot17/trials_v3.jsonl (lines 1..4 verbatim + line 5 C05)
    ledger_v3_path = project_root / TRIALS_V3_LEDGER_REL
    ledger_v3_path.parent.mkdir(parents=True, exist_ok=True)
    entry_5 = {
        "trial_id": 5,
        "M_C_after": 5,
        "project": "SPOT17-C",
        "stage": "C-P3",
        "mode": MODE,
        "disclaimer": DISCLAIMER,
        "execution_causality_mode": "strict_ex_ante",
        "rebalance_weekday_utc": 0,
        "candidate_id": cid,
        "name": strategy.name,
        "protocol_sha256": proto_sha,
        "predecessor_ledger_sha256": pred_ledger_sha,
        "c_p0_panel_rows_sha256": proto_doc["c_p0_panel_rows_sha256"],
        "slices_rows_sha256": slices_rows_sha,
        "net_ann_1x_pct": cost_metrics["1x"]["net_annualized_return_pct"],
        "net_ann_2x_pct": cost_metrics["2x"]["net_annualized_return_pct"],
        "max_dd_1x_pct": cost_metrics["1x"]["max_drawdown_hourly_pct"],
        "max_dd_2x_pct": cost_metrics["2x"]["max_drawdown_hourly_pct"],
        "drop_top1_1x_pct": survivor_stress["drop_top_1"]["1x"][
            "net_annualized_return_pct"
        ],
        "drop_top1_2x_pct": survivor_stress["drop_top_1"]["2x"][
            "net_annualized_return_pct"
        ],
        "dsr_n5_1x": dsr_cum_n5["1x_vs_0pct"]["results"].get(cid, {}).get("dsr"),
        "dsr_n5_2x": dsr_cum_n5["2x_vs_0pct"]["results"].get(cid, {}).get("dsr"),
        "gates_passed": gv["all_passed"],
        "failed_gates": gv["failed_gates"],
    }
    v3_lines = list(pred_lines) + [
        json.dumps(entry_5, ensure_ascii=False, sort_keys=True)
    ]
    ledger_v3_path.write_text("\n".join(v3_lines) + "\n", encoding="utf-8")

    report: dict[str, Any] = {
        "schema": "SPOT17-C-P3-REPORT-v1.0",
        "disclaimer": DISCLAIMER,
        "mode": MODE,
        "project": "SPOT17-C",
        "stage": "C-P3",
        "strict_access": STRICT_ACCESS,
        "execution_causality_mode": "strict_ex_ante",
        "rebalance_cadence": "WEEKLY_MONDAY_00_00_UTC",
        "rebalance_weekday_utc": 0,
        "protocol_status": proto_doc["status"],
        "protocol_sha256": proto_sha,
        "predecessor_ledger_sha256": pred_ledger_sha,
        "c_p0_panel_rows_sha256": proto_doc["c_p0_panel_rows_sha256"],
        "c_p1_sha256sums_sha256": proto_doc["c_p1_sha256sums_sha256"],
        "c_p2_sha256sums_sha256": proto_doc["c_p2_sha256sums_sha256"],
        "slices_meta": slices_meta,
        "M_C": MAX_M_C_V3_BUDGET,
        "M_C_total_budget_max": MAX_M_C_V3_BUDGET,
        "mf_series_status": "ARCHIVE_I05",
        "mf_series_M_untouched": 71,
        "survivor_bias_disclosure": SURVIVOR_BIAS_DISCLOSURE,
        "eval_window": proto_doc["data_contract"]["evaluation_window_utc"],
        "overall_verdict": overall_verdict,
        "winner_candidate_id": winner_id,
        "dsr_cumulative_n5": dsr_cum_n5,
        "candidates": {cid: candidate_payload},
    }

    ev_dir = project_root / "evidence" / "c_p3"
    ev_dir.mkdir(parents=True, exist_ok=True)

    (ev_dir / "c_p3_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    csv_path = ev_dir / "c_p3_daily_returns.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["day_utc", "C05_1x", "C05_2x"])
        for idx, ts in enumerate(res_1x.daily_ts):
            writer.writerow(
                [
                    _ms_to_date_utc(ts),
                    f"{res_1x.daily_returns[idx]:.10f}",
                    f"{res_2x.daily_returns[idx]:.10f}",
                ]
            )

    (ev_dir / "c_p3_summary.md").write_text(
        _render_cp3_summary_markdown(report), encoding="utf-8"
    )

    sums_lines: list[str] = []
    for rel in sorted(EXPECTED_C_P3_SHA256SUMS_FILES):
        digest = _sha256_file(project_root / rel)
        sums_lines.append(f"{digest}  {rel}")
    (ev_dir / "SHA256SUMS.txt").write_text(
        "\n".join(sums_lines) + "\n", encoding="utf-8"
    )

    return report


def main() -> None:
    report = run_c_p3()
    c5 = report["candidates"]["C05"]
    print(
        json.dumps(
            {
                "stage": report["stage"],
                "M_C": report["M_C"],
                "overall_verdict": report["overall_verdict"],
                "winner_candidate_id": report["winner_candidate_id"],
                "C05_1x_ann": c5["cost_tiers"]["1x"]["net_annualized_return_pct"],
                "C05_2x_ann": c5["cost_tiers"]["2x"]["net_annualized_return_pct"],
                "C05_1x_mdd": c5["cost_tiers"]["1x"]["max_drawdown_hourly_pct"],
                "C05_2x_mdd": c5["cost_tiers"]["2x"]["max_drawdown_hourly_pct"],
                "C05_1x_turnover": c5["cost_tiers"]["1x"][
                    "daily_avg_gross_turnover_pct"
                ],
                "C05_dsr_n5_1x": report["dsr_cumulative_n5"]["1x_vs_0pct"]["results"][
                    "C05"
                ]["dsr"],
                "C05_dsr_n5_2x": report["dsr_cumulative_n5"]["2x_vs_0pct"]["results"][
                    "C05"
                ]["dsr"],
                "C05_drop_top1_1x": c5["survivor_stress"]["drop_top_1"]["1x"][
                    "net_annualized_return_pct"
                ],
                "C05_drop_top1_2x": c5["survivor_stress"]["drop_top_1"]["2x"][
                    "net_annualized_return_pct"
                ],
                "C05_gate": c5["gate_verdict"]["all_passed"],
                "C05_failed": c5["gate_verdict"]["failed_gates"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
