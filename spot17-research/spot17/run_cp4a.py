"""C-P4A one-shot sealed outer batch orchestrator for frozen C05 (strict_ex_ante, M_C_outer=1/1)."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
from statistics import NormalDist
from typing import Any

from .backtest import (
    BacktestConfig,
    BacktestResult,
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
from .metrics import (
    compute_pnl_attribution_and_hhi,
    metrics_from_result,
)
from .outer_panel import (
    OUTER_DAYS,
    OUTER_MIDPOINT_MS,
    OUTER_PANEL_REL,
    OUTER_SLICES_REL,
    OUTER_WARMUP_DAYS,
    build_outer_panel_and_slices,
    load_stitched_outer_dataset,
)
from .panel import _sha256_file
from .protocol import (
    CAPACITY_PCTS,
    COST_TIERS_ONE_WAY_BPS,
    DELAY_MINUTES,
    DROP_TOP_KS,
    INITIAL_CAPITAL,
)
from .strategies import (
    BenchmarkBtcBuyAndHold,
    BenchmarkEqualWeight17,
    C05DualMomVol8DDThrottleWeekly,
)

F02_C_PROTOCOL_REL = "protocol/F02-C.json"
OUTER_LEDGER_REL = "registry/spot17/outer_trials.jsonl"
TSA_RECEIPT_REL = "evidence/c_p4a/F02-C.tsr"

EXPECTED_C_P4A_SHA256SUMS_FILES: frozenset[str] = frozenset(
    {
        F02_C_PROTOCOL_REL,
        TSA_RECEIPT_REL,
        OUTER_PANEL_REL,
        OUTER_SLICES_REL,
        OUTER_LEDGER_REL,
        "evidence/c_p4a/c_p4a_report.json",
        "evidence/c_p4a/c_p4a_daily_returns.csv",
        "evidence/c_p4a/c_p4a_summary.md",
    }
)

_STD_NORMAL = NormalDist(0.0, 1.0)


def _ms_to_date_utc(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def load_signed_f02_c(
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> tuple[dict[str, Any], str]:
    """Load and strictly validate formally signed F02-C.json and frozen inner bindings."""
    path = project_root / F02_C_PROTOCOL_REL
    if not path.is_file():
        raise FileNotFoundError(f"missing signed F02-C protocol: {path}")
    raw = path.read_bytes()
    digest = _sha256_file(path)
    doc = json.loads(raw.decode("utf-8"))
    if doc.get("status") != "SIGNED_BY_USER":
        raise ValueError(f"F02-C is not signed by user: status={doc.get('status')}")
    binding = doc.get("frozen_inner_winner_binding", {})
    if binding.get("winner_candidate_id") != "C05":
        raise ValueError("F02-C winner_candidate_id must be C05")
    if binding.get("parameter_modification_allowed") is not False:
        raise ValueError("F02-C parameter_modification_allowed must be false")
    if binding.get("fallback_candidates_allowed") is not False:
        raise ValueError("F02-C fallback_candidates_allowed must be false")
    # Verify all 5 frozen inner files match exact SHA-256 on disk
    frozen_checks = {
        "protocol/F01-C-v3.json": binding["f01_c_v3_protocol_sha256"],
        "evidence/c_p3/SHA256SUMS.txt": binding["c_p3_sha256sums_sha256"],
        "registry/spot17/trials_v3.jsonl": binding["trials_v3_ledger_sha256"],
        "spot17/strategies.py": binding["strategies_py_sha256"],
        "spot17/backtest.py": binding["backtest_py_sha256"],
    }
    for rel, expected_sha in frozen_checks.items():
        actual_sha = _sha256_file(project_root / rel)
        if actual_sha != expected_sha:
            raise ValueError(
                f"frozen inner file drift for {rel}: {actual_sha} != {expected_sha}"
            )
    batch_scripts = doc.get("frozen_cp4a_batch_scripts")
    if not isinstance(batch_scripts, dict):
        raise ValueError("F02-C missing required frozen_cp4a_batch_scripts binding")
    script_checks = {
        "spot17/outer_panel.py": batch_scripts["outer_panel_py_sha256"],
        "spot17/run_cp4a.py": batch_scripts["run_cp4a_py_sha256"],
        "spot17/verify_cp4a.py": batch_scripts["verify_cp4a_py_sha256"],
    }
    for rel, expected_sha in script_checks.items():
        actual_sha = _sha256_file(project_root / rel)
        if actual_sha != expected_sha:
            raise ValueError(
                f"frozen C-P4A batch script drift for {rel}: {actual_sha} != {expected_sha}"
            )
    return doc, digest


def compute_probabilistic_sharpe(
    daily_returns: list[float],
    *,
    annual_hurdle_rate: float = 0.0,
) -> dict[str, Any]:
    """Compute outer single-candidate Sharpe, t-stat, and Probabilistic Sharpe Ratio (PSR)."""
    n = len(daily_returns)
    if n < 4:
        return {"judgable": False, "n_days": n, "psr": None}
    daily_hurdle = (1.0 + annual_hurdle_rate) ** (1.0 / 365.0) - 1.0
    excess = [r - daily_hurdle for r in daily_returns]
    mean_r = sum(excess) / n
    var_r = sum((r - mean_r) ** 2 for r in excess) / (n - 1)
    std_r = math.sqrt(max(0.0, var_r))
    if std_r <= 0.0:
        return {"judgable": False, "n_days": n, "psr": None}
    sr_d = mean_r / std_r
    sr_ann = sr_d * math.sqrt(365.0)
    t_stat = sr_d * math.sqrt(n)
    skew = sum(((r - mean_r) / std_r) ** 3 for r in excess) / n
    kurt = sum(((r - mean_r) / std_r) ** 4 for r in excess) / n
    denom_inner = 1.0 - skew * sr_d + ((kurt - 1.0) / 4.0) * (sr_d * sr_d)
    if denom_inner <= 0.0:
        return {"judgable": False, "n_days": n, "psr": None}
    se_sr = math.sqrt(denom_inner / (n - 1))
    z_stat = sr_d / se_sr
    psr = _STD_NORMAL.cdf(z_stat)
    return {
        "judgable": True,
        "n_days": n,
        "annual_hurdle_rate": annual_hurdle_rate,
        "sr_daily": round(sr_d, 8),
        "sr_annualized": round(sr_ann, 6),
        "t_stat": round(t_stat, 6),
        "se_sr_daily": round(se_sr, 8),
        "z_stat": round(z_stat, 6),
        "psr": round(psr, 6),
        "underpowered_lt_180d": n < 180,
    }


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


def evaluate_cp4a_gates(
    *,
    metrics_1x: dict[str, Any],
    metrics_2x: dict[str, Any],
    cash4_total_return_pct: float,
    drop_top1_1x: dict[str, Any],
    drop_top1_2x: dict[str, Any],
    prefix_1x: dict[str, Any],
    prefix_2x: dict[str, Any],
    unresumed_halt_veto_triggered: bool = False,
    unresumed_halt_conservative_passed: bool = True,
) -> dict[str, Any]:
    """Evaluate all formally frozen F02-C Track A hard veto gates."""
    checks = {
        "max_dd_1x_le_15pct": metrics_1x["max_drawdown_hourly_pct"] <= 15.0,
        "max_dd_2x_le_15pct": metrics_2x["max_drawdown_hourly_pct"] <= 15.0,
        "zero_margin_touch_1x": metrics_1x["margin_touch_count"] == 0,
        "zero_margin_touch_2x": metrics_2x["margin_touch_count"] == 0,
        "turnover_1x_le_20pct": metrics_1x["daily_avg_gross_turnover_pct"] <= 20.0,
        "turnover_2x_le_20pct": metrics_2x["daily_avg_gross_turnover_pct"] <= 20.0,
        "net_ann_1x_gt_4pct": metrics_1x["net_annualized_return_pct"] > 4.0,
        "net_ann_2x_gt_4pct": metrics_2x["net_annualized_return_pct"] > 4.0,
        "cum_ret_1x_gt_0pct": metrics_1x["total_return_pct"] > 0.0,
        "cum_ret_2x_gt_0pct": metrics_2x["total_return_pct"] > 0.0,
        "2x_beats_cash_4pct": metrics_2x["total_return_pct"] > cash4_total_return_pct,
        "drop_top1_1x_gt_4pct": drop_top1_1x["net_annualized_return_pct"] > 4.0,
        "drop_top1_2x_gt_4pct": drop_top1_2x["net_annualized_return_pct"] > 4.0,
        "double_ledger_1x": bool(metrics_1x["double_ledger_passed"]),
        "double_ledger_2x": bool(metrics_2x["double_ledger_passed"]),
        "prefix_zero_diff_1x": bool(prefix_1x["passed"]),
        "prefix_zero_diff_2x": bool(prefix_2x["passed"]),
        "delisting_or_unresumed_halt_conservative_veto": (
            (not unresumed_halt_veto_triggered) or unresumed_halt_conservative_passed
        ),
    }
    failed = [k for k, v in checks.items() if not v]
    return {
        "all_passed": len(failed) == 0,
        "failed_gates": failed,
        "checks": checks,
    }


def derive_cp4a_verdict(gate_verdict: dict[str, Any]) -> tuple[str, str | None]:
    if gate_verdict["all_passed"]:
        return "PASS_OUTER_C05_ELIGIBLE_FOR_TRACK_B_PAPER_ONLY", "C05"
    return "ARCHIVE_C_OUTER_FAIL", None


def _render_cp4a_summary_markdown(report: dict[str, Any]) -> str:
    c5 = report["candidate"]
    m1 = c5["cost_tiers"]["1x"]
    m2 = c5["cost_tiers"]["2x"]
    m3 = c5["cost_tiers"]["3x"]
    d1_1x = c5["survivor_stress"]["drop_top_1"]["1x"]["net_annualized_return_pct"]
    d1_2x = c5["survivor_stress"]["drop_top_1"]["2x"]["net_annualized_return_pct"]
    d3_1x = c5["survivor_stress"]["drop_top_3"]["1x"]["net_annualized_return_pct"]
    d3_2x = c5["survivor_stress"]["drop_top_3"]["2x"]["net_annualized_return_pct"]
    d5_1x = c5["survivor_stress"]["drop_top_5"]["1x"]["net_annualized_return_pct"]
    d5_2x = c5["survivor_stress"]["drop_top_5"]["2x"]["net_annualized_return_pct"]
    hhi = c5["attribution_and_hhi"]["positive_pnl_hhi"]
    psr1_0 = c5["psr"]["1x_vs_0pct"]["psr"]
    psr2_0 = c5["psr"]["2x_vs_0pct"]["psr"]
    psr1_4 = c5["psr"]["1x_vs_4pct"]["psr"]
    psr2_4 = c5["psr"]["2x_vs_4pct"]["psr"]
    gv = c5["gate_verdict"]

    delay_parts = [
        f"{d}m={c5['delay_stress_1x'][f'{d}m']['net_annualized_return_pct']:.2f}%"
        for d in DELAY_MINUTES
    ]
    cap_parts = [
        f"{c}%={c5['capacity_stress_1x'][f'{c}pct']['net_annualized_return_pct']:.2f}% (clipped={c5['capacity_stress_1x'][f'{c}pct']['capacity_clipped_trades']})"
        for c in CAPACITY_PCTS
    ]

    lines = [
        "# 路线 C `C-P4A` 单候选 `C05` 一次性历史外层验证报告",
        "",
        f"> **强制声明**：{report['disclaimer']}（`{report['mode']}`，`strict_access = {report['strict_access']}`）。  ",
        f"> **协议与时间锚**：`F02-C`（SHA-256: `{report['protocol_sha256'][:16]}...`）｜RFC 3161 TSA 回执：`{report['tsa_receipt_sha256'][:16]}...`｜外层一次性预算：**`M_C_outer = 1 / 1`（已烧毁）**｜内层冻结 `M_C = 5 / 5`｜MF 系列 `M = 71 / ARCHIVE_I05` 未触碰。  ",
        f"> **幸存者偏差提示**：{SURVIVOR_BIAS_DISCLOSURE}",
        "",
        f"## 一、最终外层裁决：`{report['overall_verdict']}`",
        "",
        f"- 外层区间：`2025-11-21T00:00:00.000Z` 至 `2026-12-23T00:00:00.000Z`（`{OUTER_DAYS}` 天，首个调仓周一 `2025-11-24T00:00:00.000Z`，冷启动 `10,000 USDT`，`strict_ex_ante`）。",
        f"- 优胜候选：`{report['winner_candidate_id']}`；门禁未过项：`{gv['failed_gates']}`。",
        "",
        "## 二、`C05` 外层核心指标（全账户净收益口径）",
        "",
        "| 档位 | 净年化 | 累计净收益 | 小时最大回撤 | 日均总换手 | 年化夏普 | PSR (vs 0% / vs 4%) | 交易笔数 | 触线 | 双账本误差 |",
        "|---|---:|---:|---:|---:|---:|---|---:|---:|---:|",
        f"| `1x` (10 bps) | {m1['net_annualized_return_pct']:.2f}% | {m1['total_return_pct']:.2f}% | {m1['max_drawdown_hourly_pct']:.2f}% | {m1['daily_avg_gross_turnover_pct']:.2f}% | {m1['sharpe_annualized']:.3f} | {psr1_0:.4f} / {psr1_4:.4f} | {m1['trade_count']} | {m1['margin_touch_count']} | {m1['double_ledger_max_rel_err']:.2e} |",
        f"| `2x` (20 bps) | {m2['net_annualized_return_pct']:.2f}% | {m2['total_return_pct']:.2f}% | {m2['max_drawdown_hourly_pct']:.2f}% | {m2['daily_avg_gross_turnover_pct']:.2f}% | {m2['sharpe_annualized']:.3f} | {psr2_0:.4f} / {psr2_4:.4f} | {m2['trade_count']} | {m2['margin_touch_count']} | {m2['double_ledger_max_rel_err']:.2e} |",
        f"| `3x` (30 bps) | {m3['net_annualized_return_pct']:.2f}% | {m3['total_return_pct']:.2f}% | {m3['max_drawdown_hourly_pct']:.2f}% | {m3['daily_avg_gross_turnover_pct']:.2f}% | {m3['sharpe_annualized']:.3f} | — | {m3['trade_count']} | {m3['margin_touch_count']} | {m3['double_ledger_max_rel_err']:.2e} |",
        "",
        "## 三、四项外层同期基准对比（`2025-11-21` 至 `2026-12-23`）",
        "",
        "| 基准 | 净年化 | 累计净收益 | 小时最大回撤 |",
        "|---|---:|---:|---:|",
    ]
    for bname, bdata in report["benchmarks"].items():
        lines.append(
            f"| `{bname}` | {bdata['net_annualized_return_pct']:.2f}% | "
            f"{bdata['total_return_pct']:.2f}% | {bdata['max_drawdown_hourly_pct']:.2f}% |"
        )
    lines.extend(
        [
            "",
            "## 四、幸存者偏差、压力测试与停牌诊断",
            "",
            f"- 幸存者压力：`Top1={c5['attribution_and_hhi']['top1_symbols']}`，`Drop-Top-1 (1x/2x)={d1_1x:.2f}% / {d1_2x:.2f}%`，`Drop-Top-3 (1x/2x)={d3_1x:.2f}% / {d3_2x:.2f}%`，`Drop-Top-5 (1x/2x)={d5_1x:.2f}% / {d5_2x:.2f}%`，`HHI={hhi:.4f}`",
            f"- 外层中点前缀零差（`2026-06-08T00:00:00Z`）：`1x passed={c5['prefix_zero_diff_1x']['passed']}`（max_diff=`{c5['prefix_zero_diff_1x']['max_abs_equity_diff']}`），`2x passed={c5['prefix_zero_diff_2x']['passed']}`（max_diff=`{c5['prefix_zero_diff_2x']['max_abs_equity_diff']}`）",
            f"- 延迟敏感性（1x 净年化）：{', '.join(delay_parts)}",
            f"- 分钟成交额容量压力（1x 净年化）：{', '.join(cap_parts)}",
            f"- 事前异常小时敏感性（跳过前一时段异常 1x 净年化）：`{c5['anomaly_sensitivity_1x']['net_annualized_return_pct']:.2f}%`（跳过 {c5['anomaly_sensitivity_1x']['anomaly_skipped_trades']} 笔）",
            f"- 持续停牌（`>= 168h`）检查：触发标的=`{report['halt_diagnostics']['sustained_halt_symbols']}`，期末未复牌标的=`{report['halt_diagnostics']['unresumed_at_end_symbols']}`",
            "",
        ]
    )
    return "\n".join(lines)


def run_c_p4a(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
    rebuild_outer: bool = True,
) -> dict[str, Any]:
    """Execute the single pre-registered one-shot C-P4A outer batch for frozen C05."""
    proto_doc, proto_sha = load_signed_f02_c(project_root)

    tsa_path = project_root / TSA_RECEIPT_REL
    if not tsa_path.is_file() or tsa_path.stat().st_size == 0:
        raise FileNotFoundError(
            f"missing RFC 3161 TSA timestamp anchor before outer unseal: {tsa_path}"
        )
    tsa_bytes = tsa_path.read_bytes()
    if (
        len(tsa_bytes) < 64
        or tsa_bytes[0] != 0x30
        or bytes.fromhex(proto_sha) not in tsa_bytes
    ):
        raise ValueError(
            "invalid RFC 3161 TSA receipt or missing embedded F02-C.json SHA-256"
        )
    tsa_sha = _sha256_file(tsa_path)

    # Guard against accidental second outer run if ledger already burned
    ledger_path = project_root / OUTER_LEDGER_REL
    if ledger_path.is_file() and ledger_path.read_text(encoding="utf-8").strip():
        raise PermissionError(
            "M_C_outer=1/1 already consumed in outer_trials.jsonl; second outer run forbidden"
        )

    outer_meta = (
        build_outer_panel_and_slices(source_root=source_root, project_root=project_root)
        if rebuild_outer
        else {}
    )
    dataset = load_stitched_outer_dataset(
        project_root=project_root, warmup_days=OUTER_WARMUP_DAYS
    )

    sustained_halts = [
        sym
        for sym, st in outer_meta["symbol_stats"].items()
        if st["sustained_halt_triggered"]
    ]
    unresumed_halts = [
        sym
        for sym, st in outer_meta["symbol_stats"].items()
        if st["unresumed_sustained_halt_at_end"]
    ]

    # Run 4 required outer benchmarks starting strictly at outer_start (warmup_days=100)
    bm_ew17 = run_backtest(
        dataset,
        BenchmarkEqualWeight17(),
        BacktestConfig(
            cost_one_way_bps=10,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
        ),
    )
    bm_btc = run_backtest(
        dataset,
        BenchmarkBtcBuyAndHold(),
        BacktestConfig(
            cost_one_way_bps=10,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
        ),
    )
    bm_cash0 = _cash_benchmark_metrics(0.0, OUTER_DAYS)
    bm_cash4 = _cash_benchmark_metrics(0.04, OUTER_DAYS)
    benchmarks: dict[str, Any] = {
        "USDT_CASH_0PCT": bm_cash0,
        "USDT_CASH_4PCT": bm_cash4,
        "INVESTABLE_17SPOT_EQUAL_WEIGHT": metrics_from_result(bm_ew17),
        "BTC_SPOT_BUY_AND_HOLD": metrics_from_result(bm_btc),
    }

    # Execute frozen C05 weekly Monday UTC batch
    strategy = C05DualMomVol8DDThrottleWeekly()
    cost_metrics: dict[str, dict[str, Any]] = {}
    res_by_cost: dict[str, BacktestResult] = {}
    for tier, bps in COST_TIERS_ONE_WAY_BPS.items():
        cfg = BacktestConfig(
            cost_one_way_bps=bps,
            delay_minutes=0,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        )
        res = run_backtest(dataset, strategy, cfg)
        res_by_cost[tier] = res
        cost_metrics[tier] = metrics_from_result(res)

    r1 = res_by_cost["1x"]
    r2 = res_by_cost["2x"]

    p1 = verify_prefix_zero_diff(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
        OUTER_MIDPOINT_MS,
        r1,
    )
    p2 = verify_prefix_zero_diff(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=20,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
        OUTER_MIDPOINT_MS,
        r2,
    )

    attribution = compute_pnl_attribution_and_hhi(r1.symbol_pnl_dec)
    survivor_stress: dict[str, Any] = {}
    for k in DROP_TOP_KS:
        excl = frozenset(attribution[f"top{k}_symbols"])
        d_1x = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                excluded_symbols=excl,
                warmup_days=OUTER_WARMUP_DAYS,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        d_2x = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=20,
                excluded_symbols=excl,
                warmup_days=OUTER_WARMUP_DAYS,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        survivor_stress[f"drop_top_{k}"] = {
            "excluded_symbols": sorted(excl),
            "1x": metrics_from_result(d_1x),
            "2x": metrics_from_result(d_2x),
        }

    delay_1x: dict[str, Any] = {"0m": cost_metrics["1x"]}
    delay_2x: dict[str, Any] = {"0m": cost_metrics["2x"]}
    for dmin in DELAY_MINUTES:
        if dmin == 0:
            continue
        delay_1x[f"{dmin}m"] = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=10,
                    delay_minutes=dmin,
                    warmup_days=OUTER_WARMUP_DAYS,
                    run_float_shadow=False,
                    execution_causality_mode="strict_ex_ante",
                    rebalance_weekday_utc=0,
                ),
            )
        )
        delay_2x[f"{dmin}m"] = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=20,
                    delay_minutes=dmin,
                    warmup_days=OUTER_WARMUP_DAYS,
                    run_float_shadow=False,
                    execution_causality_mode="strict_ex_ante",
                    rebalance_weekday_utc=0,
                ),
            )
        )

    cap_1x: dict[str, Any] = {}
    for cpct in CAPACITY_PCTS:
        rcap = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                delay_minutes=0,
                capacity_pct=cpct,
                warmup_days=OUTER_WARMUP_DAYS,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        mcap = metrics_from_result(rcap)
        mcap["capacity_clipped_trades"] = rcap.capacity_clipped_trades
        cap_1x[f"{cpct}pct"] = mcap

    ranom = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            skip_anomaly_hours=True,
            warmup_days=OUTER_WARMUP_DAYS,
            run_float_shadow=False,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    manom = metrics_from_result(ranom)
    manom["anomaly_skipped_trades"] = ranom.anomaly_skipped_trades

    psr_block = {
        "1x_vs_0pct": compute_probabilistic_sharpe(
            r1.daily_returns, annual_hurdle_rate=0.0
        ),
        "2x_vs_0pct": compute_probabilistic_sharpe(
            r2.daily_returns, annual_hurdle_rate=0.0
        ),
        "1x_vs_4pct": compute_probabilistic_sharpe(
            r1.daily_returns, annual_hurdle_rate=0.04
        ),
        "2x_vs_4pct": compute_probabilistic_sharpe(
            r2.daily_returns, annual_hurdle_rate=0.04
        ),
    }

    gv = evaluate_cp4a_gates(
        metrics_1x=cost_metrics["1x"],
        metrics_2x=cost_metrics["2x"],
        cash4_total_return_pct=bm_cash4["total_return_pct"],
        drop_top1_1x=survivor_stress["drop_top_1"]["1x"],
        drop_top1_2x=survivor_stress["drop_top_1"]["2x"],
        prefix_1x=p1,
        prefix_2x=p2,
        unresumed_halt_veto_triggered=bool(unresumed_halts),
        unresumed_halt_conservative_passed=(not unresumed_halts),
    )
    overall_verdict, winner_id = derive_cp4a_verdict(gv)

    # Burn one-shot outer trial ledger (M_C_outer = 1/1)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_entry = {
        "outer_trial_id": 1,
        "M_C_outer_after": 1,
        "M_C_inner_frozen": 5,
        "project": "SPOT17-C",
        "stage": "C-P4A",
        "mode": MODE,
        "strict_access": STRICT_ACCESS,
        "disclaimer": DISCLAIMER,
        "candidate_id": "C05",
        "name": strategy.name,
        "protocol_sha256": proto_sha,
        "tsa_receipt_sha256": tsa_sha,
        "outer_panel_rows_sha256": outer_meta["outer_panel"]["rows_sha256"],
        "outer_slices_rows_sha256": outer_meta["outer_slices"]["rows_sha256"],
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
        "overall_verdict": overall_verdict,
        "winner_candidate_id": winner_id,
        "failed_gates": gv["failed_gates"],
    }
    ledger_path.write_text(
        json.dumps(ledger_entry, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    report: dict[str, Any] = {
        "schema": "SPOT17-C-P4A-OUTER-REPORT-v1.0",
        "disclaimer": DISCLAIMER,
        "mode": MODE,
        "project": "SPOT17-C",
        "stage": "C-P4A",
        "zone": "outer",
        "strict_access": STRICT_ACCESS,
        "execution_causality_mode": "strict_ex_ante",
        "rebalance_cadence": "WEEKLY_MONDAY_00_00_UTC",
        "rebalance_weekday_utc": 0,
        "protocol_status": proto_doc["status"],
        "protocol_sha256": proto_sha,
        "tsa_receipt_sha256": tsa_sha,
        "M_C_inner_frozen": 5,
        "M_C_outer": 1,
        "M_C_outer_budget_max": 1,
        "mf_series_status": "ARCHIVE_I05",
        "mf_series_M_untouched": 71,
        "survivor_bias_disclosure": SURVIVOR_BIAS_DISCLOSURE,
        "outer_window_utc": {
            "start_inclusive": "2025-11-21T00:00:00.000Z",
            "end_exclusive": "2026-12-23T00:00:00.000Z",
            "first_rebalance_utc": "2025-11-24T00:00:00.000Z",
            "eval_days": OUTER_DAYS,
            "warmup_days_from_inner": OUTER_WARMUP_DAYS,
        },
        "outer_data_meta": outer_meta,
        "halt_diagnostics": {
            "sustained_halt_threshold_hours": 168,
            "sustained_halt_symbols": sustained_halts,
            "unresumed_at_end_symbols": unresumed_halts,
        },
        "overall_verdict": overall_verdict,
        "winner_candidate_id": winner_id,
        "benchmarks": benchmarks,
        "candidate": {
            "candidate_id": "C05",
            "name": strategy.name,
            "cost_tiers": cost_metrics,
            "psr": psr_block,
            "attribution_and_hhi": attribution,
            "survivor_stress": survivor_stress,
            "delay_stress_1x": delay_1x,
            "delay_stress_2x": delay_2x,
            "capacity_stress_1x": cap_1x,
            "anomaly_sensitivity_1x": manom,
            "prefix_zero_diff_1x": p1,
            "prefix_zero_diff_2x": p2,
            "cash_4pct_spread_2x_pct": round(
                cost_metrics["2x"]["total_return_pct"] - bm_cash4["total_return_pct"],
                6,
            ),
            "gate_verdict": gv,
        },
    }

    ev_dir = project_root / "evidence" / "c_p4a"
    ev_dir.mkdir(parents=True, exist_ok=True)
    (ev_dir / "c_p4a_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    csv_path = ev_dir / "c_p4a_daily_returns.csv"
    r_cash4 = bm_cash4["daily_return_const"]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "day_utc",
                "C05_1x",
                "C05_2x",
                "BM_EW17_1x",
                "BM_BTC_BH_1x",
                "USDT_CASH_0PCT",
                "USDT_CASH_4PCT",
            ]
        )
        for idx, ts in enumerate(r1.daily_ts):
            writer.writerow(
                [
                    _ms_to_date_utc(ts),
                    f"{r1.daily_returns[idx]:.10f}",
                    f"{r2.daily_returns[idx]:.10f}",
                    f"{bm_ew17.daily_returns[idx]:.10f}",
                    f"{bm_btc.daily_returns[idx]:.10f}",
                    f"{0.0:.10f}",
                    f"{r_cash4:.10f}",
                ]
            )

    (ev_dir / "c_p4a_summary.md").write_text(
        _render_cp4a_summary_markdown(report), encoding="utf-8"
    )

    sums_lines = [
        f"{_sha256_file(project_root / rel)}  {rel}"
        for rel in sorted(EXPECTED_C_P4A_SHA256SUMS_FILES)
    ]
    (ev_dir / "SHA256SUMS.txt").write_text(
        "\n".join(sums_lines) + "\n", encoding="utf-8"
    )

    return report


def main() -> None:
    report = run_c_p4a()
    c5 = report["candidate"]
    print(
        json.dumps(
            {
                "stage": report["stage"],
                "M_C_outer": report["M_C_outer"],
                "overall_verdict": report["overall_verdict"],
                "winner_candidate_id": report["winner_candidate_id"],
                "C05_outer_1x_ann": c5["cost_tiers"]["1x"]["net_annualized_return_pct"],
                "C05_outer_2x_ann": c5["cost_tiers"]["2x"]["net_annualized_return_pct"],
                "C05_outer_1x_mdd": c5["cost_tiers"]["1x"]["max_drawdown_hourly_pct"],
                "C05_outer_2x_mdd": c5["cost_tiers"]["2x"]["max_drawdown_hourly_pct"],
                "C05_outer_drop_top1_1x": c5["survivor_stress"]["drop_top_1"]["1x"][
                    "net_annualized_return_pct"
                ],
                "C05_outer_drop_top1_2x": c5["survivor_stress"]["drop_top_1"]["2x"][
                    "net_annualized_return_pct"
                ],
                "C05_outer_gate": c5["gate_verdict"]["all_passed"],
                "C05_outer_failed": c5["gate_verdict"]["failed_gates"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
