"""Standalone read-only C-P4A audit verifier (preserves TSA-anchored verify_cp4a.py untouched)."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

from .backtest import BacktestConfig, run_backtest, verify_prefix_zero_diff
from .contract import DEFAULT_PROJECT_ROOT, DISCLAIMER, MODE
from .metrics import compute_pnl_attribution_and_hhi, metrics_from_result
from .outer_panel import (
    OUTER_DAYS,
    OUTER_MIDPOINT_MS,
    OUTER_PANEL_REL,
    OUTER_SLICES_REL,
    OUTER_WARMUP_DAYS,
    compute_outer_panel_rows_sha256,
    compute_outer_slices_rows_sha256,
    load_stitched_outer_dataset,
)
from .panel import _sha256_file
from .protocol import DROP_TOP_KS
from .run_cp4a import (
    EXPECTED_C_P4A_SHA256SUMS_FILES,
    OUTER_LEDGER_REL,
    TSA_RECEIPT_REL,
    _cash_benchmark_metrics,
    compute_probabilistic_sharpe,
    derive_cp4a_verdict,
    evaluate_cp4a_gates,
    load_signed_f02_c,
)
from .strategies import (
    BenchmarkBtcBuyAndHold,
    BenchmarkEqualWeight17,
    C05DualMomVol8DDThrottleWeekly,
)

_FORBIDDEN_AUDIT_TOKENS: tuple[str, ...] = (
    "buffer",
    "forward",
    "sealed",
    "custody",
    "okx_v5.0",
    "okx-v5-multifactor",
)
_AUDIT_FENCE_INSTALLED = False


def _install_cp4a_readonly_audit_fence() -> None:
    """Block writes and forbidden zones (buffer/forward/sealed/custody/okx_v5) without mutating C-P0 fence."""
    global _AUDIT_FENCE_INSTALLED
    if _AUDIT_FENCE_INSTALLED:
        return

    def _hook(event: str, args: tuple[Any, ...]) -> None:
        if event == "open":
            path, mode, flags = args
            if isinstance(path, (str, bytes, os.PathLike)):
                raw = os.fsdecode(path).replace("\\", "/").lower()
                for tok in _FORBIDDEN_AUDIT_TOKENS:
                    if tok in raw:
                        raise PermissionError(
                            f"cp4a audit fence blocked forbidden token '{tok}': {raw}"
                        )
                if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                    isinstance(flags, int)
                    and bool(
                        flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
                    )
                ):
                    raise PermissionError(f"cp4a audit fence blocked write: {raw}")
        elif event == "sqlite3.connect":
            db = args[0]
            if isinstance(db, (str, bytes, os.PathLike)):
                raw = os.fsdecode(db).replace("\\", "/").lower()
                for tok in _FORBIDDEN_AUDIT_TOKENS:
                    if tok in raw:
                        raise PermissionError(
                            f"cp4a audit fence blocked sqlite token '{tok}': {raw}"
                        )
                if "mode=ro" not in raw:
                    raise PermissionError(f"cp4a audit fence requires mode=ro: {raw}")

    sys.addaudithook(_hook)
    _AUDIT_FENCE_INSTALLED = True


def _resolve_within_root(project_root: Path, rel: str) -> Path:
    root_real = Path(os.path.realpath(project_root))
    target_real = Path(os.path.realpath(project_root / rel))
    try:
        target_real.relative_to(root_real)
    except ValueError as exc:
        raise ValueError(f"path escapes project_root: {rel}") from exc
    return target_real


def audit_c_p4a(*, project_root: Path = DEFAULT_PROJECT_ROOT) -> dict[str, Any]:
    """Independently verify all C-P4A hashes, TSA receipt, ledger, C05 matrices, PSR, and verdict."""
    _install_cp4a_readonly_audit_fence()

    proto_doc, proto_sha = load_signed_f02_c(project_root)

    sums_path = project_root / "evidence" / "c_p4a" / "SHA256SUMS.txt"
    if not sums_path.is_file():
        raise FileNotFoundError(f"missing C-P4A SHA256SUMS.txt: {sums_path}")
    seen: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, rel = line.split("  ", 1)
        if rel in seen:
            raise ValueError(f"duplicate SHA256SUMS entry: {rel}")
        target = _resolve_within_root(project_root, rel)
        actual = _sha256_file(target)
        if actual != digest:
            raise ValueError(f"SHA256 mismatch for {rel}: {actual} != {digest}")
        seen[rel] = digest
    if set(seen) != EXPECTED_C_P4A_SHA256SUMS_FILES:
        raise ValueError(f"C-P4A SHA256SUMS file set mismatch: {sorted(seen)}")

    tsa_path = project_root / TSA_RECEIPT_REL
    tsa_bytes = tsa_path.read_bytes()
    if len(tsa_bytes) < 64 or tsa_bytes[0] != 0x30:
        raise ValueError("invalid DER RFC 3161 TSA receipt format")
    if b"\x30\x03\x02\x01\x00" not in tsa_bytes[:16]:
        raise ValueError("RFC 3161 TSA receipt PKIStatus is not granted (0)")
    if bytes.fromhex(proto_sha) not in tsa_bytes:
        raise ValueError("RFC 3161 TSA receipt does not embed F02-C.json SHA-256")
    tsa_sha = _sha256_file(tsa_path)

    pconn = sqlite3.connect(
        (project_root / OUTER_PANEL_REL).resolve().as_uri() + "?mode=ro&immutable=1",
        uri=True,
    )
    try:
        if pconn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("outer panel sqlite integrity_check failed")
        pmeta = dict(pconn.execute("SELECT key, value FROM panel_meta").fetchall())
        p_count, p_rows_sha = compute_outer_panel_rows_sha256(pconn)
        if p_count != int(pmeta["row_count"]) or p_rows_sha != pmeta["rows_sha256"]:
            raise ValueError("outer panel meta mismatch against recomputed rows")
    finally:
        pconn.close()

    sconn = sqlite3.connect(
        (project_root / OUTER_SLICES_REL).resolve().as_uri() + "?mode=ro&immutable=1",
        uri=True,
    )
    try:
        if sconn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("outer slices sqlite integrity_check failed")
        smeta = dict(sconn.execute("SELECT key, value FROM slice_meta").fetchall())
        s_count, s_rows_sha = compute_outer_slices_rows_sha256(sconn)
        if s_count != int(smeta["row_count"]) or s_rows_sha != smeta["rows_sha256"]:
            raise ValueError("outer slices meta mismatch against recomputed rows")
    finally:
        sconn.close()

    report = json.loads(
        (project_root / "evidence" / "c_p4a" / "c_p4a_report.json").read_text(
            encoding="utf-8"
        )
    )
    if report["disclaimer"] != DISCLAIMER or report["mode"] != MODE:
        raise ValueError("report disclaimer/mode mismatch")
    if (
        report["protocol_sha256"] != proto_sha
        or report["tsa_receipt_sha256"] != tsa_sha
    ):
        raise ValueError("report protocol or TSA sha256 mismatch")
    if report["M_C_outer"] != 1 or report["M_C_outer_budget_max"] != 1:
        raise ValueError("report M_C_outer mismatch")

    ledger_lines = [
        line
        for line in (project_root / OUTER_LEDGER_REL)
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    if len(ledger_lines) != 1:
        raise ValueError(
            f"outer_trials.jsonl must have 1 line, got {len(ledger_lines)}"
        )
    lentry = json.loads(ledger_lines[0])
    if (
        lentry["outer_trial_id"] != 1
        or lentry["M_C_outer_after"] != 1
        or lentry["protocol_sha256"] != proto_sha
        or lentry["tsa_receipt_sha256"] != tsa_sha
        or lentry["outer_panel_rows_sha256"] != p_rows_sha
        or lentry["outer_slices_rows_sha256"] != s_rows_sha
    ):
        raise ValueError("outer_trials.jsonl binding mismatch")

    dataset = load_stitched_outer_dataset(
        project_root=project_root, warmup_days=OUTER_WARMUP_DAYS
    )
    strategy = C05DualMomVol8DDThrottleWeekly()
    rep_c = report["candidate"]

    r1 = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    r2 = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=20,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    r3 = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=30,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    m1, m2, m3 = (
        metrics_from_result(r1),
        metrics_from_result(r2),
        metrics_from_result(r3),
    )
    if (
        m1 != rep_c["cost_tiers"]["1x"]
        or m2 != rep_c["cost_tiers"]["2x"]
        or m3 != rep_c["cost_tiers"]["3x"]
    ):
        raise ValueError("C05 outer 1x/2x/3x full metrics dictionary mismatch")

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
    if (
        not p1["passed"]
        or not p2["passed"]
        or p1 != rep_c["prefix_zero_diff_1x"]
        or p2 != rep_c["prefix_zero_diff_2x"]
    ):
        raise ValueError("outer prefix zero-diff mismatch")

    attr = compute_pnl_attribution_and_hhi(r1.symbol_pnl_dec)
    if attr != rep_c["attribution_and_hhi"]:
        raise ValueError("outer attribution_and_hhi mismatch")

    for k in DROP_TOP_KS:
        excl = frozenset(attr[f"top{k}_symbols"])
        dk1 = metrics_from_result(
            run_backtest(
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
        )
        dk2 = metrics_from_result(
            run_backtest(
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
        )
        rep_dk = rep_c["survivor_stress"][f"drop_top_{k}"]
        if sorted(excl) != rep_dk["excluded_symbols"]:
            raise ValueError(f"outer drop_top_{k} excluded_symbols mismatch")
        if dk1 != rep_dk["1x"] or dk2 != rep_dk["2x"]:
            raise ValueError(f"outer drop_top_{k} full metrics dictionary mismatch")

    bm_ew17 = metrics_from_result(
        run_backtest(
            dataset,
            BenchmarkEqualWeight17(),
            BacktestConfig(
                cost_one_way_bps=10,
                warmup_days=OUTER_WARMUP_DAYS,
                execution_causality_mode="strict_ex_ante",
            ),
        )
    )
    bm_btc = metrics_from_result(
        run_backtest(
            dataset,
            BenchmarkBtcBuyAndHold(),
            BacktestConfig(
                cost_one_way_bps=10,
                warmup_days=OUTER_WARMUP_DAYS,
                execution_causality_mode="strict_ex_ante",
            ),
        )
    )
    bm_cash4 = _cash_benchmark_metrics(0.04, OUTER_DAYS)
    if (
        bm_ew17 != report["benchmarks"]["INVESTABLE_17SPOT_EQUAL_WEIGHT"]
        or bm_btc != report["benchmarks"]["BTC_SPOT_BUY_AND_HOLD"]
    ):
        raise ValueError("outer benchmark metrics mismatch")

    for key, rets, hurdle in (
        ("1x_vs_0pct", r1.daily_returns, 0.0),
        ("2x_vs_0pct", r2.daily_returns, 0.0),
        ("1x_vs_4pct", r1.daily_returns, 0.04),
        ("2x_vs_4pct", r2.daily_returns, 0.04),
    ):
        if (
            compute_probabilistic_sharpe(rets, annual_hurdle_rate=hurdle)
            != rep_c["psr"][key]
        ):
            raise ValueError(f"outer PSR mismatch for {key}")

    unresumed = report["halt_diagnostics"]["unresumed_at_end_symbols"]
    gv = evaluate_cp4a_gates(
        metrics_1x=m1,
        metrics_2x=m2,
        cash4_total_return_pct=bm_cash4["total_return_pct"],
        drop_top1_1x=rep_c["survivor_stress"]["drop_top_1"]["1x"],
        drop_top1_2x=rep_c["survivor_stress"]["drop_top_1"]["2x"],
        prefix_1x=p1,
        prefix_2x=p2,
        unresumed_halt_veto_triggered=bool(unresumed),
        unresumed_halt_conservative_passed=(not unresumed),
    )
    derived_verdict, derived_winner = derive_cp4a_verdict(gv)
    if (
        gv != rep_c["gate_verdict"]
        or report["overall_verdict"] != derived_verdict
        or report["winner_candidate_id"] != derived_winner
    ):
        raise ValueError("outer gate_verdict or derived overall_verdict mismatch")

    with (project_root / "evidence" / "c_p4a" / "c_p4a_daily_returns.csv").open(
        "r", encoding="utf-8", newline=""
    ) as fh:
        rows = list(csv.DictReader(fh))
    if len(rows) != OUTER_DAYS:
        raise ValueError(f"outer CSV length mismatch: {len(rows)} != {OUTER_DAYS}")
    for idx, row in enumerate(rows):
        if abs(float(row["C05_1x"]) - r1.daily_returns[idx]) > 1e-9:
            raise ValueError(f"outer CSV C05_1x mismatch at row {idx}")
        if abs(float(row["C05_2x"]) - r2.daily_returns[idx]) > 1e-9:
            raise ValueError(f"outer CSV C05_2x mismatch at row {idx}")

    return {
        "status": "VERIFIED_C_P4A",
        "zone": "outer",
        "execution_causality_mode": "strict_ex_ante",
        "protocol_sha256": proto_sha,
        "tsa_receipt_sha256": tsa_sha,
        "c_p4a_sha256sums_sha256": _sha256_file(sums_path),
        "outer_panel_rows_sha256": p_rows_sha,
        "outer_slices_rows_sha256": s_rows_sha,
        "M_C_outer": 1,
        "overall_verdict": derived_verdict,
        "winner_candidate_id": derived_winner,
        "frozen_strategies_sha256": proto_doc["frozen_inner_winner_binding"][
            "strategies_py_sha256"
        ],
    }


def main() -> None:
    print(json.dumps(audit_c_p4a(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
