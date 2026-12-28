"""Extract and verify exact inner 1m rebalance execution slices (0m, 1m, 5m, 60m) for C-P1."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import csv
import gzip
from hashlib import sha256
import os
from pathlib import Path
import sqlite3

from .contract import (
    DEFAULT_PROJECT_ROOT,
    DEFAULT_SOURCE_ROOT,
    DISCLAIMER,
    FROZEN_SPOTS,
    INNER_END_MS,
    INNER_START_MS,
    MINUTE_MS,
    MODE,
    STRICT_ACCESS,
)
from .fence import activate_fence
from .panel import verify_upstream_anchors
from .protocol import DELAY_MINUTES, REBALANCE_SLICES_REL

DAY_MS = 86_400_000
TARGET_MINUTE_OFFSETS_MS: frozenset[int] = frozenset(
    d * MINUTE_MS for d in DELAY_MINUTES
)

SLICE_SCHEMA_SQL = """
CREATE TABLE slice_meta (
    key TEXT PRIMARY KEY NOT NULL,
    value TEXT NOT NULL
);

CREATE TABLE rebalance_slices (
    inst_id TEXT NOT NULL,
    day_ts INTEGER NOT NULL,
    delay_min INTEGER NOT NULL,
    minute_ts INTEGER NOT NULL,
    open TEXT NOT NULL,
    high TEXT NOT NULL,
    low TEXT NOT NULL,
    close TEXT NOT NULL,
    vol TEXT NOT NULL,
    vol_ccy TEXT NOT NULL,
    vol_quote TEXT NOT NULL,
    PRIMARY KEY (inst_id, day_ts, delay_min)
) WITHOUT ROWID;
"""


def _extract_symbol_slices(
    inst_id: str,
    years: tuple[int, ...],
    source_root_str: str,
) -> tuple[str, list[tuple[str, int, int, int, str, str, str, str, str, str, str]]]:
    source_root = Path(source_root_str)
    rows: list[tuple[str, int, int, int, str, str, str, str, str, str, str]] = []
    for year in years:
        gz_path = (
            source_root
            / "data"
            / "inner"
            / "minute"
            / "csv"
            / inst_id
            / f"{year}.csv.gz"
        )
        with gzip.open(gz_path, mode="rt", encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader)
            if header != [
                "ts",
                "utc",
                "instId",
                "open",
                "high",
                "low",
                "close",
                "vol",
                "volCcy",
                "volCcyQuote",
                "confirm",
                "zero_volume",
                "strict_access",
            ]:
                raise ValueError(f"unexpected CSV header in {gz_path}: {header}")
            for rec in reader:
                ts = int(rec[0])
                if ts < INNER_START_MS or ts >= INNER_END_MS:
                    raise ValueError(f"out-of-window timestamp {ts} in {gz_path}")
                if rec[2] != inst_id:
                    raise ValueError(
                        f"symbol mismatch {rec[2]} != {inst_id} in {gz_path}"
                    )
                if rec[10] != "1":
                    raise ValueError(f"unconfirmed bar at {ts} in {gz_path}")
                if rec[12] != "0":
                    raise ValueError(f"unexpected strict_access={rec[12]} in {gz_path}")
                mod_day = (ts - INNER_START_MS) % DAY_MS
                if mod_day in TARGET_MINUTE_OFFSETS_MS:
                    day_ts = ts - mod_day
                    delay_min = mod_day // MINUTE_MS
                    rows.append(
                        (
                            inst_id,
                            day_ts,
                            delay_min,
                            ts,
                            rec[3],
                            rec[4],
                            rec[5],
                            rec[6],
                            rec[7],
                            rec[8],
                            rec[9],
                        )
                    )
    rows.sort(key=lambda r: (r[1], r[2]))
    return inst_id, rows


def _worker_extract_entry(
    args: tuple[str, tuple[int, ...], str],
) -> tuple[str, list[tuple[str, int, int, int, str, str, str, str, str, str, str]]]:
    inst_id, years, source_root_str = args
    activate_fence(source_root=Path(source_root_str), allow_writes=False)
    return _extract_symbol_slices(inst_id, years, source_root_str)


def compute_slices_rows_sha256(conn: sqlite3.Connection) -> tuple[int, str]:
    """Compute canonical SHA-256 over all rows in rebalance_slices."""
    h = sha256()
    count = 0
    cur = conn.execute(
        "SELECT inst_id, day_ts, delay_min, minute_ts, open, high, low, close, "
        "vol, vol_ccy, vol_quote FROM rebalance_slices "
        "ORDER BY inst_id, day_ts, delay_min"
    )
    for row in cur:
        line = "\t".join(str(v) for v in row) + "\n"
        h.update(line.encode("utf-8"))
        count += 1
    return count, h.hexdigest()


def build_rebalance_slices(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
    workers: int | None = None,
) -> dict[str, object]:
    """Build exact 1m rebalance execution slices (00:00, 00:01, 00:05, 01:00 UTC)."""
    activate_fence(
        source_root=source_root,
        output_root=project_root,
        allow_writes=True,
    )
    verify_upstream_anchors(source_root)

    out_db = project_root / REBALANCE_SLICES_REL
    out_db.parent.mkdir(parents=True, exist_ok=True)
    staging_db = out_db.with_suffix(".sqlite3.staging")
    if staging_db.exists():
        staging_db.unlink()

    tasks = [
        (
            s.inst_id,
            (2023, 2024, 2025) if s.inst_id == "SUI-USDT" else (2022, 2023, 2024, 2025),
            str(source_root),
        )
        for s in FROZEN_SPOTS
    ]
    n_workers = workers if workers is not None else min(8, os.cpu_count() or 4)
    all_rows: list[tuple[str, int, int, int, str, str, str, str, str, str, str]] = []
    if n_workers <= 1:
        for t in tasks:
            _, rows = _extract_symbol_slices(*t)
            all_rows.extend(rows)
    else:
        with ProcessPoolExecutor(max_workers=n_workers) as pool:
            for _, rows in pool.map(_worker_extract_entry, tasks):
                all_rows.extend(rows)

    all_rows.sort(key=lambda r: (r[0], r[1], r[2]))

    conn = sqlite3.connect(str(staging_db))
    try:
        conn.executescript(SLICE_SCHEMA_SQL)
        conn.executemany(
            "INSERT INTO rebalance_slices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            all_rows,
        )
        row_count, rows_sha = compute_slices_rows_sha256(conn)
        meta = [
            ("disclaimer", DISCLAIMER),
            ("mode", MODE),
            ("stage", "C-P1"),
            ("zone", "inner"),
            ("strict_access", str(STRICT_ACCESS)),
            ("delay_minutes", ",".join(str(d) for d in DELAY_MINUTES)),
            ("row_count", str(row_count)),
            ("rows_sha256", rows_sha),
        ]
        conn.executemany("INSERT INTO slice_meta VALUES (?, ?)", meta)
        conn.commit()
        check = conn.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"slice sqlite integrity_check failed: {check}")
    finally:
        conn.close()

    os.replace(staging_db, out_db)
    file_sha = sha256(out_db.read_bytes()).hexdigest()
    return {
        "path": REBALANCE_SLICES_REL,
        "row_count": row_count,
        "rows_sha256": rows_sha,
        "file_sha256": file_sha,
    }
