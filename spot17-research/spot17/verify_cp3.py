"""Full-dictionary read-only verifier for C-P3 (strict_ex_ante weekly C05, N=5 DSR, derived verdict)."""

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
from .slices import compute_slices_rows_sha256
from .strategies import CP3_PREREGISTERED_STRATEGIES


def _resolve_within_root(project_root: Path, rel: str) -> Path:
    root_real = Path(os.path.realpath(project_root))
    target_real = Path(os.path.realpath(project_root / rel))
    try:
        target_real.relative_to(root_real)
    except ValueError as exc:
        raise ValueError(f"path escapes project_root: {rel}") from exc
    return target_real


def derive_cp3_verdict(
    candidates: dict[str, dict[str, Any]],
) -> tuple[str, str | None]:
    """Independently derive overall_verdict and winner_candidate_id from C-P3 gates."""
    passing = [
        cid
        for cid, payload in candidates.items()
        if payload["gate_verdict"]["all_passed"]
    ]
    if not passing:
        return "ARCHIVE_C_P3_NO_PASSING_CANDIDATE", None
    passing.sort(
        key=lambda c: (
            -candidates[c]["cost_tiers"]["2x"]["net_annualized_return_pct"],
            c,
        )
    )
    return "PASS_CANDIDATE_FOUND", passing[0]


