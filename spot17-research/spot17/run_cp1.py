"""C-P1 orchestrator: pre-register M_C=2 baselines, run full stress matrix, emit evidence."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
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
    EXPECTED_C_P1_SHA256SUMS_FILES,
    INITIAL_CAPITAL,
    PREFIX_CUTOFF_MS,
    REBALANCE_SLICES_REL,
    TRIALS_LEDGER_REL,
    load_signed_f01_c,
)
from .slices import build_rebalance_slices
from .strategies import (
    PREREGISTERED_STRATEGIES,
    BenchmarkBtcBuyAndHold,
    BenchmarkEqualWeight17,
)


def _ms_to_date_utc(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def _cash_benchmark_metrics(annual_rate: float, n_days: int) -> dict[str, Any]:
    daily_r = (1.0 + annual_rate) ** (1.0 / 365.0) - 1.0
    final_mult = (1.0 + daily_r) ** n_days
    final_eq = INITIAL_CAPITAL * Decimal(str(final_mult))
    return {
        "eval_days": n_days,
        "initial_capital_usdt": f"{INITIAL_CAPITAL:.8f}",
        "final_equity_usdt": f"{final_eq:.8f}",
        "total_return_pct": round((final_mult - 1.0) * 100.0, 6),
        "net_annualized_return_pct": round(annual_rate * 100.0, 6),
        "max_drawdown_hourly_pct": 0.0,
        "daily_return_const": daily_r,
    }


def _render_summary_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = [
        "# 路线 C `C-P1` 首轮无杠杆现货基线历史仿真报告",
        "",
        f"> **强制声明**：{report['disclaimer']}（`{report['mode']}`）。  ",
        f"> **协议状态**：`{report['protocol_status']}`（SHA-256: `{report['protocol_sha256'][:16]}...`）｜**试验计数**：`M_C = {report['M_C']}`（预算上限 `2`，零扫参）｜**MF 系列**：`M = 71` / `ARCHIVE_I05` 未触碰。",
        f"> **幸存者偏差提示**：{SURVIVOR_BIAS_DISCLOSURE}",
        "",
        f"## 一、总体裁决：`{report['overall_verdict']}`",
        "",
        f"- 评估区间：`{report['eval_window']['start_inclusive']}` 至 `{report['eval_window']['end_exclusive']}`（`{report['eval_window']['eval_days']}` 天，含 90 天预热与 `BNB`/`SUI` 上市后 90 天点时准入）。",
        f"- 优胜候选：`{report['winner_candidate_id']}`。",
        "",
        "## 二、预注册候选核心指标对比（全账户净收益口径）",
        "",
        "| 候选 | 1x 净年化 | 2x 净年化 | 3x 净年化 | 1x 最大回撤 | 2x 最大回撤 | 1x 日均换手 | 1x 夏普 | 1x DSR | 2x DSR | Drop-Top-1 (1x / 2x) | HHI | 触线次数 | 门禁结果 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---|",
    ]

    dsr_1x_map = report["dsr"]["1x_vs_0pct"]["results"]
    dsr_2x_map = report["dsr"]["2x_vs_0pct"]["results"]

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
        dsr1 = dsr_1x_map.get(cid, {}).get("dsr")
        dsr2 = dsr_2x_map.get(cid, {}).get("dsr")
        verdict = "PASS" if cdata["gate_verdict"]["all_passed"] else "FAIL"
        lines.append(
            f"| `{cid}` ({cdata['name']}) | {m1['net_annualized_return_pct']:.2f}% | "
            f"{m2['net_annualized_return_pct']:.2f}% | {m3['net_annualized_return_pct']:.2f}% | "
            f"{m1['max_drawdown_hourly_pct']:.2f}% | {m2['max_drawdown_hourly_pct']:.2f}% | "
            f"{m1['daily_avg_gross_turnover_pct']:.2f}% | {m1['sharpe_annualized']:.3f} | "
            f"{dsr1 if dsr1 is not None else 'N/A'} | {dsr2 if dsr2 is not None else 'N/A'} | "
            f"{d1_1x:.2f}% / {d1_2x:.2f}% | {hhi:.4f} | {m1['margin_touch_count']} | **{verdict}** |"
        )

    lines.extend(
        [
            "",
            "## 三、四项同期基准对比",
            "",
            "| 基准 | 净年化 | 累计收益 | 小时最大回撤 | 说明 |",
            "|---|---:|---:|---:|---|",
        ]
    )
    for bname, bdata in report["benchmarks"].items():
        lines.append(
            f"| `{bname}` | {bdata['net_annualized_return_pct']:.2f}% | "
            f"{bdata['total_return_pct']:.2f}% | {bdata['max_drawdown_hourly_pct']:.2f}% | "
            f"{bdata.get('note', '')} |"
        )

    lines.extend(["", "## 四、各候选压力测试与未过门禁明细", ""])
    for cid, cdata in report["candidates"].items():
        gv = cdata["gate_verdict"]
        lines.append(f"### `{cid}` — {cdata['name']}")
        lines.append(
            f"- 门禁判定：`{'PASS' if gv['all_passed'] else 'FAIL'}`；未过项：`{gv['failed_gates']}`"
        )
        lines.append(
            f"- 因果前缀零差检验（截断 2024-01-01Z）：`passed={cdata['prefix_zero_diff']['passed']}`"
            f"（核对 {cdata['prefix_zero_diff']['checked_hours']} 小时，最大偏差 `{cdata['prefix_zero_diff']['max_abs_equity_diff']}`）"
        )
        lines.append(
            f"- Decimal/float64 双账本误差：`1x={cdata['cost_tiers']['1x']['double_ledger_max_rel_err']:.3e}`，"
            f"`2x={cdata['cost_tiers']['2x']['double_ledger_max_rel_err']:.3e}`"
        )
        lines.append(
            f"- 幸存者 Top 币种：`Top1={cdata['attribution_and_hhi']['top1_symbols']}`，"
            f"`Drop-Top-3 (1x)={cdata['survivor_stress']['drop_top_3']['1x']['net_annualized_return_pct']:.2f}%`，"
            f"`Drop-Top-5 (1x)={cdata['survivor_stress']['drop_top_5']['1x']['net_annualized_return_pct']:.2f}%`"
        )
        lines.append(
            f"- 异常小时敏感性（跳过异常小时 1x 净年化）：`{cdata['anomaly_sensitivity_1x']['net_annualized_return_pct']:.2f}%`（跳过交易 {cdata['anomaly_sensitivity_1x']['anomaly_skipped_trades']} 笔）"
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
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def run_c_p1(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
    rebuild_slices: bool = False,
) -> dict[str, Any]:
    """Execute the full pre-registered C-P1 evaluation and write signed evidence."""
    proto_doc, proto_sha = load_signed_f01_c(project_root)

    slice_path = project_root / REBALANCE_SLICES_REL
    if rebuild_slices or not slice_path.is_file():
        slices_meta = build_rebalance_slices(
            source_root=source_root, project_root=project_root
        )
    else:
        activate_fence(
            source_root=source_root, output_root=project_root, allow_writes=True
        )
        slices_meta = {
            "path": REBALANCE_SLICES_REL,
            "file_sha256": _sha256_file(slice_path),
        }

    # Re-ensure fence allows writes strictly inside project_root
    activate_fence(source_root=source_root, output_root=project_root, allow_writes=True)

    dataset = load_panel_dataset(project_root=project_root, load_slices=True)

    # Read slice meta rows_sha256 for audit binding
    import sqlite3

    sconn = sqlite3.connect(
        slice_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        smeta = dict(sconn.execute("SELECT key, value FROM slice_meta").fetchall())
    finally:
        sconn.close()
    slices_rows_sha = smeta["rows_sha256"]
    slices_meta["rows_sha256"] = slices_rows_sha
    slices_meta["row_count"] = int(smeta["row_count"])

    # Run 4 required benchmarks
    bm_ew17_res = run_backtest(
        dataset, BenchmarkEqualWeight17(), BacktestConfig(cost_one_way_bps=10)
    )
    bm_btc_res = run_backtest(
        dataset, BenchmarkBtcBuyAndHold(), BacktestConfig(cost_one_way_bps=10)
    )
    bm_cash0 = _cash_benchmark_metrics(0.0, EVAL_DAYS)
    bm_cash4 = _cash_benchmark_metrics(0.04, EVAL_DAYS)

    benchmarks: dict[str, Any] = {
        "USDT_CASH_0PCT": {**bm_cash0, "note": "无息 USDT 现金基准"},
        "USDT_CASH_4PCT": {**bm_cash4, "note": "4% 年化硬底线对照基准"},
        "INVESTABLE_17SPOT_EQUAL_WEIGHT": {
            **metrics_from_result(bm_ew17_res),
            "note": "点时可投资 17 币现货日频等权（1x 成本）",
        },
        "BTC_SPOT_BUY_AND_HOLD": {
            **metrics_from_result(bm_btc_res),
            "note": "BTC-USDT 100% 现货买入持有（1x 入场成本）",
        },
    }

    # Run pre-registered M_C = 2 strategies across cost, delay, capacity, anomaly, survivor stress
    primary_1x_results: dict[str, BacktestResult] = {}
    primary_2x_results: dict[str, BacktestResult] = {}
    candidate_payloads: dict[str, dict[str, Any]] = {}

    for strategy in PREREGISTERED_STRATEGIES:
        cid = strategy.strategy_id
        cost_metrics: dict[str, dict[str, Any]] = {}
        res_by_cost: dict[str, BacktestResult] = {}
        for tier, bps in COST_TIERS_ONE_WAY_BPS.items():
            cfg = BacktestConfig(cost_one_way_bps=bps, delay_minutes=0)
            res = run_backtest(dataset, strategy, cfg)
            res_by_cost[tier] = res
            cost_metrics[tier] = metrics_from_result(res)

        res_1x = res_by_cost["1x"]
        res_2x = res_by_cost["2x"]
        primary_1x_results[cid] = res_1x
        primary_2x_results[cid] = res_2x

        # Prefix zero-diff causal proof on 1x primary config
        prefix_check = verify_prefix_zero_diff(
            dataset,
            strategy,
            BacktestConfig(cost_one_way_bps=10, delay_minutes=0),
            PREFIX_CUTOFF_MS,
            res_1x,
        )

        # Walk-forward folds (1x and 2x)
        folds_1x = compute_fold_metrics(res_1x)
        folds_2x = compute_fold_metrics(res_2x)

        # Attribution & HHI on 1x primary run
        attribution = compute_pnl_attribution_and_hhi(res_1x.symbol_pnl_dec)

        # Survivor-bias counterfactual re-simulation (Drop-Top-1 / 3 / 5 at 1x and 2x)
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
                ),
            )
            r_drop_2x = run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=20,
                    excluded_symbols=excluded,
                    run_float_shadow=False,
                ),
            )
            survivor_stress[f"drop_top_{k}"] = {
                "excluded_symbols": sorted(excluded),
                "1x": metrics_from_result(r_drop_1x),
                "2x": metrics_from_result(r_drop_2x),
            }

        # Execution delay stress (0m, 1m, 5m, 60m) at 1x and 2x
        delay_1x: dict[str, Any] = {"0m": cost_metrics["1x"]}
        delay_2x: dict[str, Any] = {"0m": cost_metrics["2x"]}
        for dmin in DELAY_MINUTES:
            if dmin == 0:
                continue
            r_d1 = run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=10, delay_minutes=dmin, run_float_shadow=False
                ),
            )
            r_d2 = run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=20, delay_minutes=dmin, run_float_shadow=False
                ),
            )
            delay_1x[f"{dmin}m"] = metrics_from_result(r_d1)
            delay_2x[f"{dmin}m"] = metrics_from_result(r_d2)

        # Minute-volume capacity stress (1.0%, 0.25% of 1m vol_quote) at 1x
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
                ),
            )
            m_cap = metrics_from_result(r_cap)
            m_cap["capacity_clipped_trades"] = r_cap.capacity_clipped_trades
            cap_1x[f"{cpct}pct"] = m_cap

        # Anomaly hour sensitivity (skip rebalance on has_anomaly == 1 hours)
        r_anom = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                skip_anomaly_hours=True,
                run_float_shadow=False,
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

    # Compute Bailey-Lopez de Prado DSR across the N=2 synchronous candidates
    dsr_block = {
        "1x_vs_0pct": compute_deflated_sharpe_ratio(
            {cid: res.daily_returns for cid, res in primary_1x_results.items()},
            annual_hurdle_rate=0.0,
        ),
        "2x_vs_0pct": compute_deflated_sharpe_ratio(
            {cid: res.daily_returns for cid, res in primary_2x_results.items()},
            annual_hurdle_rate=0.0,
        ),
        "1x_vs_4pct": compute_deflated_sharpe_ratio(
            {cid: res.daily_returns for cid, res in primary_1x_results.items()},
            annual_hurdle_rate=0.04,
        ),
        "2x_vs_4pct": compute_deflated_sharpe_ratio(
            {cid: res.daily_returns for cid, res in primary_2x_results.items()},
            annual_hurdle_rate=0.04,
        ),
    }

    # Evaluate F01-C hard gates for each candidate
    passing_cids: list[str] = []
    for cid, payload in candidate_payloads.items():
        gv = evaluate_f01_c_gates(
            metrics_1x=payload["cost_tiers"]["1x"],
            metrics_2x=payload["cost_tiers"]["2x"],
            drop_top1_1x=payload["survivor_stress"]["drop_top_1"]["1x"],
            drop_top1_2x=payload["survivor_stress"]["drop_top_1"]["2x"],
            prefix_check=payload["prefix_zero_diff"],
            dsr_1x_entry=dsr_block["1x_vs_0pct"]["results"].get(cid),
            dsr_2x_entry=dsr_block["2x_vs_0pct"]["results"].get(cid),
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
        overall_verdict = "ARCHIVE_C_P1_NO_PASSING_CANDIDATE"

    # Write independent trial ledger (registry/spot17/trials.jsonl)
    ledger_path = project_root / TRIALS_LEDGER_REL
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_lines: list[str] = []
    for idx, strategy in enumerate(PREREGISTERED_STRATEGIES, start=1):
        cid = strategy.strategy_id
        payload = candidate_payloads[cid]
        entry = {
            "trial_id": idx,
            "M_C_after": idx,
            "project": "SPOT17-C",
            "stage": "C-P1",
            "mode": MODE,
            "disclaimer": DISCLAIMER,
            "candidate_id": cid,
            "name": strategy.name,
            "protocol_sha256": proto_sha,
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
            "dsr_1x": dsr_block["1x_vs_0pct"]["results"].get(cid, {}).get("dsr"),
            "dsr_2x": dsr_block["2x_vs_0pct"]["results"].get(cid, {}).get("dsr"),
            "gates_passed": payload["gate_verdict"]["all_passed"],
            "failed_gates": payload["gate_verdict"]["failed_gates"],
        }
        ledger_lines.append(json.dumps(entry, ensure_ascii=False, sort_keys=True))
    ledger_path.write_text("\n".join(ledger_lines) + "\n", encoding="utf-8")

    # Assemble full C-P1 report JSON
    report: dict[str, Any] = {
        "schema": "SPOT17-C-P1-REPORT-v1.0",
        "disclaimer": DISCLAIMER,
        "mode": MODE,
        "project": "SPOT17-C",
        "stage": "C-P1",
        "strict_access": STRICT_ACCESS,
        "protocol_status": proto_doc["status"],
        "protocol_sha256": proto_sha,
        "c_p0_panel_rows_sha256": proto_doc["c_p0_panel_rows_sha256"],
        "slices_meta": slices_meta,
        "M_C": len(PREREGISTERED_STRATEGIES),
        "M_C_budget_max": 2,
        "mf_series_status": "ARCHIVE_I05",
        "mf_series_M_untouched": 71,
        "survivor_bias_disclosure": SURVIVOR_BIAS_DISCLOSURE,
        "eval_window": proto_doc["data_contract"]["evaluation_window_utc"],
        "overall_verdict": overall_verdict,
        "winner_candidate_id": winner_id,
        "benchmarks": benchmarks,
        "dsr": dsr_block,
        "candidates": candidate_payloads,
    }

    ev_dir = project_root / "evidence" / "c_p1"
    ev_dir.mkdir(parents=True, exist_ok=True)

    # Write c_p1_report.json
    report_path = ev_dir / "c_p1_report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    # Write synchronized daily returns CSV
    csv_path = ev_dir / "c_p1_daily_returns.csv"
    daily_ts = primary_1x_results["C01"].daily_ts
    r_cash0 = 0.0
    r_cash4 = bm_cash4["daily_return_const"]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "day_utc",
                "C01_1x",
                "C01_2x",
                "C02_1x",
                "C02_2x",
                "BM_EW17_1x",
                "BM_BTC_BH_1x",
                "USDT_CASH_0PCT",
                "USDT_CASH_4PCT",
            ]
        )
        for idx, ts in enumerate(daily_ts):
            writer.writerow(
                [
                    _ms_to_date_utc(ts),
                    f"{primary_1x_results['C01'].daily_returns[idx]:.10f}",
                    f"{primary_2x_results['C01'].daily_returns[idx]:.10f}",
                    f"{primary_1x_results['C02'].daily_returns[idx]:.10f}",
                    f"{primary_2x_results['C02'].daily_returns[idx]:.10f}",
                    f"{bm_ew17_res.daily_returns[idx]:.10f}",
                    f"{bm_btc_res.daily_returns[idx]:.10f}",
                    f"{r_cash0:.10f}",
                    f"{r_cash4:.10f}",
                ]
            )

    # Write Markdown summary
    md_path = ev_dir / "c_p1_summary.md"
    md_path.write_text(_render_summary_markdown(report), encoding="utf-8")

    # Write SHA256SUMS.txt
    sums_lines: list[str] = []
    for rel in sorted(EXPECTED_C_P1_SHA256SUMS_FILES):
        digest = _sha256_file(project_root / rel)
        sums_lines.append(f"{digest}  {rel}")
    sums_path = ev_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    return report


def main() -> None:
    report = run_c_p1()
    print(
        json.dumps(
            {
                "stage": report["stage"],
                "M_C": report["M_C"],
                "overall_verdict": report["overall_verdict"],
                "winner_candidate_id": report["winner_candidate_id"],
                "C01_1x_ann": report["candidates"]["C01"]["cost_tiers"]["1x"][
                    "net_annualized_return_pct"
                ],
                "C01_2x_ann": report["candidates"]["C01"]["cost_tiers"]["2x"][
                    "net_annualized_return_pct"
                ],
                "C01_1x_mdd": report["candidates"]["C01"]["cost_tiers"]["1x"][
                    "max_drawdown_hourly_pct"
                ],
                "C02_1x_ann": report["candidates"]["C02"]["cost_tiers"]["1x"][
                    "net_annualized_return_pct"
                ],
                "C02_2x_ann": report["candidates"]["C02"]["cost_tiers"]["2x"][
                    "net_annualized_return_pct"
                ],
                "C02_1x_mdd": report["candidates"]["C02"]["cost_tiers"]["1x"][
                    "max_drawdown_hourly_pct"
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
