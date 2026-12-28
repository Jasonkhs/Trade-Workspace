"""Synthetic tests for verify_c_p0: URI escaping (#/%), tamper, schema, and manifest checks."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from spot17.fence import deactivate_fence_for_tests
from spot17.panel import _sha256_file
from spot17.verify import verify_c_p0


@pytest.fixture(autouse=True)
def _cleanup_fence():
    yield
    deactivate_fence_for_tests()


def _write_minimal_bundle(
    proj: Path,
    *,
    db_path: Path,
    manifest_extra: dict[str, object] | None = None,
    extra_sha_line: str = "",
) -> None:
    csv_path = proj / "evidence/c_p0/panel_summary.csv"
    csv_path.write_text("inst_id\n", encoding="utf-8")
    db_sha = _sha256_file(db_path)
    csv_sha = _sha256_file(csv_path)
    manifest: dict[str, object] = {
        "trials_M_C": 0,
        "returns_or_signals_computed": False,
        "outputs": {
            "hourly_panel_sqlite": {
                "rel_path": "data/c_p0/hourly_panel.sqlite3",
                "sha256": db_sha,
                "panel_rows_sha256": "0" * 64,
            },
            "panel_summary_csv": {
                "rel_path": "evidence/c_p0/panel_summary.csv",
                "sha256": csv_sha,
            },
        },
        "symbols": [],
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    m_path = proj / "evidence/c_p0/panel_manifest.json"
    m_path.write_text(json.dumps(manifest), encoding="utf-8")
    m_sha = _sha256_file(m_path)
    lines = [
        f"{db_sha}  data/c_p0/hourly_panel.sqlite3",
        f"{m_sha}  evidence/c_p0/panel_manifest.json",
        f"{csv_sha}  evidence/c_p0/panel_summary.csv",
    ]
    if extra_sha_line:
        lines.append(extra_sha_line)
    (proj / "evidence/c_p0/SHA256SUMS.txt").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def test_verify_rejects_forbidden_return_column_in_hash_percent_path(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    proj = tmp_path / "dir#hash%pct"
    (proj / "data/c_p0").mkdir(parents=True)
    (proj / "evidence/c_p0").mkdir(parents=True)
    src.mkdir()

    db_path = proj / "data/c_p0/hourly_panel.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE panel_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE hourly_panel (inst_id TEXT, hour_ts INTEGER, ret_1h TEXT)"
    )
    conn.commit()
    conn.close()

    _write_minimal_bundle(proj, db_path=db_path)

    # Must open the SQLite file cleanly despite '#' and '%' in path and hit the forbidden-column error
    with pytest.raises(ValueError, match="forbidden return/signal column"):
        verify_c_p0(source_root=src, project_root=proj, check_upstream=False)


def test_verify_rejects_sha256_tampering(tmp_path: Path) -> None:
    src = tmp_path / "src"
    proj = tmp_path / "proj"
    (proj / "data/c_p0").mkdir(parents=True)
    (proj / "evidence/c_p0").mkdir(parents=True)
    src.mkdir()

    db_path = proj / "data/c_p0/hourly_panel.sqlite3"
    db_path.write_bytes(b"original")
    _write_minimal_bundle(proj, db_path=db_path)

    db_path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        verify_c_p0(source_root=src, project_root=proj, check_upstream=False)


def test_verify_rejects_unexpected_sha256sums_entry(tmp_path: Path) -> None:
    src = tmp_path / "src"
    proj = tmp_path / "proj"
    (proj / "data/c_p0").mkdir(parents=True)
    (proj / "evidence/c_p0").mkdir(parents=True)
    src.mkdir()

    db_path = proj / "data/c_p0/hourly_panel.sqlite3"
    db_path.write_bytes(b"original")
    _write_minimal_bundle(
        proj,
        db_path=db_path,
        extra_sha_line=f"{'a' * 64}  ../escape.txt",
    )
    with pytest.raises(ValueError, match="unexpected SHA256SUMS entry"):
        verify_c_p0(source_root=src, project_root=proj, check_upstream=False)


@pytest.mark.parametrize(
    ("contract_attr", "expected_field"),
    [
        ("expected_minutes", "observed_minutes"),
        ("expected_zero_vol", "zero_volume_minutes"),
        ("expected_anomalies", "anomaly_minutes"),
        ("expected_complete_hours", "complete_hours"),
        ("expected_incomplete_hours", "incomplete_hours"),
        ("expected_unlisted_hours", "unlisted_hours"),
    ],
)
def test_verify_rejects_per_symbol_frozen_contract_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    contract_attr: str,
    expected_field: str,
) -> None:
    import csv
    from dataclasses import replace
    from hashlib import sha256

    from spot17.contract import HOUR_MS, SpotContract
    from spot17.panel import _canonical_row_line, write_panel_sqlite
    import spot17.verify as verify_mod

    src = tmp_path / "src"
    proj = tmp_path / "proj"
    src.mkdir()
    (proj / "data/c_p0").mkdir(parents=True)
    (proj / "evidence/c_p0").mkdir(parents=True)

    start = 1704067200000
    inst = "BTC-USDT"
    row_complete = (
        inst,
        start,
        "2024-01-01T00:00:00.000Z",
        "complete",
        60,
        "10",
        "11",
        "9",
        "10.5",
        "60",
        "600",
        "600",
        1,
        0,
        2,
        1,
        1,
        1,
        "none",
        0,
    )
    row_incomplete = (
        inst,
        start + HOUR_MS,
        "2024-01-01T01:00:00.000Z",
        "incomplete",
        50,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        0,
        0,
        0,
        0,
        0,
        0,
        "none",
        0,
    )
    rows = [row_complete, row_incomplete]
    row_hash = sha256(
        "".join(_canonical_row_line(r) for r in rows).encode("utf-8")
    ).hexdigest()

    db_path = proj / "data/c_p0/hourly_panel.sqlite3"
    db_sha = write_panel_sqlite(
        db_path,
        rows,
        [
            ("trials_M_C", "0"),
            ("strict_access", "0"),
            ("panel_rows_sha256", row_hash),
        ],
    )

    csv_path = proj / "evidence/c_p0/panel_summary.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "inst_id",
                "first_minute_utc",
                "last_minute_utc",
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
                "panel_rows_sha256",
            ]
        )
        w.writerow(
            [
                inst,
                "2024-01-01T00:00:00.000Z",
                "2024-01-01T01:49:00.000Z",
                110,
                1,
                2,
                1,
                1,
                107,
                1,
                1,
                0,
                0,
                1,
                1234,
                row_hash,
            ]
        )
    csv_sha = _sha256_file(csv_path)

    manifest = {
        "trials_M_C": 0,
        "returns_or_signals_computed": False,
        "totals": {
            "symbols": 1,
            "grid_hours_per_symbol": 2,
            "grid_cells": 2,
            "observed_minutes": 110,
            "zero_volume_minutes": 1,
            "anomaly_minutes": 2,
            "below_low_minutes": 1,
            "above_high_minutes": 1,
            "clean_minutes": 107,
            "complete_hours": 1,
            "incomplete_hours": 1,
            "unlisted_hours": 0,
            "all_zero_vol_hours": 0,
            "anomaly_hours": 1,
            "trace_mismatch_positive_different": 0,
            "trace_matched_positive_changed": 0,
            "input_files": 1,
            "input_bytes": 1234,
        },
        "outputs": {
            "hourly_panel_sqlite": {
                "rel_path": "data/c_p0/hourly_panel.sqlite3",
                "sha256": db_sha,
                "panel_rows_sha256": row_hash,
            },
            "panel_summary_csv": {
                "rel_path": "evidence/c_p0/panel_summary.csv",
                "sha256": csv_sha,
            },
        },
        "symbols": [
            {
                "inst_id": inst,
                "first_minute_utc": "2024-01-01T00:00:00.000Z",
                "last_minute_utc": "2024-01-01T01:49:00.000Z",
                "observed_minutes": 110,
                "zero_volume_minutes": 1,
                "anomaly_minutes": 2,
                "below_low_minutes": 1,
                "above_high_minutes": 1,
                "clean_minutes": 107,
                "complete_hours": 1,
                "incomplete_hours": 1,
                "unlisted_hours": 0,
                "all_zero_vol_hours": 0,
                "anomaly_hours": 1,
                "input_bytes": 1234,
                "panel_rows_sha256": row_hash,
            }
        ],
    }
    m_path = proj / "evidence/c_p0/panel_manifest.json"
    m_path.write_text(json.dumps(manifest), encoding="utf-8")
    m_sha = _sha256_file(m_path)
    (proj / "evidence/c_p0/SHA256SUMS.txt").write_text(
        f"{db_sha}  data/c_p0/hourly_panel.sqlite3\n"
        f"{m_sha}  evidence/c_p0/panel_manifest.json\n"
        f"{csv_sha}  evidence/c_p0/panel_summary.csv\n",
        encoding="utf-8",
    )

    base_contract = SpotContract(
        inst,
        "2024-01-01T00:00:00.000Z",
        start,
        110,
        1,
        2,
        1,
        1,
        0,
    )
    mutated_contract = replace(
        base_contract,
        **{contract_attr: getattr(base_contract, contract_attr) + 1},
    )

    monkeypatch.setattr(verify_mod, "FROZEN_SPOT_IDS", (inst,))
    monkeypatch.setattr(verify_mod, "FROZEN_SPOT_MAP", {inst: mutated_contract})
    monkeypatch.setattr(verify_mod, "INNER_START_MS", start)
    monkeypatch.setattr(verify_mod, "GRID_HOURS", 2)
    monkeypatch.setattr(verify_mod, "GRID_CELLS", 2)
    monkeypatch.setattr(verify_mod, "EXPECTED_TOTAL_FILES", 1)
    monkeypatch.setattr(verify_mod, "EXPECTED_TOTAL_BYTES", 1234)
    monkeypatch.setattr(verify_mod, "EXPECTED_TOTAL_MINUTES", 110)
    monkeypatch.setattr(verify_mod, "EXPECTED_TOTAL_ZERO_VOL", 1)
    monkeypatch.setattr(verify_mod, "EXPECTED_TOTAL_ANOMALIES", 2)
    monkeypatch.setattr(verify_mod, "EXPECTED_BELOW_LOW", 1)
    monkeypatch.setattr(verify_mod, "EXPECTED_ABOVE_HIGH", 1)
    monkeypatch.setattr(verify_mod, "EXPECTED_CLEAN_MINUTES", 107)
    monkeypatch.setattr(verify_mod, "EXPECTED_COMPLETE_HOURS", 1)
    monkeypatch.setattr(verify_mod, "EXPECTED_INCOMPLETE_HOURS", 1)
    monkeypatch.setattr(verify_mod, "EXPECTED_UNLISTED_HOURS", 0)
    monkeypatch.setattr(verify_mod, "EXPECTED_ALL_ZERO_VOL_HOURS", 0)
    monkeypatch.setattr(verify_mod, "EXPECTED_ANOMALY_HOURS", 1)
    monkeypatch.setattr(verify_mod, "EXPECTED_TRACE_MISMATCH_DIFF", 0)
    monkeypatch.setattr(verify_mod, "EXPECTED_TRACE_MATCHED_CHANGED", 0)
    monkeypatch.setattr(
        verify_mod, "EXPECTED_INCOMPLETE_KEY", (inst, "2024-01-01T01:00:00.000Z", 50)
    )

    with pytest.raises(
        ValueError,
        match=rf"frozen contract mismatch for BTC-USDT\.{expected_field}:",
    ):
        verify_c_p0(source_root=src, project_root=proj, check_upstream=False)