def verify_c_p3(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> dict[str, Any]:
    """Independently verify all C-P3 artifacts, full Drop-Top dicts, cumulative N=5 DSR, and verdict."""
    activate_fence(source_root=source_root, output_root=None, allow_writes=False)

    proto_doc, proto_sha = load_signed_f01_c_v3(project_root)

    # 1. Exact 6-entry SHA256SUMS.txt
    sums_path = project_root / "evidence" / "c_p3" / "SHA256SUMS.txt"
    if not sums_path.is_file():
        raise FileNotFoundError(f"missing C-P3 SHA256SUMS.txt: {sums_path}")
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

    if set(seen_files) != EXPECTED_C_P3_SHA256SUMS_FILES:
        raise ValueError(
            f"C-P3 SHA256SUMS file set mismatch: {sorted(seen_files)} "
            f"!= {sorted(EXPECTED_C_P3_SHA256SUMS_FILES)}"
        )

    # 2. Verify rebalance_minute_slices.sqlite3 integrity & rows_sha256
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

    # 3. Verify report metadata & byte-prefix chained cumulative trial ledger (M_C = 1..5)
    report = json.loads(
        (project_root / "evidence" / "c_p3" / "c_p3_report.json").read_text(
            encoding="utf-8"
        )
    )
    if report["disclaimer"] != DISCLAIMER or report["mode"] != MODE:
        raise ValueError("report disclaimer/mode mismatch")
    if report["execution_causality_mode"] != "strict_ex_ante":
        raise ValueError("report execution_causality_mode must be strict_ex_ante")
    if report["rebalance_weekday_utc"] != 0:
        raise ValueError("report rebalance_weekday_utc must be 0")
    if report["protocol_sha256"] != proto_sha:
        raise ValueError("report protocol_sha256 mismatch")
    if report["M_C"] != MAX_M_C_V3_BUDGET:
        raise ValueError(f"report M_C mismatch: {report['M_C']} != {MAX_M_C_V3_BUDGET}")
    if report["slices_meta"]["rows_sha256"] != rows_sha:
        raise ValueError("report slices rows_sha256 mismatch")

    pred_ledger_path = project_root / TRIALS_V2_LEDGER_REL
    pred_ledger_sha = _sha256_file(pred_ledger_path)
    pred_bytes = pred_ledger_path.read_bytes()
    v3_bytes = (project_root / TRIALS_V3_LEDGER_REL).read_bytes()
    if not v3_bytes.startswith(pred_bytes):
        raise ValueError(
            "trials_v3.jsonl does not start with verbatim trials_v2.jsonl bytes"
        )
    v3_lines = [line for line in v3_bytes.decode("utf-8").splitlines() if line.strip()]
    if len(v3_lines) != MAX_M_C_V3_BUDGET:
        raise ValueError(f"trials_v3 ledger length mismatch: {len(v3_lines)}")
    entry5 = json.loads(v3_lines[4])
    if entry5["trial_id"] != 5 or entry5["M_C_after"] != 5:
        raise ValueError("trials_v3 line 5 numbering mismatch")
    if entry5["protocol_sha256"] != proto_sha:
        raise ValueError("trials_v3 line 5 protocol_sha256 mismatch")
    if entry5["predecessor_ledger_sha256"] != pred_ledger_sha:
        raise ValueError("trials_v3 line 5 predecessor_ledger_sha256 mismatch")
    if entry5["execution_causality_mode"] != "strict_ex_ante":
        raise ValueError("trials_v3 line 5 execution_causality_mode mismatch")

    # 4. Load archived C01..C04 daily returns and independently re-run C05
    recomputed_1x: dict[str, list[float]] = {"C01": [], "C02": [], "C03": [], "C04": []}
    recomputed_2x: dict[str, list[float]] = {"C01": [], "C02": [], "C03": [], "C04": []}
    with (project_root / "evidence" / "c_p1" / "c_p1_daily_returns.csv").open(
        "r", encoding="utf-8", newline=""
    ) as fh:
        for row in csv.DictReader(fh):
            recomputed_1x["C01"].append(float(row["C01_1x"]))
            recomputed_1x["C02"].append(float(row["C02_1x"]))
            recomputed_2x["C01"].append(float(row["C01_2x"]))
            recomputed_2x["C02"].append(float(row["C02_2x"]))
    with (project_root / "evidence" / "c_p2" / "c_p2_daily_returns.csv").open(
        "r", encoding="utf-8", newline=""
    ) as fh:
        for row in csv.DictReader(fh):
            recomputed_1x["C03"].append(float(row["C03_1x"]))
            recomputed_1x["C04"].append(float(row["C04_1x"]))
            recomputed_2x["C03"].append(float(row["C03_2x"]))
            recomputed_2x["C04"].append(float(row["C04_2x"]))

    dataset = load_panel_dataset(project_root=project_root, load_slices=True)
    strategy = CP3_PREREGISTERED_STRATEGIES[0]
    cid = strategy.strategy_id
    rep_c = report["candidates"][cid]

    r1 = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    r2 = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=20,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    m1 = metrics_from_result(r1)
    m2 = metrics_from_result(r2)
    recomputed_1x[cid] = r1.daily_returns
    recomputed_2x[cid] = r2.daily_returns

    if not m1["double_ledger_passed"] or not m2["double_ledger_passed"]:
        raise ValueError(f"double-ledger reconciliation failed for {cid}")
    if m1["margin_touch_count"] != 0 or m2["margin_touch_count"] != 0:
        raise ValueError(f"margin_touch_count != 0 for {cid}")
    if m1 != rep_c["cost_tiers"]["1x"] or m2 != rep_c["cost_tiers"]["2x"]:
        raise ValueError(f"full 1x/2x metrics dict mismatch for {cid}")

    pcheck = verify_prefix_zero_diff(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
        PREFIX_CUTOFF_MS,
        r1,
    )
    if not pcheck["passed"] or pcheck != rep_c["prefix_zero_diff"]:
        raise ValueError(f"prefix zero-diff mismatch for {cid}: {pcheck}")

    attr = compute_pnl_attribution_and_hhi(r1.symbol_pnl_dec)
    if attr != rep_c["attribution_and_hhi"]:
        raise ValueError(f"attribution_and_hhi mismatch for {cid}")

    # Full 23-field dictionary verification for ALL Drop-Top-1/3/5 × 1x/2x scenarios
    for k in DROP_TOP_KS:
        excl = frozenset(attr[f"top{k}_symbols"])
        dk_1x = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=10,
                    excluded_symbols=excl,
                    run_float_shadow=False,
                    execution_causality_mode="strict_ex_ante",
                    rebalance_weekday_utc=0,
                ),
            )
        )
        dk_2x = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=20,
                    excluded_symbols=excl,
                    run_float_shadow=False,
                    execution_causality_mode="strict_ex_ante",
                    rebalance_weekday_utc=0,
                ),
            )
        )
        rep_dk = rep_c["survivor_stress"][f"drop_top_{k}"]
        if sorted(excl) != rep_dk["excluded_symbols"]:
            raise ValueError(f"drop_top_{k} excluded_symbols mismatch for {cid}")
        if dk_1x != rep_dk["1x"] or dk_2x != rep_dk["2x"]:
            raise ValueError(f"drop_top_{k} full metrics dictionary mismatch for {cid}")

    # 5. Recompute cumulative N=5 DSR, gate verdict, and derived overall_verdict / winner
    dsr_n5_1x = compute_deflated_sharpe_ratio(recomputed_1x, annual_hurdle_rate=0.0)
    dsr_n5_2x = compute_deflated_sharpe_ratio(recomputed_2x, annual_hurdle_rate=0.0)
    if (
        dsr_n5_1x != report["dsr_cumulative_n5"]["1x_vs_0pct"]
        or dsr_n5_2x != report["dsr_cumulative_n5"]["2x_vs_0pct"]
    ):
        raise ValueError("cumulative N=5 DSR block mismatch against report")

    gv = evaluate_f01_c_gates(
        metrics_1x=rep_c["cost_tiers"]["1x"],
        metrics_2x=rep_c["cost_tiers"]["2x"],
        drop_top1_1x=rep_c["survivor_stress"]["drop_top_1"]["1x"],
        drop_top1_2x=rep_c["survivor_stress"]["drop_top_1"]["2x"],
        prefix_check=rep_c["prefix_zero_diff"],
        dsr_1x_entry=dsr_n5_1x["results"].get(cid),
        dsr_2x_entry=dsr_n5_2x["results"].get(cid),
    )
    if gv != rep_c["gate_verdict"]:
        raise ValueError(f"gate_verdict mismatch for {cid}")

    derived_verdict, derived_winner = derive_cp3_verdict(report["candidates"])
    if (
        report["overall_verdict"] != derived_verdict
        or report["winner_candidate_id"] != derived_winner
    ):
        raise ValueError(
            f"overall verdict/winner mismatch: report=({report['overall_verdict']}, "
            f"{report['winner_candidate_id']}) != derived=({derived_verdict}, {derived_winner})"
        )

    # 6. Verify C-P3 daily returns CSV matches recomputed C05
    csv_path = project_root / "evidence" / "c_p3" / "c_p3_daily_returns.csv"
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if len(rows) != EVAL_DAYS:
        raise ValueError(
            f"C-P3 daily returns CSV length mismatch: {len(rows)} != {EVAL_DAYS}"
        )
    for idx, row in enumerate(rows):
        if abs(float(row["C05_1x"]) - recomputed_1x["C05"][idx]) > 1e-9:
            raise ValueError(f"CSV C05_1x mismatch at row {idx}")
        if abs(float(row["C05_2x"]) - recomputed_2x["C05"][idx]) > 1e-9:
            raise ValueError(f"CSV C05_2x mismatch at row {idx}")

    return {
        "status": "VERIFIED_C_P3",
        "execution_causality_mode": "strict_ex_ante",
        "rebalance_weekday_utc": 0,
        "protocol_sha256": proto_sha,
        "c_p3_sha256sums_sha256": _sha256_file(sums_path),
        "slices_rows_sha256": rows_sha,
        "M_C": MAX_M_C_V3_BUDGET,
        "overall_verdict": derived_verdict,
        "winner_candidate_id": derived_winner,
        "c_p0_panel_rows_sha256": proto_doc["c_p0_panel_rows_sha256"],
    }


def main() -> None:
    res = verify_c_p3()
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
