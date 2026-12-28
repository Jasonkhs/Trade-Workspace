"""Read-only verification for the C-P0 17-crypto-spot hourly panel and contract."""

from __future__ import annotations

import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

from .contract import (
    DEFAULT_PROJECT_ROOT,
    DEFAULT_SOURCE_ROOT,
    DISCLAIMER,
    EXPECTED_ABOVE_HIGH,
    EXPECTED_ALL_ZERO_VOL_HOURS,
    EXPECTED_ANOMALY_HOURS,
    EXPECTED_BELOW_LOW,
    EXPECTED_CLEAN_MINUTES,
    EXPECTED_COMPLETE_HOURS,
    EXPECTED_INCOMPLETE_HOURS,
    EXPECTED_PANEL_COLUMNS,
    EXPECTED_SHA256SUMS_FILES,
    EXPECTED_TOTAL_ANOMALIES,
    EXPECTED_TOTAL_BYTES,
    EXPECTED_TOTAL_FILES,
    EXPECTED_TOTAL_MINUTES,
    EXPECTED_TOTAL_ZERO_VOL,
    EXPECTED_TRACE_MATCHED_CHANGED,
    EXPECTED_TRACE_MISMATCH_DIFF,
    EXPECTED_UNLISTED_HOURS,
    FROZEN_SPOT_IDS,
    FROZEN_SPOT_MAP,
    GRID_CELLS,
    GRID_HOURS,
    HOUR_MS,
    INNER_START_MS,
)
from .fence import activate_fence
from .panel import _canonical_row_line, _sha256_file, verify_upstream_anchors

FORBIDDEN_COLUMN_SUBSTRINGS = (
    "return",
    "ret_",
    "pnl",
    "sharpe",
    "alpha",
    "signal",
    "weight",
    "position",
    "nav",
)

EXPECTED_PANEL_META_SCHEMA: tuple[tuple[str, str, int, int], ...] = (
    ("key", "TEXT", 1, 1),
    ("value", "TEXT", 1, 0),
)

EXPECTED_HOURLY_PANEL_SCHEMA: tuple[tuple[str, str, int, int], ...] = (
    ("inst_id", "TEXT", 1, 1),
    ("hour_ts", "INTEGER", 1, 2),
    ("hour_utc", "TEXT", 1, 0),
    ("status", "TEXT", 1, 0),
    ("bar_count", "INTEGER", 1, 0),
    ("open", "TEXT", 0, 0),
    ("high", "TEXT", 0, 0),
    ("low", "TEXT", 0, 0),
    ("close", "TEXT", 0, 0),
    ("vol", "TEXT", 0, 0),
    ("vol_ccy", "TEXT", 0, 0),
    ("vol_quote", "TEXT", 0, 0),
    ("zero_vol_minutes", "INTEGER", 1, 0),
    ("all_zero_vol", "INTEGER", 1, 0),
    ("anomaly_minutes", "INTEGER", 1, 0),
    ("below_low_minutes", "INTEGER", 1, 0),
    ("above_high_minutes", "INTEGER", 1, 0),
    ("has_anomaly", "INTEGER", 1, 0),
    ("trace_flag", "TEXT", 1, 0),
    ("strict_access", "INTEGER", 1, 0),
)

EXPECTED_INCOMPLETE_KEY = ("SUI-USDT", "2023-05-03T12:00:00.000Z", 50)

SHARED_SYMBOL_INT_FIELDS: tuple[str, ...] = (
    "observed_minutes",
    "zero_volume_minutes",
    "anomaly_minutes",
    "below_low_minutes",
    "above_high_minutes",
    "clean_minutes",
    "complete_hours",
    "incomplete_hours",
    "unlisted_hours",
    "all_zero_vol_hours",
    "anomaly_hours",
    "input_bytes",
)

SHARED_SYMBOL_STR_FIELDS: tuple[str, ...] = (
    "first_minute_utc",
    "last_minute_utc",
    "panel_rows_sha256",
)


def _resolve_within_root(project_root: Path, rel: str) -> Path:
    root_real = Path(os.path.realpath(project_root))
    target_real = Path(os.path.realpath(project_root / rel))
    try:
        target_real.relative_to(root_real)
    except ValueError as exc:
        raise ValueError(f"path escapes project_root: {rel}") from exc
    return target_real


