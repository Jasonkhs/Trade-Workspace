"""C-P2 orchestrator: strict ex-ante execution, incremental M_C: 2 -> 4, cumulative N=4 DSR."""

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
    EXPECTED_C_P2_SHA256SUMS_FILES,
    MAX_M_C_V2_BUDGET,
    PREFIX_CUTOFF_MS,
    REBALANCE_SLICES_REL,
    TRIALS_LEDGER_REL,
    TRIALS_V2_LEDGER_REL,
    load_signed_f01_c_v2,
)
from .strategies import CP2_PREREGISTERED_STRATEGIES


def _ms_to_date_utc(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def _load_cp1_archived_daily_returns(
    project_root: Path,
) -> tuple[dict[str, list[float]], dict[str, list[float]]]:
    """Load archived C01/C02 1x & 2x daily returns from C-P1 CSV for cumulative N=4 DSR."""
    csv_path = project_root / "evidence" / "c_p1" / "c_p1_daily_returns.csv"
    c1_1x: list[float] = []
    c1_2x: list[float] = []
    c2_1x: list[float] = []
    c2_2x: list[float] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            c1_1x.append(float(row["C01_1x"]))
            c1_2x.append(float(row["C01_2x"]))
            c2_1x.append(float(row["C02_1x"]))
            c2_2x.append(float(row["C02_2x"]))
    if len(c1_1x) != EVAL_DAYS:
        raise ValueError(f"archived C-P1 CSV length mismatch: {len(c1_1x)}")
    return {"C01": c1_1x, "C02": c2_1x}, {"C01": c1_2x, "C02": c2_2x}


def _render_cp2_summary_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = [
        "# 路线 C `C-P2` 严格事前因果无杠杆现货基线历史仿真报告",
        "",
        f"> **强制声明**：{report['disclaimer']}（`{report['mode']}`）。  ",
        f"> **协议状态**：`{report['protocol_status']}`（`F01-C-v2` SHA-256: `{report['protocol_sha256'][:16]}...`）｜**累计试验计数**：`M_C = {report['M_C']} / {report['M_C_total_budget_max']}`（继承 `C-P1` 2 项 + 本轮新增 2 项，零扫参）｜**MF 系列**：`M = 71` / `ARCHIVE_I05` 未触碰。  ",
        f"> **执行因果模式**：`{report['execution_causality_mode']}`（彻底消除 C-P1 审计指出的小时内事后 `all_zero_vol`/`has_anomaly` 状态风险）。  ",
        f"> **幸存者偏差提示**：{SURVIVOR_BIAS_DISCLOSURE}",
        "",
        f"## 一、总体裁决：`{report['overall_verdict']}`",
        "",
        f"- 评估区间：`{report['eval_window']['start_inclusive']}` 至 `{report['eval_window']['end_exclusive']}`（`{report['eval_window']['eval_days']}` 天）。",
        f"- 优胜候选：`{report['winner_candidate_id']}`。",
        "",
        "## 二、`C-P2` 预注册候选核心指标对比（全账户净收益口径，绑定累计 `N = 4` DSR）",
        "",
        "| 候选 | 1x 净年化 | 2x 净年化 | 3x 净年化 | 1x 最大回撤 | 2x 最大回撤 | 1x 日均换手 | 1x 夏普 | 1x / 2x DSR (N=4, vs 0%) | 1x / 2x DSR (N=4, vs 4%) | Drop-Top-1 (1x / 2x) | HHI | 触线 | 门禁裁决 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---:|---:|---|",
    ]

    dsr1_map = report["dsr_cumulative_n4"]["1x_vs_0pct"]["results"]
    dsr2_map = report["dsr_cumulative_n4"]["2x_vs_0pct"]["results"]
    dsr1_4_map = report["dsr_cumulative_n4"]["1x_vs_4pct"]["results"]
    dsr2_4_map = report["dsr_cumulative_n4"]["2x_vs_4pct"]["results"]

    for cid, cdata in report["candidates"].items():
        m1 = cdata["cost_tiers"]["1x"]
        m2 = cdata["cost_tiers"]["2x"]
        m3 = cdata["cost_tiers"]["3x"]
        d1_1x = cdata["survivor_stress"]["drop_top_1"]["1x"][
            "net_annualized_return_pct"
        ]
        d1_2x = cdata["survivor_stress"]["drop_top_1"]["2x"][
            "net_annualized_return_pct"
        ]
        hhi = cdata["attribution_and_hhi"]["positive_pnl_hhi"]
        d1 = dsr1_map.get(cid, {}).get("dsr")
        d2 = dsr2_map.get(cid, {}).get("dsr")
        d1_4 = dsr1_4_map.get(cid, {}).get("dsr")
        d2_4 = dsr2_4_map.get(cid, {}).get("dsr")
        verdict = "PASS" if cdata["gate_verdict"]["all_passed"] else "FAIL"
        lines.append(
            f"| `{cid}` ({cdata['name']}) | {m1['net_annualized_return_pct']:.2f}% | "
            f"{m2['net_annualized_return_pct']:.2f}% | {m3['net_annualized_return_pct']:.2f}% | "
            f"{m1['max_drawdown_hourly_pct']:.2f}% | {m2['max_drawdown_hourly_pct']:.2f}% | "
            f"{m1['daily_avg_gross_turnover_pct']:.2f}% | {m1['sharpe_annualized']:.3f} | "
            f"{d1:.4f} / {d2:.4f} | {d1_4:.4f} / {d2_4:.4f} | "
            f"{d1_1x:.2f}% / {d1_2x:.2f}% | {hhi:.4f} | {m1['margin_touch_count']} | **{verdict}** |"
        )

    lines.extend(["", "## 三、压力测试、四折表现与门禁明细", ""])
    for cid, cdata in report["candidates"].items():
        gv = cdata["gate_verdict"]
        lines.append(f"### `{cid}` — {cdata['name']}")
        lines.append(
            f"- 门禁判定：`{'PASS' if gv['all_passed'] else 'FAIL'}`；未过项：`{gv['failed_gates']}`"
        )
        lines.append(
            f"- 因果前缀零差（截断 2024-01-01Z）：`passed={cdata['prefix_zero_diff']['passed']}`"
            f"（核对 {cdata['prefix_zero_diff']['checked_hours']} 小时，最大偏差 `{cdata['prefix_zero_diff']['max_abs_equity_diff']}`）"
        )
        lines.append(
            f"- Decimal/float64 双账本误差：`1x={cdata['cost_tiers']['1x']['double_ledger_max_rel_err']:.3e}`，"
            f"`2x={cdata['cost_tiers']['2x']['double_ledger_max_rel_err']:.3e}`"
        )
        lines.append(
            f"- 幸存者压力：`Top1={cdata['attribution_and_hhi']['top1_symbols']}`，"
            f"`Drop-Top-3 (1x/2x)={cdata['survivor_stress']['drop_top_3']['1x']['net_annualized_return_pct']:.2f}% / {cdata['survivor_stress']['drop_top_3']['2x']['net_annualized_return_pct']:.2f}%`，"
            f"`Drop-Top-5 (1x/2x)={cdata['survivor_stress']['drop_top_5']['1x']['net_annualized_return_pct']:.2f}% / {cdata['survivor_stress']['drop_top_5']['2x']['net_annualized_return_pct']:.2f}%`"
        )
        lines.append(
            f"- 事前异常小时敏感性（跳过前一时段异常 1x 净年化）：`{cdata['anomaly_sensitivity_1x']['net_annualized_return_pct']:.2f}%`"
            f"（跳过交易 {cdata['anomaly_sensitivity_1x']['anomaly_skipped_trades']} 笔）"
        )
        delay_parts = [
            f"{d}m={cdata['delay_stress_1x'][f'{d}m']['net_annualized_return_pct']:.2f}%"
            for d in DELAY_MINUTES
        ]
        cap_parts = [
            f"{c}%={cdata['capacity_stress_1x'][f'{c}pct']['net_annualized_return_pct']:.2f}% (clipped={cdata['capacity_stress_1x'][f'{c}pct']['capacity_clipped_trades']})"
            for c in CAPACITY_PCTS
        ]
        lines.append(f"- 延迟敏感性（1x 净年化）：{', '.join(delay_parts)}")
        lines.append(f"- 分钟成交额容量压力（1x 净年化）：{', '.join(cap_parts)}")
        fold_parts = [
            f"{f['fold_id']}={f['annualized_return_pct']:.2f}% (MDD {f['max_drawdown_hourly_pct']:.2f}%)"
            for f in cdata["walk_forward_folds_2x"]
        ]
        lines.append(
            f"- Walk-Forward 4 折（2x 年化 / 最大回撤）：{', '.join(fold_parts)}"
        )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def run_c_p2(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> dict[str, Any]:
    """Execute strict ex-ante C-P2 pre-registered baselines (C03, C04; M_C: 2 -> 4)."""
    activate_fence(source_root=source_root, output_root=project_root, allow_writes=True)

    proto_doc, proto_sha = load_signed_f01_c_v2(project_root)

    # Verify predecessor C-P1 trial ledger exists and read verbatim lines 1..2 (never modify!)
    pred_ledger_path = project_root / TRIALS_LEDGER_REL
    pred_ledger_sha = _sha256_file(pred_ledger_path)
    pred_lines = [
        line
        for line in pred_ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(pred_lines) != 2:
        raise ValueError(
            f"predecessor C-P1 ledger must have 2 lines, got {len(pred_lines)}"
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
    cp1_1x_rets, cp1_2x_rets = _load_cp1_archived_daily_returns(project_root)

    primary_1x_results: dict[str, BacktestResult] = {}
    primary_2x_results: dict[str, BacktestResult] = {}
    candidate_payloads: dict[str, dict[str, Any]] = {}

    for strategy in CP2_PREREGISTERED_STRATEGIES:
        cid = strategy.strategy_id
        cost_metrics: dict[str, dict[str, Any]] = {}
        res_by_cost: dict[str, BacktestResult] = {}
        for tier, bps in COST_TIERS_ONE_WAY_BPS.items():
            cfg = BacktestConfig(
                cost_one_way_bps=bps,
                delay_minutes=0,
                execution_causality_mode="strict_ex_ante",
            )
            res = run_backtest(dataset, strategy, cfg)
            res_by_cost[tier] = res
            cost_metrics[tier] = metrics_from_result(res)

        res_1x = res_by_cost["1x"]
        res_2x = res_by_cost["2x"]
        primary_1x_results[cid] = res_1x
        primary_2x_results[cid] = res_2x

        prefix_check = verify_prefix_zero_diff(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                delay_minutes=0,
                execution_causality_mode="strict_ex_ante",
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
            ),
        )
        m_anom = metrics_from_result(r_anom)
        m_anom["anomaly_skipped_trades"] = r_anom.anomaly_skipped_trades

        candidate_payloads[cid] = {
            "candidate_id": cid,
            "name": strategy.name,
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
        }

    # Binding cumulative N=4 DSR (C01, C02 archived + C03, C04 new)
    cum_1x_rets = {
        **cp1_1x_rets,
        **{cid: res.daily_returns for cid, res in primary_1x_results.items()},
    }
    cum_2x_rets = {
        **cp1_2x_rets,
        **{cid: res.daily_returns for cid, res in primary_2x_results.items()},
    }
    dsr_cum_n4 = {
        "1x_vs_0pct": compute_deflated_sharpe_ratio(
            cum_1x_rets, annual_hurdle_rate=0.0
        ),
        "2x_vs_0pct": compute_deflated_sharpe_ratio(
            cum_2x_rets, annual_hurdle_rate=0.0
        ),
        "1x_vs_4pct": compute_deflated_sharpe_ratio(
            cum_1x_rets, annual_hurdle_rate=0.04
        ),
        "2x_vs_4pct": compute_deflated_sharpe_ratio(
            cum_2x_rets, annual_hurdle_rate=0.04
        ),
    }
    dsr_cp2_n2_ref = {
        "1x_vs_0pct": compute_deflated_sharpe_ratio(
            {cid: res.daily_returns for cid, res in primary_1x_results.items()},
            annual_hurdle_rate=0.0,
        ),
        "2x_vs_0pct": compute_deflated_sharpe_ratio(
            {cid: res.daily_returns for cid, res in primary_2x_results.items()},
            annual_hurdle_rate=0.0,
        ),
    }

    # Evaluate hard F01-C-v2 gates using binding cumulative N=4 DSR
    passing_cids: list[str] = []
    for cid, payload in candidate_payloads.items():
        gv = evaluate_f01_c_gates(
            metrics_1x=payload["cost_tiers"]["1x"],
            metrics_2x=payload["cost_tiers"]["2x"],
            drop_top1_1x=payload["survivor_stress"]["drop_top_1"]["1x"],
            drop_top1_2x=payload["survivor_stress"]["drop_top_1"]["2x"],
            prefix_check=payload["prefix_zero_diff"],
            dsr_1x_entry=dsr_cum_n4["1x_vs_0pct"]["results"].get(cid),
            dsr_2x_entry=dsr_cum_n4["2x_vs_0pct"]["results"].get(cid),
        )
        payload["gate_verdict"] = gv
        if gv["all_passed"]:
            passing_cids.append(cid)

    winner_id: str | None = None
    if passing_cids:
        passing_cids.sort(
            key=lambda c: (
                -candidate_payloads[c]["cost_tiers"]["2x"]["net_annualized_return_pct"],
                c,
            )
        )
        winner_id = passing_cids[0]
        overall_verdict = "PASS_CANDIDATE_FOUND"
    else:
        overall_verdict = "ARCHIVE_C_P2_NO_PASSING_CANDIDATE"

    # Write chained cumulative trial ledger registry/spot17/trials_v2.jsonl (lines 1..2 verbatim + 3..4 new)
    ledger_v2_path = project_root / TRIALS_V2_LEDGER_REL
    ledger_v2_path.parent.mkdir(parents=True, exist_ok=True)
    v2_lines = list(pred_lines)
    for idx, strategy in enumerate(CP2_PREREGISTERED_STRATEGIES, start=3):
        cid = strategy.strategy_id
        payload = candidate_payloads[cid]
        entry = {
            "trial_id": idx,
            "M_C_after": idx,
            "project": "SPOT17-C",
            "stage": "C-P2",
            "mode": MODE,
            "disclaimer": DISCLAIMER,
            "execution_causality_mode": "strict_ex_ante",
            "candidate_id": cid,
            "name": strategy.name,
            "protocol_sha256": proto_sha,
            "predecessor_ledger_sha256": pred_ledger_sha,
            "c_p0_panel_rows_sha256": proto_doc["c_p0_panel_rows_sha256"],
            "slices_rows_sha256": slices_rows_sha,
            "net_ann_1x_pct": payload["cost_tiers"]["1x"]["net_annualized_return_pct"],
            "net_ann_2x_pct": payload["cost_tiers"]["2x"]["net_annualized_return_pct"],
            "max_dd_1x_pct": payload["cost_tiers"]["1x"]["max_drawdown_hourly_pct"],
            "max_dd_2x_pct": payload["cost_tiers"]["2x"]["max_drawdown_hourly_pct"],
            "drop_top1_1x_pct": payload["survivor_stress"]["drop_top_1"]["1x"][
                "net_annualized_return_pct"
            ],
            "drop_top1_2x_pct": payload["survivor_stress"]["drop_top_1"]["2x"][
                "net_annualized_return_pct"
            ],
            "dsr_n4_1x": dsr_cum_n4["1x_vs_0pct"]["results"].get(cid, {}).get("dsr"),
            "dsr_n4_2x": dsr_cum_n4["2x_vs_0pct"]["results"].get(cid, {}).get("dsr"),
            "gates_passed": payload["gate_verdict"]["all_passed"],
            "failed_gates": payload["gate_verdict"]["failed_gates"],
        }
        v2_lines.append(json.dumps(entry, ensure_ascii=False, sort_keys=True))
    ledger_v2_path.write_text("\n".join(v2_lines) + "\n", encoding="utf-8")

    report: dict[str, Any] = {
        "schema": "SPOT17-C-P2-REPORT-v1.0",
        "disclaimer": DISCLAIMER,
        "mode": MODE,
        "project": "SPOT17-C",
        "stage": "C-P2",
        "strict_access": STRICT_ACCESS,
        "execution_causality_mode": "strict_ex_ante",
        "protocol_status": proto_doc["status"],
        "protocol_sha256": proto_sha,
        "predecessor_ledger_sha256": pred_ledger_sha,
        "c_p0_panel_rows_sha256": proto_doc["c_p0_panel_rows_sha256"],
        "c_p1_sha256sums_sha256": proto_doc["c_p1_sha256sums_sha256"],
        "slices_meta": slices_meta,
        "M_C": MAX_M_C_V2_BUDGET,
        "M_C_total_budget_max": MAX_M_C_V2_BUDGET,
        "mf_series_status": "ARCHIVE_I05",
        "mf_series_M_untouched": 71,
        "survivor_bias_disclosure": SURVIVOR_BIAS_DISCLOSURE,
        "eval_window": proto_doc["data_contract"]["evaluation_window_utc"],
        "overall_verdict": overall_verdict,
        "winner_candidate_id": winner_id,
        "dsr_cumulative_n4": dsr_cum_n4,
        "dsr_cp2_n2_reference": dsr_cp2_n2_ref,
        "candidates": candidate_payloads,
    }

    ev_dir = project_root / "evidence" / "c_p2"
    ev_dir.mkdir(parents=True, exist_ok=True)

    (ev_dir / "c_p2_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    csv_path = ev_dir / "c_p2_daily_returns.csv"
    daily_ts = primary_1x_results["C03"].daily_ts
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["day_utc", "C03_1x", "C03_2x", "C04_1x", "C04_2x"])
        for idx, ts in enumerate(daily_ts):
            writer.writerow(
                [
                    _ms_to_date_utc(ts),
                    f"{primary_1x_results['C03'].daily_returns[idx]:.10f}",
                    f"{primary_2x_results['C03'].daily_returns[idx]:.10f}",
                    f"{primary_1x_results['C04'].daily_returns[idx]:.10f}",
                    f"{primary_2x_results['C04'].daily_returns[idx]:.10f}",
                ]
            )

    (ev_dir / "c_p2_summary.md").write_text(
        _render_cp2_summary_markdown(report), encoding="utf-8"
    )

    sums_lines: list[str] = []
    for rel in sorted(EXPECTED_C_P2_SHA256SUMS_FILES):
        digest = _sha256_file(project_root / rel)
        sums_lines.append(f"{digest}  {rel}")
    (ev_dir / "SHA256SUMS.txt").write_text(
        "\n".join(sums_lines) + "\n", encoding="utf-8"
    )

    return report


def main() -> None:
    report = run_c_p2()
    print(
        json.dumps(
            {
                "stage": report["stage"],
                "M_C": report["M_C"],
                "execution_causality_mode": report["execution_causality_mode"],
                "overall_verdict": report["overall_verdict"],
                "winner_candidate_id": report["winner_candidate_id"],
                "C03_1x_ann": report["candidates"]["C03"]["cost_tiers"]["1x"][
                    "net_annualized_return_pct"
                ],
                "C03_2x_ann": report["candidates"]["C03"]["cost_tiers"]["2x"][
                    "net_annualized_return_pct"
                ],
                "C03_2x_mdd": report["candidates"]["C03"]["cost_tiers"]["2x"][
                    "max_drawdown_hourly_pct"
                ],
                "C03_gate": report["candidates"]["C03"]["gate_verdict"]["all_passed"],
                "C03_failed": report["candidates"]["C03"]["gate_verdict"][
                    "failed_gates"
                ],
                "C04_1x_ann": report["candidates"]["C04"]["cost_tiers"]["1x"][
                    "net_annualized_return_pct"
                ],
                "C04_2x_ann": report["candidates"]["C04"]["cost_tiers"]["2x"][
                    "net_annualized_return_pct"
                ],
                "C04_2x_mdd": report["candidates"]["C04"]["cost_tiers"]["2x"][
                    "max_drawdown_hourly_pct"
                ],
                "C04_gate": report["candidates"]["C04"]["gate_verdict"]["all_passed"],
                "C04_failed": report["candidates"]["C04"]["gate_verdict"][
                    "failed_gates"
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
