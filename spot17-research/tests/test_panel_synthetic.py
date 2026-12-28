"""Synthetic unit tests for deterministic 1m -> UTC 1h aggregation and quality masks."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import gzip
from pathlib import Path
import sqlite3

import pytest

from spot17.contract import HOUR_MS, MINUTE_MS
from spot17.panel import (
    EXPECTED_CSV_HEADER,
    aggregate_symbol_from_files,
    write_panel_sqlite,
)


def _utc_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _write_gz(path: Path, rows: list[list[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="") as f:
        f.write(",".join(EXPECTED_CSV_HEADER) + "\n")
        for r in rows:
            f.write(",".join(str(x) for x in r) + "\n")


def _make_minute(
    inst_id: str,
    ts: int,
    o: str,
    h: str,
    lo: str,
    c: str,
    v: str,
    vq: str,
    *,
    confirm: int = 1,
    zv: int = 0,
    sa: int = 0,
) -> list[object]:
    return [ts, _utc_iso(ts), inst_id, o, h, lo, c, v, vq, vq, confirm, zv, sa]


def test_unlisted_incomplete_complete_zero_vol_and_anomalies(tmp_path: Path) -> None:
    start = 1704067200000  # 2024-01-01T00:00:00.000Z
    end = (
        start + 4 * HOUR_MS
    )  # 4-hour grid: h0 unlisted, h1 incomplete(50m), h2 normal+anomalies, h3 all-zero-vol
    inst = "SUI-USDT"
    rows: list[list[object]] = []

    # Hour 1: 50 minutes starting at +10m (like SUI listing 12:10)
    h1 = start + HOUR_MS
    for m in range(10, 60):
        rows.append(
            _make_minute(
                inst, h1 + m * MINUTE_MS, "1.0", "1.1", "0.9", "1.05", "10", "10"
            )
        )

    # Hour 2: 60 minutes with:
    # m=0: zero-vol (open=2.0 -> must be preserved as hour open!)
    # m=1: notional_below_low (low=1.5, vol=10 -> min=15, vq=14.99)
    # m=2: notional_above_high (high=2.5, vol=10 -> max=25, vq=25.01)
    # m=3..59: normal (o=2.0, h=2.2, l=1.8, c=2.1, v=1, vq=2.0)
    h2 = start + 2 * HOUR_MS
    rows.append(_make_minute(inst, h2, "2.0", "2.0", "2.0", "2.0", "0", "0", zv=1))
    rows.append(
        _make_minute(inst, h2 + MINUTE_MS, "2.0", "2.1", "1.5", "2.0", "10", "14.99")
    )
    rows.append(
        _make_minute(
            inst, h2 + 2 * MINUTE_MS, "2.0", "2.5", "1.9", "2.0", "10", "25.01"
        )
    )
    for m in range(3, 60):
        rows.append(
            _make_minute(
                inst, h2 + m * MINUTE_MS, "2.0", "2.2", "1.8", "2.1", "1", "2.0"
            )
        )

    # Hour 3: 60 minutes all zero-volume (must be preserved, all_zero_vol=1)
    h3 = start + 3 * HOUR_MS
    for m in range(60):
        rows.append(
            _make_minute(
                inst, h3 + m * MINUTE_MS, "2.1", "2.1", "2.1", "2.1", "0", "0", zv=1
            )
        )

    gz_path = tmp_path / "2024.csv.gz"
    _write_gz(gz_path, rows)

    trace_map = {h2: "mismatch_positive_different"}
    issues_map = {
        h2 + MINUTE_MS: "notional_below_low",
        h2 + 2 * MINUTE_MS: "notional_above_high",
    }

    out_rows, stats = aggregate_symbol_from_files(
        inst_id=inst,
        file_paths=[gz_path],
        expected_file_specs=None,
        trace_for_symbol=trace_map,
        issues_for_symbol=issues_map,
        start_ms=start,
        end_ms=end,
        verify_hashes=False,
    )

    assert len(out_rows) == 4
    # h0 unlisted
    assert out_rows[0][3] == "unlisted"
    assert out_rows[0][4] == 0
    assert out_rows[0][5:12] == (None,) * 7

    # h1 incomplete (50 bars, OHLCV intentionally NULL)
    assert out_rows[1][3] == "incomplete"
    assert out_rows[1][4] == 50
    assert out_rows[1][5:12] == (None,) * 7

    # h2 complete (Decimal exactness, zero-vol minute preserved as open)
    r2 = out_rows[2]
    assert r2[3] == "complete"
    assert r2[4] == 60
    assert r2[5:9] == ("2", "2.5", "1.5", "2.1")
    assert Decimal(str(r2[9])) == Decimal("77")  # 0 + 10 + 10 + 57*1
    assert Decimal(str(r2[11])) == Decimal("154")  # 0 + 14.99 + 25.01 + 57*2.0
    assert r2[12:19] == (1, 0, 2, 1, 1, 1, "mismatch_positive_different")

    # h3 complete all-zero-volume
    r3 = out_rows[3]
    assert r3[3] == "complete"
    assert r3[5:12] == ("2.1", "2.1", "2.1", "2.1", "0", "0", "0")
    assert r3[12:14] == (60, 1)

    assert stats["observed_minutes"] == 170
    assert stats["zero_volume_minutes"] == 61
    assert stats["anomaly_minutes"] == 2
    assert stats["clean_minutes"] == 107
    assert stats["complete_hours"] == 2
    assert stats["incomplete_hours"] == 1
    assert stats["unlisted_hours"] == 1
    assert stats["all_zero_vol_hours"] == 1
    assert stats["anomaly_hours"] == 1

    # Re-run determinism check + SQLite write check
    out_rows_2, stats_2 = aggregate_symbol_from_files(
        inst_id=inst,
        file_paths=[gz_path],
        expected_file_specs=None,
        trace_for_symbol=trace_map,
        issues_for_symbol=issues_map,
        start_ms=start,
        end_ms=end,
        verify_hashes=False,
    )
    assert out_rows == out_rows_2
    assert stats["panel_rows_sha256"] == stats_2["panel_rows_sha256"]

    db_path = tmp_path / "panel.sqlite3"
    h_db = write_panel_sqlite(db_path, out_rows, [("trials_M_C", "0")])
    assert len(h_db) == 64
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM hourly_panel").fetchone()[0] == 4
    finally:
        conn.close()


def test_rejects_internal_gap_unconfirmed_and_zero_mismatch(tmp_path: Path) -> None:
    start = 1704067200000
    end = start + HOUR_MS
    inst = "BTC-USDT"

    # Internal gap (skips minute 1)
    p_gap = tmp_path / "gap.csv.gz"
    _write_gz(
        p_gap,
        [
            _make_minute(inst, start, "10", "10", "10", "10", "1", "10"),
            _make_minute(
                inst, start + 2 * MINUTE_MS, "10", "10", "10", "10", "1", "10"
            ),
        ],
    )
    with pytest.raises(ValueError, match="internal gap"):
        aggregate_symbol_from_files(
            inst_id=inst,
            file_paths=[p_gap],
            expected_file_specs=None,
            trace_for_symbol={},
            issues_for_symbol=None,
            start_ms=start,
            end_ms=end,
            verify_hashes=False,
        )

    # confirm != 1
    p_unconf = tmp_path / "unconf.csv.gz"
    _write_gz(
        p_unconf,
        [_make_minute(inst, start, "10", "10", "10", "10", "1", "10", confirm=0)],
    )
    with pytest.raises(ValueError, match="confirm/strict_access"):
        aggregate_symbol_from_files(
            inst_id=inst,
            file_paths=[p_unconf],
            expected_file_specs=None,
            trace_for_symbol={},
            issues_for_symbol=None,
            start_ms=start,
            end_ms=end,
            verify_hashes=False,
        )

    # zero_volume flag mismatch
    p_zv = tmp_path / "zv.csv.gz"
    _write_gz(
        p_zv,
        [_make_minute(inst, start, "10", "10", "10", "10", "0", "0", zv=0)],
    )
    with pytest.raises(ValueError, match="zero_volume column mismatch"):
        aggregate_symbol_from_files(
            inst_id=inst,
            file_paths=[p_zv],
            expected_file_specs=None,
            trace_for_symbol={},
            issues_for_symbol=None,
            start_ms=start,
            end_ms=end,
            verify_hashes=False,
        )


def test_staging_preserves_existing_db_on_failure(tmp_path: Path) -> None:
    from spot17.fence import activate_fence, deactivate_fence_for_tests

    src = tmp_path / "src"
    out = tmp_path / "out"
    src.mkdir()
    out.mkdir()
    db_path = out / "hourly_panel.sqlite3"
    db_path.write_bytes(b"prior-valid-db")

    activate_fence(source_root=src, output_root=out, allow_writes=True)
    try:
        bad_row = (
            "BTC-USDT",
            1704067200000,
            "2024-01-01T00:00:00.000Z",
            "invalid_status",
            0,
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
        with pytest.raises(sqlite3.IntegrityError):
            write_panel_sqlite(db_path, [bad_row], [("trials_M_C", "0")])
        assert db_path.read_bytes() == b"prior-valid-db"
        assert not db_path.with_name(db_path.name + ".staging").exists()
    finally:
        deactivate_fence_for_tests()


def test_single_worker_build_branch_preserves_parent_write_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spot17.fence as fence_mod
    import spot17.panel as panel_mod

    src = tmp_path / "src"
    out = tmp_path / "out"
    src.mkdir()
    out.mkdir()

    # Build a synthetic 1-symbol 1-hour CSV.gz inside src and invoke build_c_p0(workers=1)
    # with minimal mocked contract/anchor bindings so we exercise the real workers<=1 path end-to-end.
    start = 1704067200000
    inst = "BTC-USDT"
    rel_path = "data/inner/minute/csv/BTC-USDT/2024.csv.gz"
    gz_path = src / rel_path
    rows = [
        _make_minute(inst, start + m * MINUTE_MS, "10", "11", "9", "10.5", "1", "10")
        for m in range(60)
    ]
    _write_gz(gz_path, rows)

    from spot17.contract import SpotContract
    from spot17.panel import SourceFileSpec, _sha256_file, build_c_p0

    with gzip.open(gz_path, "rb") as raw_gz:
        import hashlib

        csv_sha = hashlib.sha256(raw_gz.read()).hexdigest()

    spec = SourceFileSpec(
        inst_id=inst,
        year_utc=2024,
        rows=60,
        zero_volume_minutes=0,
        size_bytes=gz_path.stat().st_size,
        rel_path=rel_path,
        sha256=_sha256_file(gz_path),
        csv_sha256=csv_sha,
    )
    fake_contract = SpotContract(
        inst,
        _utc_iso(start),
        start,
        60,
        0,
        0,
        1,
        0,
        0,
    )

    monkeypatch.setattr(panel_mod, "verify_upstream_anchors", lambda _r: {})
    monkeypatch.setattr(panel_mod, "load_file_specs", lambda _r: [spec])
    monkeypatch.setattr(panel_mod, "load_trace_flags", lambda _r: {})
    monkeypatch.setattr(panel_mod, "load_issue_index", lambda _r: {})
    monkeypatch.setattr(panel_mod, "FROZEN_SPOT_IDS", (inst,))
    monkeypatch.setattr(panel_mod, "FROZEN_SPOT_MAP", {inst: fake_contract})
    monkeypatch.setattr(panel_mod, "INNER_START_MS", start)
    monkeypatch.setattr(panel_mod, "INNER_END_MS", start + HOUR_MS)
    monkeypatch.setattr(panel_mod, "GRID_HOURS", 1)
    monkeypatch.setattr(panel_mod, "GRID_CELLS", 1)
    monkeypatch.setattr(panel_mod, "EXPECTED_TOTAL_FILES", 1)
    monkeypatch.setattr(panel_mod, "EXPECTED_TOTAL_BYTES", spec.size_bytes)
    monkeypatch.setattr(panel_mod, "EXPECTED_TOTAL_MINUTES", 60)
    monkeypatch.setattr(panel_mod, "EXPECTED_TOTAL_ZERO_VOL", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_TOTAL_ANOMALIES", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_BELOW_LOW", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_ABOVE_HIGH", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_CLEAN_MINUTES", 60)
    monkeypatch.setattr(panel_mod, "EXPECTED_COMPLETE_HOURS", 1)
    monkeypatch.setattr(panel_mod, "EXPECTED_INCOMPLETE_HOURS", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_UNLISTED_HOURS", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_ALL_ZERO_VOL_HOURS", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_ANOMALY_HOURS", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_TRACE_MISMATCH_DIFF", 0)
    monkeypatch.setattr(panel_mod, "EXPECTED_TRACE_MATCHED_CHANGED", 0)
    monkeypatch.setattr(
        panel_mod,
        "aggregate_symbol_from_files",
        lambda **kw: aggregate_symbol_from_files(
            **{**kw, "start_ms": start, "end_ms": start + HOUR_MS}
        ),
    )

    try:
        manifest = build_c_p0(source_root=src, project_root=out, workers=1)
        assert fence_mod._POLICY is not None
        assert fence_mod._POLICY.allow_writes is True
        assert (out / "data/c_p0/hourly_panel.sqlite3").is_file()
        assert (out / "evidence/c_p0/SHA256SUMS.txt").is_file()
        assert manifest["totals"]["complete_hours"] == 1
    finally:
        fence_mod.deactivate_fence_for_tests()
