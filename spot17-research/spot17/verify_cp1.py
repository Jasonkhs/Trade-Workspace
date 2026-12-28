"""Read-only independent verifier for C-P1 artifacts, ledger, double-ledger, and causality."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from .backtest import (
    BacktestConfig,
    load_panel_dataset,
    run_backtest,
    verify_prefix_zero_diff,
)
from .contract import DEFAULT_PROJECT_ROOT, DEFAULT_SOURCE_ROOT, DISCLAIMER, MODE
from .fence import activate_fence
from .metrics import (
    compute_deflated_sharpe_ratio,
    compute_pnl_attribution_and_hhi,
    evaluate_f01_c_gates,
    metrics_from_result,
)
from .panel import _sha256_file
from .protocol import (
    EVAL_DAYS,
    EXPECTED_C_P1_SHA256SUMS_FILES,
    MAX_M_C_BUDGET,
    PREFIX_CUTOFF_MS,
    REBALANCE_SLICES_REL,
    TRIALS_LEDGER_REL,
    load_signed_f01_c,
)
from .slices import compute_slices_rows_sha256
from .strategies import PREREGISTERED_STRATEGIES


def _resolve_within_root(project_root: Path, rel: str) -> Path:
    root_real = Path(os.path.realpath(project_root))
    target_real = Path(os.path.realpath(project_root / rel))
    try:
        target_real.relative_to(root_real)
    except ValueError as exc:
        raise ValueError(f"path escapes project_root: {rel}") from exc
    return target_real


def verify_c_p1(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> dict[str, Any]:
    """Verify all C-P1 hashes, ledger, causality, double-ledger, and gate verdicts (read-only)."""
    activate_fence(source_root=source_root, output_root=None, allow_writes=False)

    proto_doc, proto_sha = load_signed_f01_c(project_root)

    # 1. Verify exact 6-entry SHA256SUMS.txt
    sums_path = project_root / "evidence" / "c_p1" / "SHA256SUMS.txt"
    if not sums_path.is_file():
        raise FileNotFoundError(f"missing C-P1 SHA256SUMS.txt: {sums_path}")
    seen_files: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise ValueError(f"malformed SHA256SUMS line: {line}")
        digest, rel = parts
        if rel in seen_files:
            raise ValueError(f"duplicate SHA256SUMS entry: {rel}")
        target = _resolve_within_root(project_root, rel)
        actual = _sha256_file(target)
        if actual != digest:
            raise ValueError(
                f"SHA256 mismatch for {rel}: actual={actual} != expected={digest}"
            )
        seen_files[rel] = digest

    if set(seen_files) != EXPECTED_C_P1_SHA256SUMS_FILES:
        raise ValueError(
            f"C-P1 SHA256SUMS file set mismatch: {sorted(seen_files)} "
            f"!= {sorted(EXPECTED_C_P1_SHA256SUMS_FILES)}"
        )

    # 2. Verify rebalance_minute_slices.sqlite3 integrity and rows_sha256
    slice_path = project_root / REBALANCE_SLICES_REL
    sconn = sqlite3.connect(
        slice_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        ic = sconn.execute("PRAGMA integrity_check").fetchone()
        if not ic or ic[0] != "ok":
            raise ValueError(f"rebalance_slices integrity_check failed: {ic}")
        smeta = dict(sconn.execute("SELECT key, value FROM slice_meta").fetchall())
        row_count, rows_sha = compute_slices_rows_sha256(sconn)
        if row_count != int(smeta["row_count"]) or rows_sha != smeta["rows_sha256"]:
            raise ValueError("rebalance_slices meta mismatch against recomputed rows")
    finally:
        sconn.close()

    # 3. Verify report JSON metadata & trial ledger
    report_path = project_root / "evidence" / "c_p1" / "c_p1_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report["disclaimer"] != DISCLAIMER or report["mode"] != MODE:
        raise ValueError("report disclaimer/mode mismatch")
    if report["protocol_sha256"] != proto_sha:
        raise ValueError("report protocol_sha256 mismatch")
    if report["M_C"] != MAX_M_C_BUDGET:
        raise ValueError(f"report M_C mismatch: {report['M_C']} != {MAX_M_C_BUDGET}")
    if report["slices_meta"]["rows_sha256"] != rows_sha:
        raise ValueError("report slices rows_sha256 mismatch")

    ledger_path = project_root / TRIALS_LEDGER_REL
    ledger_entries = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(ledger_entries) != MAX_M_C_BUDGET:
        raise ValueError(f"trial ledger length mismatch: {len(ledger_entries)}")
    for idx, entry in enumerate(ledger_entries, start=1):
        if entry["trial_id"] != idx or entry["M_C_after"] != idx:
            raise ValueError(f"trial ledger numbering error at index {idx}")
        if entry["protocol_sha256"] != proto_sha:
            raise ValueError(f"trial ledger protocol_sha256 mismatch at {idx}")
        if entry["slices_rows_sha256"] != rows_sha:
            raise ValueError(f"trial ledger slices_rows_sha256 mismatch at {idx}")

    # 4. Independently re-run C01 & C02 (1x, 2x, prefix zero-diff, drop-top-1) and cross-check
    dataset = load_panel_dataset(project_root=project_root, load_slices=True)
    recomputed_1x_rets: dict[str, list[float]] = {}
    recomputed_2x_rets: dict[str, list[float]] = {}

    for strategy in PREREGISTERED_STRATEGIES:
        cid = strategy.strategy_id
        rep_c = report["candidates"][cid]

        r1 = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                execution_causality_mode="legacy_cp1_hour_flag",
            ),
        )
        r2 = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=20,
                execution_causality_mode="legacy_cp1_hour_flag",
            ),
        )
        m1 = metrics_from_result(r1)
        m2 = metrics_from_result(r2)
        recomputed_1x_rets[cid] = r1.daily_returns
        recomputed_2x_rets[cid] = r2.daily_returns

        if not m1["double_ledger_passed"] or not m2["double_ledger_passed"]:
            raise ValueError(f"double-ledger reconciliation failed for {cid}")
        if m1["margin_touch_count"] != 0 or m2["margin_touch_count"] != 0:
            raise ValueError(f"margin_touch_count != 0 for {cid}")

        for tier_key, actual_m in (("1x", m1), ("2x", m2)):
            rep_m = rep_c["cost_tiers"][tier_key]
            for fld in (
                "final_equity_usdt",
                "net_annualized_return_pct",
                "max_drawdown_hourly_pct",
                "daily_avg_gross_turnover_pct",
                "trade_count",
                "margin_touch_count",
            ):
                if actual_m[fld] != rep_m[fld]:
                    raise ValueError(
                        f"report mismatch for {cid}.{tier_key}.{fld}: "
                        f"actual={actual_m[fld]} != report={rep_m[fld]}"
                    )

        # Causal prefix zero-diff re-check
        pcheck = verify_prefix_zero_diff(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                execution_causality_mode="legacy_cp1_hour_flag",
            ),
            PREFIX_CUTOFF_MS,
            r1,
        )
        if not pcheck["passed"]:
            raise ValueError(f"prefix zero-diff failed for {cid}: {pcheck}")

        # Survivor-bias attribution & drop-top-1 re-check
        attr = compute_pnl_attribution_and_hhi(r1.symbol_pnl_dec)
        if (
            attr["positive_pnl_hhi"] != rep_c["attribution_and_hhi"]["positive_pnl_hhi"]
            or attr["top1_symbols"] != rep_c["attribution_and_hhi"]["top1_symbols"]
        ):
            raise ValueError(f"attribution/HHI mismatch for {cid}")
        top1_excl = frozenset(attr["top1_symbols"])
        d1_1x = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=10,
                    excluded_symbols=top1_excl,
                    run_float_shadow=False,
                    execution_causality_mode="legacy_cp1_hour_flag",
                ),
            )
        )
        d1_2x = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=20,
                    excluded_symbols=top1_excl,
                    run_float_shadow=False,
                    execution_causality_mode="legacy_cp1_hour_flag",
                ),
            )
        )
        if (
            d1_1x["net_annualized_return_pct"]
            != rep_c["survivor_stress"]["drop_top_1"]["1x"]["net_annualized_return_pct"]
            or d1_2x["net_annualized_return_pct"]
            != rep_c["survivor_stress"]["drop_top_1"]["2x"]["net_annualized_return_pct"]
        ):
            raise ValueError(f"drop_top_1 counterfactual mismatch for {cid}")

    # 5. Recompute DSR & verify gate verdicts + derived overall_verdict / winner
    dsr_1x = compute_deflated_sharpe_ratio(recomputed_1x_rets, annual_hurdle_rate=0.0)
    dsr_2x = compute_deflated_sharpe_ratio(recomputed_2x_rets, annual_hurdle_rate=0.0)
    passing_cids: list[str] = []
    for cid in ("C01", "C02"):
        rep_c = report["candidates"][cid]
        gv = evaluate_f01_c_gates(
            metrics_1x=rep_c["cost_tiers"]["1x"],
            metrics_2x=rep_c["cost_tiers"]["2x"],
            drop_top1_1x=rep_c["survivor_stress"]["drop_top_1"]["1x"],
            drop_top1_2x=rep_c["survivor_stress"]["drop_top_1"]["2x"],
            prefix_check=rep_c["prefix_zero_diff"],
            dsr_1x_entry=dsr_1x["results"].get(cid),
            dsr_2x_entry=dsr_2x["results"].get(cid),
        )
        if gv != rep_c["gate_verdict"]:
            raise ValueError(f"gate_verdict mismatch for {cid}")
        if gv["all_passed"]:
            passing_cids.append(cid)

    if passing_cids:
        passing_cids.sort(
            key=lambda c: (
                -report["candidates"][c]["cost_tiers"]["2x"][
                    "net_annualized_return_pct"
                ],
                c,
            )
        )
        expected_verdict = "PASS_CANDIDATE_FOUND"
        expected_winner: str | None = passing_cids[0]
    else:
        expected_verdict = "ARCHIVE_C_P1_NO_PASSING_CANDIDATE"
        expected_winner = None
    if (
        report["overall_verdict"] != expected_verdict
        or report["winner_candidate_id"] != expected_winner
    ):
        raise ValueError(
            f"overall verdict/winner mismatch: report=({report['overall_verdict']}, "
            f"{report['winner_candidate_id']}) != derived=({expected_verdict}, {expected_winner})"
        )

    # 6. Verify daily returns CSV row count and values match recomputed C01/C02
    csv_path = project_root / "evidence" / "c_p1" / "c_p1_daily_returns.csv"
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if len(rows) != EVAL_DAYS:
        raise ValueError(
            f"daily returns CSV length mismatch: {len(rows)} != {EVAL_DAYS}"
        )
    for idx, row in enumerate(rows):
        if abs(float(row["C01_1x"]) - recomputed_1x_rets["C01"][idx]) > 1e-9:
            raise ValueError(f"CSV C01_1x mismatch at row {idx}")
        if abs(float(row["C02_1x"]) - recomputed_1x_rets["C02"][idx]) > 1e-9:
            raise ValueError(f"CSV C02_1x mismatch at row {idx}")

    return {
        "status": "VERIFIED_C_P1",
        "protocol_sha256": proto_sha,
        "c_p1_sha256sums_sha256": _sha256_file(sums_path),
        "slices_rows_sha256": rows_sha,
        "M_C": MAX_M_C_BUDGET,
        "overall_verdict": report["overall_verdict"],
        "winner_candidate_id": report["winner_candidate_id"],
        "c_p0_panel_rows_sha256": proto_doc["c_p0_panel_rows_sha256"],
    }


def main() -> None:
    res = verify_c_p1()
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