def verify_c_p0(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
    check_upstream: bool = True,
) -> dict[str, object]:
    """Verify all C-P0 artifacts strictly read-only."""
    activate_fence(
        source_root=source_root,
        output_root=None,
        allow_writes=False,
    )

    if check_upstream:
        verify_upstream_anchors(source_root)

    evidence_dir = project_root / "evidence/c_p0"
    manifest_path = evidence_dir / "panel_manifest.json"
    sha_path = evidence_dir / "SHA256SUMS.txt"
    summary_path = evidence_dir / "panel_summary.csv"
    if not manifest_path.is_file() or not sha_path.is_file():
        raise FileNotFoundError("C-P0 manifest or SHA256SUMS.txt missing")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest["trials_M_C"] != 0
        or manifest["returns_or_signals_computed"] is not False
    ):
        raise ValueError("C-P0 manifest violated zero-M / zero-return boundary")

    # Verify SHA256SUMS.txt entries: exact 3 files, no extras/duplicates/escapes
    recorded: dict[str, str] = {}
    for line in sha_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if "  " not in line:
            raise ValueError(f"malformed SHA256SUMS line: {line}")
        digest, rel = line.split("  ", 1)
        if rel in recorded:
            raise ValueError(f"duplicate SHA256SUMS entry: {rel}")
        if rel not in EXPECTED_SHA256SUMS_FILES:
            raise ValueError(f"unexpected SHA256SUMS entry: {rel}")
        target = _resolve_within_root(project_root, rel)
        if not target.is_file():
            raise FileNotFoundError(f"missing artifact in SHA256SUMS: {rel}")
        actual = _sha256_file(target)
        if actual != digest:
            raise ValueError(f"SHA256 mismatch for {rel}: {actual} != {digest}")
        recorded[rel] = actual

    if set(recorded) != EXPECTED_SHA256SUMS_FILES:
        missing = sorted(EXPECTED_SHA256SUMS_FILES - set(recorded))
        raise ValueError(f"missing required SHA256SUMS entries: {missing}")

    db_rel = "data/c_p0/hourly_panel.sqlite3"
    csv_rel = "evidence/c_p0/panel_summary.csv"
    db_info = manifest["outputs"]["hourly_panel_sqlite"]
    csv_info = manifest["outputs"]["panel_summary_csv"]
    if recorded[db_rel] != db_info["sha256"]:
        raise ValueError("manifest sqlite sha256 mismatch")
    if recorded[csv_rel] != csv_info["sha256"]:
        raise ValueError("manifest summary csv sha256 mismatch")

    db_path = _resolve_within_root(project_root, db_rel)
    uri = f"{db_path.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        hp_info = conn.execute("PRAGMA table_info(hourly_panel)").fetchall()
        cols_raw = [row[1] for row in hp_info]
        for col in cols_raw:
            lowered = col.lower()
            for bad in FORBIDDEN_COLUMN_SUBSTRINGS:
                if bad in lowered:
                    raise ValueError(f"forbidden return/signal column found: {col}")
        if tuple(cols_raw) != EXPECTED_PANEL_COLUMNS:
            raise ValueError(
                f"hourly_panel schema mismatch: {tuple(cols_raw)} != "
                f"{EXPECTED_PANEL_COLUMNS}"
            )
        hp_schema = tuple((row[1], row[2].upper(), row[3], row[5]) for row in hp_info)
        if hp_schema != EXPECTED_HOURLY_PANEL_SCHEMA:
            raise ValueError(
                f"hourly_panel column constraints mismatch: {hp_schema} != "
                f"{EXPECTED_HOURLY_PANEL_SCHEMA}"
            )

        pm_info = conn.execute("PRAGMA table_info(panel_meta)").fetchall()
        pm_schema = tuple((row[1], row[2].upper(), row[3], row[5]) for row in pm_info)
        if pm_schema != EXPECTED_PANEL_META_SCHEMA:
            raise ValueError(
                f"panel_meta schema/constraints mismatch: {pm_schema} != "
                f"{EXPECTED_PANEL_META_SCHEMA}"
            )

        meta = dict(conn.execute("SELECT key, value FROM panel_meta").fetchall())
        if meta.get("trials_M_C") != "0" or meta.get("strict_access") != "0":
            raise ValueError(f"invalid panel_meta flags: {meta}")

        order_case = (
            "CASE inst_id "
            + " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(FROZEN_SPOT_IDS))
            + " ELSE 999 END"
        )
        cur = conn.execute(f"SELECT * FROM hourly_panel ORDER BY {order_case}, hour_ts")
        hasher = sha256()
        total = 0
        complete = 0
        incomplete = 0
        unlisted = 0
        all_zero_vol = 0
        anom_hours = 0
        trace_mismatch = 0
        trace_changed = 0
        incomplete_keys: list[tuple[str, str, int]] = []

        per_sym: dict[str, dict[str, object]] = {
            s: {
                "grid_count": 0,
                "observed_minutes": 0,
                "zero_volume_minutes": 0,
                "anomaly_minutes": 0,
                "below_low_minutes": 0,
                "above_high_minutes": 0,
                "complete_hours": 0,
                "incomplete_hours": 0,
                "unlisted_hours": 0,
                "all_zero_vol_hours": 0,
                "anomaly_hours": 0,
                "hasher": sha256(),
            }
            for s in FROZEN_SPOT_IDS
        }

        for row in cur:
            total += 1
            inst_id = str(row[0])
            if inst_id not in per_sym:
                raise ValueError(f"unexpected inst_id in hourly_panel: {inst_id}")
            sym_acc = per_sym[inst_id]
            grid_idx = int(sym_acc["grid_count"])
            expected_hour_ts = INNER_START_MS + grid_idx * HOUR_MS
            if int(row[1]) != expected_hour_ts:
                raise ValueError(
                    f"hourly grid mismatch for {inst_id} at idx {grid_idx}: "
                    f"{row[1]} != {expected_hour_ts}"
                )
            sym_acc["grid_count"] = grid_idx + 1

            line_bytes = _canonical_row_line(row).encode("utf-8")
            hasher.update(line_bytes)
            sym_acc["hasher"].update(line_bytes)  # type: ignore[union-attr]

            status = row[3]
            bar_count = int(row[4])
            ohlcv = row[5:12]
            zv_m = int(row[12])
            an_m = int(row[14])
            bl_m = int(row[15])
            ab_m = int(row[16])
            sym_acc["observed_minutes"] = int(sym_acc["observed_minutes"]) + bar_count
            sym_acc["zero_volume_minutes"] = int(sym_acc["zero_volume_minutes"]) + zv_m
            sym_acc["anomaly_minutes"] = int(sym_acc["anomaly_minutes"]) + an_m
            sym_acc["below_low_minutes"] = int(sym_acc["below_low_minutes"]) + bl_m
            sym_acc["above_high_minutes"] = int(sym_acc["above_high_minutes"]) + ab_m

            if status == "complete":
                complete += 1
                sym_acc["complete_hours"] = int(sym_acc["complete_hours"]) + 1
                if bar_count != 60 or any(v is None or v == "" for v in ohlcv):
                    raise ValueError(f"invalid complete row OHLCV: {row[:12]}")
                all_zero_vol += int(row[13])
                anom_hours += int(row[17])
                sym_acc["all_zero_vol_hours"] = int(
                    sym_acc["all_zero_vol_hours"]
                ) + int(row[13])
                sym_acc["anomaly_hours"] = int(sym_acc["anomaly_hours"]) + int(row[17])
            elif status == "incomplete":
                incomplete += 1
                sym_acc["incomplete_hours"] = int(sym_acc["incomplete_hours"]) + 1
                incomplete_keys.append((inst_id, str(row[2]), bar_count))
                if (
                    bar_count <= 0
                    or bar_count >= 60
                    or any(v is not None for v in ohlcv)
                ):
                    raise ValueError(f"invalid incomplete row OHLCV: {row[:12]}")
            elif status == "unlisted":
                unlisted += 1
                sym_acc["unlisted_hours"] = int(sym_acc["unlisted_hours"]) + 1
                if bar_count != 0 or any(v is not None for v in ohlcv):
                    raise ValueError(f"invalid unlisted row OHLCV: {row[:12]}")
            else:
                raise ValueError(f"unknown status: {status}")

            if int(row[19]) != 0:
                raise ValueError(f"strict_access must be 0: {row[:4]}")

            tf = row[18]
            if tf == "mismatch_positive_different":
                trace_mismatch += 1
            elif tf == "matched_positive_changed":
                trace_changed += 1

        for inst_id, sym_acc in per_sym.items():
            if int(sym_acc["grid_count"]) != GRID_HOURS:
                raise ValueError(
                    f"symbol grid count mismatch for {inst_id}: "
                    f"{sym_acc['grid_count']} != {GRID_HOURS}"
                )

        if incomplete_keys != [EXPECTED_INCOMPLETE_KEY]:
            raise ValueError(
                f"incomplete hour constraint mismatch: {incomplete_keys} != "
                f"{[EXPECTED_INCOMPLETE_KEY]}"
            )

        recomputed_hash = hasher.hexdigest()
        if recomputed_hash != db_info["panel_rows_sha256"]:
            raise ValueError(
                f"panel_rows_sha256 mismatch: {recomputed_hash} != "
                f"{db_info['panel_rows_sha256']}"
            )
        if recomputed_hash != meta.get("panel_rows_sha256"):
            raise ValueError("panel_meta panel_rows_sha256 mismatch")

        db_totals = {
            "symbols": len(FROZEN_SPOT_IDS),
            "grid_hours_per_symbol": GRID_HOURS,
            "grid_cells": total,
            "observed_minutes": sum(
                int(a["observed_minutes"]) for a in per_sym.values()
            ),
            "zero_volume_minutes": sum(
                int(a["zero_volume_minutes"]) for a in per_sym.values()
            ),
            "anomaly_minutes": sum(int(a["anomaly_minutes"]) for a in per_sym.values()),
            "below_low_minutes": sum(
                int(a["below_low_minutes"]) for a in per_sym.values()
            ),
            "above_high_minutes": sum(
                int(a["above_high_minutes"]) for a in per_sym.values()
            ),
            "complete_hours": complete,
            "incomplete_hours": incomplete,
            "unlisted_hours": unlisted,
            "all_zero_vol_hours": all_zero_vol,
            "anomaly_hours": anom_hours,
            "trace_mismatch_positive_different": trace_mismatch,
            "trace_matched_positive_changed": trace_changed,
        }
        db_totals["clean_minutes"] = (
            db_totals["observed_minutes"]
            - db_totals["zero_volume_minutes"]
            - db_totals["anomaly_minutes"]
        )

        expected_global = {
            "grid_cells": GRID_CELLS,
            "observed_minutes": EXPECTED_TOTAL_MINUTES,
            "zero_volume_minutes": EXPECTED_TOTAL_ZERO_VOL,
            "anomaly_minutes": EXPECTED_TOTAL_ANOMALIES,
            "below_low_minutes": EXPECTED_BELOW_LOW,
            "above_high_minutes": EXPECTED_ABOVE_HIGH,
            "clean_minutes": EXPECTED_CLEAN_MINUTES,
            "complete_hours": EXPECTED_COMPLETE_HOURS,
            "incomplete_hours": EXPECTED_INCOMPLETE_HOURS,
            "unlisted_hours": EXPECTED_UNLISTED_HOURS,
            "all_zero_vol_hours": EXPECTED_ALL_ZERO_VOL_HOURS,
            "anomaly_hours": EXPECTED_ANOMALY_HOURS,
            "trace_mismatch_positive_different": EXPECTED_TRACE_MISMATCH_DIFF,
            "trace_matched_positive_changed": EXPECTED_TRACE_MATCHED_CHANGED,
        }
        for name, exp in expected_global.items():
            if db_totals[name] != exp:
                raise ValueError(
                    f"verification mismatch for {name}: {db_totals[name]} != {exp}"
                )

        man_totals = manifest.get("totals", {})
        for name, val in db_totals.items():
            if man_totals.get(name) != val:
                raise ValueError(
                    f"manifest totals mismatch for {name}: "
                    f"{man_totals.get(name)} != {val}"
                )
        if (
            man_totals.get("input_files") != EXPECTED_TOTAL_FILES
            or man_totals.get("input_bytes") != EXPECTED_TOTAL_BYTES
        ):
            raise ValueError("manifest input file count/bytes mismatch")

        # Cross-check ALL shared fields across DB, panel_summary.csv, panel_manifest.json, and contract
        with summary_path.open("r", encoding="utf-8", newline="") as f:
            csv_rows = list(csv.DictReader(f))
        if [r["inst_id"] for r in csv_rows] != list(FROZEN_SPOT_IDS):
            raise ValueError("panel_summary.csv symbol order mismatch")

        manifest_syms = manifest.get("symbols", [])
        if [s["inst_id"] for s in manifest_syms] != list(FROZEN_SPOT_IDS):
            raise ValueError("panel_manifest.json symbol order mismatch")

        csv_total_bytes = 0
        for csv_r, man_s in zip(csv_rows, manifest_syms, strict=True):
            inst_id = csv_r["inst_id"]
            acc = per_sym[inst_id]
            contract = FROZEN_SPOT_MAP[inst_id]
            sym_hash = acc["hasher"].hexdigest()  # type: ignore[union-attr]
            acc_clean = (
                int(acc["observed_minutes"])
                - int(acc["zero_volume_minutes"])
                - int(acc["anomaly_minutes"])
            )

            for fld in SHARED_SYMBOL_STR_FIELDS:
                if csv_r[fld] != man_s[fld]:
                    raise ValueError(
                        f"CSV/manifest string mismatch for {inst_id}.{fld}: "
                        f"{csv_r[fld]} != {man_s[fld]}"
                    )
            if csv_r["first_minute_utc"] != contract.first_minute_utc:
                raise ValueError(
                    f"first_minute_utc mismatch for {inst_id}: "
                    f"{csv_r['first_minute_utc']} != {contract.first_minute_utc}"
                )
            if csv_r["panel_rows_sha256"] != sym_hash:
                raise ValueError(f"per-symbol panel_rows_sha256 mismatch for {inst_id}")

            frozen_checks = (
                ("observed_minutes", contract.expected_minutes),
                ("zero_volume_minutes", contract.expected_zero_vol),
                ("anomaly_minutes", contract.expected_anomalies),
                ("complete_hours", contract.expected_complete_hours),
                ("incomplete_hours", contract.expected_incomplete_hours),
                ("unlisted_hours", contract.expected_unlisted_hours),
            )
            for db_fld, exp_val in frozen_checks:
                db_val = int(acc[db_fld])
                if db_val != exp_val:
                    raise ValueError(
                        f"frozen contract mismatch for {inst_id}.{db_fld}: "
                        f"actual={db_val} != expected={exp_val}"
                    )

            for fld in SHARED_SYMBOL_INT_FIELDS:
                csv_val = int(csv_r[fld])
                man_val = int(man_s[fld])
                if csv_val != man_val:
                    raise ValueError(
                        f"CSV/manifest int mismatch for {inst_id}.{fld}: "
                        f"{csv_val} != {man_val}"
                    )
                if fld == "clean_minutes":
                    if csv_val != acc_clean:
                        raise ValueError(f"DB clean_minutes mismatch for {inst_id}")
                elif fld != "input_bytes":
                    if csv_val != int(acc[fld]):
                        raise ValueError(
                            f"DB {fld} mismatch for {inst_id}: {csv_val} != {acc[fld]}"
                        )
            csv_total_bytes += int(csv_r["input_bytes"])

        if csv_total_bytes != EXPECTED_TOTAL_BYTES:
            raise ValueError(
                f"sum of per-symbol input_bytes mismatch: {csv_total_bytes} != "
                f"{EXPECTED_TOTAL_BYTES}"
            )
    finally:
        conn.close()

    return {
        "status": "VERIFIED",
        "disclaimer": DISCLAIMER,
        "sha256sums_sha256": _sha256_file(sha_path),
        "panel_rows_sha256": recomputed_hash,
        "grid_cells": total,
        "complete_hours": complete,
        "incomplete_hours": incomplete,
        "unlisted_hours": unlisted,
        "all_zero_vol_hours": all_zero_vol,
        "anomaly_hours": anom_hours,
        "trace_events": trace_mismatch + trace_changed,
    }


def main() -> None:
    result = verify_c_p0()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
