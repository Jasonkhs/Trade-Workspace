"""Deterministic 1m -> UTC 1h aggregator for the frozen 17 inner-zone crypto spots.

Strictly C-P0 data engineering only:
- Preserves raw values (no zero-volume deletion, no forward/back fill, no price edits).
- Computes exact Decimal OHLCV only for complete 60-minute UTC hours.
- Tags incomplete hours, unlisted hours, zero-volume masks, anomaly masks, and trace flags.
- Computes zero strategy returns, signals, or alpha metrics (M_C = 0).
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

from .contract import (
    DEFAULT_PROJECT_ROOT,
    DEFAULT_SOURCE_ROOT,
    DISCLAIMER,
    EXCLUDED_SEALED_ASSETS,
    EXPECTED_ABOVE_HIGH,
    EXPECTED_ALL_ZERO_VOL_HOURS,
    EXPECTED_ANOMALY_HOURS,
    EXPECTED_BELOW_LOW,
    EXPECTED_CLEAN_MINUTES,
    EXPECTED_COMPLETE_HOURS,
    EXPECTED_INCOMPLETE_HOURS,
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
    INNER_END_MS,
    INNER_START_MS,
    MINUTE_MS,
    MODE,
    PROJECT,
    ROSTER_TOTAL_ASSETS,
    STAGE,
    STRICT_ACCESS,
    SURVIVOR_BIAS_DISCLOSURE,
    UPSTREAM_ANCHORS,
    ZONE,
)
from .fence import activate_fence

ZERO = Decimal("0")
EXPECTED_CSV_HEADER = [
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
]


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _fmt_dec(value: Decimal) -> str:
    """Canonical non-scientific decimal string without trailing fractional zeros."""
    normalized = value.normalize()
    if normalized == ZERO:
        return "0"
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _utc_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _iso_to_ms(text: str) -> int:
    dt = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.000Z").replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def _canonical_row_line(row: tuple[object, ...]) -> str:
    return "|".join("" if v is None else str(v) for v in row) + "\n"


@dataclass(frozen=True, slots=True)
class SourceFileSpec:
    inst_id: str
    year_utc: int
    rows: int
    zero_volume_minutes: int
    size_bytes: int
    rel_path: str
    sha256: str
    csv_sha256: str


def verify_upstream_anchors(source_root: Path) -> dict[str, str]:
    actual: dict[str, str] = {}
    for rel, expected in UPSTREAM_ANCHORS.items():
        path = source_root / rel
        if not path.is_file():
            raise FileNotFoundError(f"missing upstream anchor: {rel}")
        digest = _sha256_file(path)
        if digest != expected:
            raise ValueError(
                f"upstream anchor sha256 mismatch for {rel}: {digest} != {expected}"
            )
        actual[rel] = digest
    return actual


def load_file_specs(source_root: Path) -> list[SourceFileSpec]:
    index_path = source_root / "data/quality/morning_inner_files.tsv"
    specs: list[SourceFileSpec] = []
    with index_path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            inst_id = row["instId"]
            if inst_id not in FROZEN_SPOT_MAP:
                raise ValueError(f"unexpected symbol in inner file index: {inst_id}")
            if row["bar"] != "1m" or row["strict_access"] != "0":
                raise ValueError(f"unexpected bar/strict_access row: {row}")
            expected_path = f"data/inner/minute/csv/{inst_id}/{row['year_utc']}.csv.gz"
            if row["path"] != expected_path:
                raise ValueError(
                    f"unexpected relative path {row['path']} != {expected_path}"
                )
            specs.append(
                SourceFileSpec(
                    inst_id=inst_id,
                    year_utc=int(row["year_utc"]),
                    rows=int(row["rows"]),
                    zero_volume_minutes=int(row["zero_volume_minutes"]),
                    size_bytes=int(row["bytes"]),
                    rel_path=row["path"],
                    sha256=row["sha256"],
                    csv_sha256=row["csv_sha256"],
                )
            )
    if len(specs) != EXPECTED_TOTAL_FILES:
        raise ValueError(
            f"expected {EXPECTED_TOTAL_FILES} inner files, got {len(specs)}"
        )
    return specs


def load_trace_flags(source_root: Path) -> dict[tuple[str, int], str]:
    trace_path = source_root / "data/quality/morning_trace_inner.json"
    data = json.loads(trace_path.read_text(encoding="utf-8"))
    flags: dict[tuple[str, int], str] = {}
    mismatch_diff = 0
    matched_changed = 0
    for ev in data["events"]:
        key = (ev["instId"], _iso_to_ms(ev["hour_utc"]))
        kind = ev["kind"]
        if key in flags:
            raise ValueError(f"duplicate trace event: {key}")
        flags[key] = kind
        if kind == "mismatch_positive_different":
            mismatch_diff += 1
        elif kind == "matched_positive_changed":
            matched_changed += 1
        else:
            raise ValueError(f"unexpected trace kind: {kind}")
    if (
        mismatch_diff != EXPECTED_TRACE_MISMATCH_DIFF
        or matched_changed != EXPECTED_TRACE_MATCHED_CHANGED
    ):
        raise ValueError(f"unexpected trace totals: {mismatch_diff}, {matched_changed}")
    return flags


def load_issue_index(source_root: Path) -> dict[str, dict[int, str]]:
    issues_path = source_root / "data/quality/morning_inner_issues/issues.csv.gz"
    by_symbol: dict[str, dict[int, str]] = defaultdict(dict)
    total = 0
    with gzip.open(issues_path, "rt", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            inst_id = row["instId"]
            ts = int(row["ts"])
            reason = row["reason"]
            if row["strict_access"] != "0":
                raise ValueError(f"unexpected strict_access in issues: {row}")
            if ts in by_symbol[inst_id]:
                raise ValueError(f"duplicate issue key: {(inst_id, ts)}")
            by_symbol[inst_id][ts] = reason
            total += 1
    if total != EXPECTED_TOTAL_ANOMALIES:
        raise ValueError(f"expected {EXPECTED_TOTAL_ANOMALIES} issues, got {total}")
    return dict(by_symbol)


def aggregate_symbol_from_files(
    *,
    inst_id: str,
    file_paths: list[Path],
    expected_file_specs: list[SourceFileSpec] | None,
    trace_for_symbol: dict[int, str],
    issues_for_symbol: dict[int, str] | None,
    start_ms: int = INNER_START_MS,
    end_ms: int = INNER_END_MS,
    verify_hashes: bool = True,
) -> tuple[list[tuple[object, ...]], dict[str, object]]:
    """Aggregate one symbol's sorted 1m CSV.gz files into deterministic UTC 1h rows."""
    if (end_ms - start_ms) % HOUR_MS != 0 or end_ms <= start_ms:
        raise ValueError("invalid [start_ms, end_ms) hour grid")

    prev_ts: int | None = None
    first_ts: int | None = None
    last_ts: int | None = None
    total_rows = 0
    total_zero_vol = 0
    total_below_low = 0
    total_above_high = 0
    total_zero_disagreement = 0
    total_bytes = 0
    detected_issues: dict[int, str] = {}
    file_records: list[dict[str, object]] = []

    # Per-hour bucket accumulators keyed by hour_ts
    # [count, first_ts, last_ts, o, h, l, c, vol, vol_ccy, vol_quote, zero_m, anom_m, below_m, above_m]
    buckets: dict[int, list[object]] = {}

    specs_by_idx = expected_file_specs or [None] * len(file_paths)
    for path, spec in zip(file_paths, specs_by_idx, strict=True):
        file_size = path.stat().st_size
        total_bytes += file_size
        csv_hasher = sha256()
        if verify_hashes:
            gz_digest = _sha256_file(path)
            if spec is not None:
                if file_size != spec.size_bytes:
                    raise ValueError(
                        f"byte size mismatch for {path}: {file_size} != {spec.size_bytes}"
                    )
                if gz_digest != spec.sha256:
                    raise ValueError(
                        f"gz sha256 mismatch for {path}: {gz_digest} != {spec.sha256}"
                    )
        else:
            gz_digest = ""

        file_rows = 0
        file_zero = 0

        with gzip.open(path, "rb") as raw_gz:
            header_bytes = raw_gz.readline()
            csv_hasher.update(header_bytes)
            header = next(csv.reader([header_bytes.decode("utf-8")]))
            if header != EXPECTED_CSV_HEADER:
                raise ValueError(f"unexpected CSV header in {path}: {header}")

            for raw_line in raw_gz:
                csv_hasher.update(raw_line)
                parts = raw_line.decode("utf-8").rstrip("\r\n").split(",")
                if len(parts) != 13:
                    raise ValueError(f"malformed CSV line in {path}: {parts}")
                (
                    ts_s,
                    _utc_s,
                    row_inst,
                    o_s,
                    h_s,
                    l_s,
                    c_s,
                    v_s,
                    vc_s,
                    vq_s,
                    confirm_s,
                    zv_s,
                    sa_s,
                ) = parts

                if row_inst != inst_id:
                    raise ValueError(
                        f"instId mismatch in {path}: {row_inst} != {inst_id}"
                    )
                if confirm_s != "1" or sa_s != "0":
                    raise ValueError(
                        f"invalid confirm/strict_access in {path}: {confirm_s}/{sa_s}"
                    )

                ts = int(ts_s)
                if ts % MINUTE_MS != 0:
                    raise ValueError(f"non-minute timestamp in {path}: {ts}")
                if ts < start_ms or ts >= end_ms:
                    raise ValueError(f"timestamp out of inner bounds in {path}: {ts}")
                if prev_ts is not None and ts <= prev_ts:
                    raise ValueError(
                        f"non-monotonic timestamp in {path}: {ts} <= {prev_ts}"
                    )
                if prev_ts is not None and ts - prev_ts != MINUTE_MS:
                    raise ValueError(
                        f"internal gap detected in {inst_id}: {prev_ts} -> {ts}"
                    )
                prev_ts = ts
                if first_ts is None:
                    first_ts = ts
                last_ts = ts

                o_d = Decimal(o_s)
                h_d = Decimal(h_s)
                l_d = Decimal(l_s)
                c_d = Decimal(c_s)
                v_d = Decimal(v_s)
                vc_d = Decimal(vc_s)
                vq_d = Decimal(vq_s)

                is_zero = v_d == ZERO and vc_d == ZERO and vq_d == ZERO
                any_zero = v_d == ZERO or vc_d == ZERO or vq_d == ZERO
                if any_zero and not is_zero:
                    total_zero_disagreement += 1
                    detected_issues[ts] = "zero_disagreement"
                zv_flag = 1 if is_zero else 0
                if zv_s != ("1" if is_zero else "0"):
                    raise ValueError(
                        f"zero_volume column mismatch at {(inst_id, ts)}: {zv_s} vs {zv_flag}"
                    )

                below = 0
                above = 0
                if not is_zero:
                    if vq_d < l_d * v_d:
                        below = 1
                        total_below_low += 1
                        detected_issues[ts] = "notional_below_low"
                    elif vq_d > h_d * v_d:
                        above = 1
                        total_above_high += 1
                        detected_issues[ts] = "notional_above_high"

                anom = 1 if (below or above or (any_zero and not is_zero)) else 0
                file_rows += 1
                file_zero += zv_flag
                total_rows += 1
                total_zero_vol += zv_flag

                hour_ts = ts - (ts % HOUR_MS)
                b = buckets.get(hour_ts)
                if b is None:
                    buckets[hour_ts] = [
                        1,
                        ts,
                        ts,
                        o_d,
                        h_d,
                        l_d,
                        c_d,
                        v_d,
                        vc_d,
                        vq_d,
                        zv_flag,
                        anom,
                        below,
                        above,
                    ]
                else:
                    b[0] = int(b[0]) + 1
                    b[2] = ts
                    if h_d > b[4]:  # type: ignore[operator]
                        b[4] = h_d
                    if l_d < b[5]:  # type: ignore[operator]
                        b[5] = l_d
                    b[6] = c_d
                    b[7] = b[7] + v_d  # type: ignore[operator]
                    b[8] = b[8] + vc_d  # type: ignore[operator]
                    b[9] = b[9] + vq_d  # type: ignore[operator]
                    b[10] = int(b[10]) + zv_flag
                    b[11] = int(b[11]) + anom
                    b[12] = int(b[12]) + below
                    b[13] = int(b[13]) + above

        csv_digest = csv_hasher.hexdigest()
        if verify_hashes and spec is not None:
            if csv_digest != spec.csv_sha256:
                raise ValueError(
                    f"csv sha256 mismatch for {path}: {csv_digest} != {spec.csv_sha256}"
                )
            if file_rows != spec.rows or file_zero != spec.zero_volume_minutes:
                raise ValueError(
                    f"row/zero mismatch for {path}: ({file_rows},{file_zero}) != "
                    f"({spec.rows},{spec.zero_volume_minutes})"
                )
        file_records.append(
            {
                "rel_path": spec.rel_path if spec is not None else path.name,
                "year_utc": spec.year_utc if spec is not None else None,
                "bytes": file_size,
                "rows": file_rows,
                "zero_volume_minutes": file_zero,
                "sha256": gz_digest,
                "csv_sha256": csv_digest,
            }
        )

    if issues_for_symbol is not None and detected_issues != issues_for_symbol:
        only_det = set(detected_issues) - set(issues_for_symbol)
        only_idx = set(issues_for_symbol) - set(detected_issues)
        reason_diff = [
            k
            for k in set(detected_issues) & set(issues_for_symbol)
            if detected_issues[k] != issues_for_symbol[k]
        ]
        raise ValueError(
            f"issue parity mismatch for {inst_id}: "
            f"only_detected={len(only_det)}, only_index={len(only_idx)}, "
            f"reason_diff={len(reason_diff)}"
        )

    rows_out: list[tuple[object, ...]] = []
    complete_hours = 0
    incomplete_hours = 0
    unlisted_hours = 0
    all_zero_vol_hours = 0
    anomaly_hours = 0
    row_hasher = sha256()

    for hour_ts in range(start_ms, end_ms, HOUR_MS):
        hour_utc = _utc_iso(hour_ts)
        trace_flag = trace_for_symbol.get(hour_ts, "none")
        b = buckets.get(hour_ts)
        if b is None:
            unlisted_hours += 1
            rec: tuple[object, ...] = (
                inst_id,
                hour_ts,
                hour_utc,
                "unlisted",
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
                trace_flag,
                STRICT_ACCESS,
            )
        else:
            cnt = int(b[0])
            zv_m = int(b[10])
            an_m = int(b[11])
            bl_m = int(b[12])
            ab_m = int(b[13])
            if cnt == 60:
                if int(b[1]) != hour_ts or int(b[2]) != hour_ts + 59 * MINUTE_MS:
                    raise ValueError(
                        f"hour boundary alignment error for {(inst_id, hour_utc)}"
                    )
                complete_hours += 1
                all_zv = 1 if zv_m == 60 else 0
                has_an = 1 if an_m > 0 else 0
                all_zero_vol_hours += all_zv
                anomaly_hours += has_an
                rec = (
                    inst_id,
                    hour_ts,
                    hour_utc,
                    "complete",
                    60,
                    _fmt_dec(b[3]),  # type: ignore[arg-type]
                    _fmt_dec(b[4]),  # type: ignore[arg-type]
                    _fmt_dec(b[5]),  # type: ignore[arg-type]
                    _fmt_dec(b[6]),  # type: ignore[arg-type]
                    _fmt_dec(b[7]),  # type: ignore[arg-type]
                    _fmt_dec(b[8]),  # type: ignore[arg-type]
                    _fmt_dec(b[9]),  # type: ignore[arg-type]
                    zv_m,
                    all_zv,
                    an_m,
                    bl_m,
                    ab_m,
                    has_an,
                    trace_flag,
                    STRICT_ACCESS,
                )
            else:
                incomplete_hours += 1
                all_zv = 1 if zv_m == cnt else 0
                has_an = 1 if an_m > 0 else 0
                rec = (
                    inst_id,
                    hour_ts,
                    hour_utc,
                    "incomplete",
                    cnt,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    zv_m,
                    all_zv,
                    an_m,
                    bl_m,
                    ab_m,
                    has_an,
                    trace_flag,
                    STRICT_ACCESS,
                )
        rows_out.append(rec)
        row_hasher.update(_canonical_row_line(rec).encode("utf-8"))

    total_anomalies = total_below_low + total_above_high + total_zero_disagreement
    stats: dict[str, object] = {
        "inst_id": inst_id,
        "first_minute_utc": _utc_iso(first_ts) if first_ts is not None else None,
        "first_minute_ms": first_ts,
        "last_minute_utc": _utc_iso(last_ts) if last_ts is not None else None,
        "last_minute_ms": last_ts,
        "observed_minutes": total_rows,
        "zero_volume_minutes": total_zero_vol,
        "anomaly_minutes": total_anomalies,
        "below_low_minutes": total_below_low,
        "above_high_minutes": total_above_high,
        "zero_disagreement_minutes": total_zero_disagreement,
        "clean_minutes": total_rows - total_zero_vol - total_anomalies,
        "complete_hours": complete_hours,
        "incomplete_hours": incomplete_hours,
        "unlisted_hours": unlisted_hours,
        "all_zero_vol_hours": all_zero_vol_hours,
        "anomaly_hours": anomaly_hours,
        "input_bytes": total_bytes,
        "panel_rows_sha256": row_hasher.hexdigest(),
        "files": file_records,
    }
    return rows_out, stats


def _aggregate_symbol_task(
    payload: tuple[
        str,
        str,
        list[SourceFileSpec],
        dict[int, str],
        dict[int, str],
    ],
) -> tuple[list[tuple[object, ...]], dict[str, object]]:
    source_root_str, inst_id, specs, trace_map, issues_map = payload
    source_root = Path(source_root_str)
    paths = [source_root / s.rel_path for s in specs]
    return aggregate_symbol_from_files(
        inst_id=inst_id,
        file_paths=paths,
        expected_file_specs=specs,
        trace_for_symbol=trace_map,
        issues_for_symbol=issues_map,
        verify_hashes=True,
    )


def _worker_process_entry(
    payload: tuple[
        str,
        str,
        list[SourceFileSpec],
        dict[int, str],
        dict[int, str],
    ],
) -> tuple[list[tuple[object, ...]], dict[str, object]]:
    """Child-process entry point only: enforces strict read-only worker fence."""
    source_root = Path(payload[0])
    activate_fence(source_root=source_root, output_root=None, allow_writes=False)
    return _aggregate_symbol_task(payload)


def _atomic_write_text(path: Path, text: str) -> str:
    """Write text to a sibling staging file and atomically replace target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + ".staging")
    if staging.exists():
        staging.unlink()
    try:
        staging.write_text(text, encoding="utf-8")
        digest = _sha256_file(staging)
        os.replace(staging, path)
        return digest
    except Exception:
        if staging.exists():
            staging.unlink()
        raise


def write_panel_sqlite(
    db_path: Path,
    all_rows: list[tuple[object, ...]],
    meta_pairs: list[tuple[str, str]],
) -> str:
    """Write deterministic SQLite panel via staging + integrity_check + atomic replace."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    staging = db_path.with_name(db_path.name + ".staging")
    if staging.exists():
        staging.unlink()
    conn = sqlite3.connect(str(staging))
    try:
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA page_size = 4096")
        conn.execute(
            """
            CREATE TABLE panel_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID
            """
        )
        conn.execute(
            """
            CREATE TABLE hourly_panel (
                inst_id TEXT NOT NULL,
                hour_ts INTEGER NOT NULL,
                hour_utc TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('complete', 'incomplete', 'unlisted')),
                bar_count INTEGER NOT NULL CHECK (bar_count >= 0 AND bar_count <= 60),
                open TEXT,
                high TEXT,
                low TEXT,
                close TEXT,
                vol TEXT,
                vol_ccy TEXT,
                vol_quote TEXT,
                zero_vol_minutes INTEGER NOT NULL,
                all_zero_vol INTEGER NOT NULL CHECK (all_zero_vol IN (0, 1)),
                anomaly_minutes INTEGER NOT NULL,
                below_low_minutes INTEGER NOT NULL,
                above_high_minutes INTEGER NOT NULL,
                has_anomaly INTEGER NOT NULL CHECK (has_anomaly IN (0, 1)),
                trace_flag TEXT NOT NULL CHECK (
                    trace_flag IN ('none', 'mismatch_positive_different', 'matched_positive_changed')
                ),
                strict_access INTEGER NOT NULL CHECK (strict_access = 0),
                PRIMARY KEY (inst_id, hour_ts)
            ) WITHOUT ROWID
            """
        )
        conn.executemany(
            "INSERT INTO panel_meta(key, value) VALUES (?, ?)",
            sorted(meta_pairs),
        )
        conn.executemany(
            """
            INSERT INTO hourly_panel VALUES (
                ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
            )
            """,
            all_rows,
        )
        conn.execute(
            "CREATE INDEX idx_hourly_panel_hour ON hourly_panel(hour_ts, inst_id)"
        )
        conn.commit()
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if integrity != ("ok",):
            raise ValueError(f"staging SQLite integrity_check failed: {integrity}")
    except Exception:
        conn.close()
        if staging.exists():
            staging.unlink()
        raise
    else:
        conn.close()

    digest = _sha256_file(staging)
    os.replace(staging, db_path)
    return digest


def build_c_p0(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
    workers: int | None = None,
) -> dict[str, object]:
    """Execute full C-P0 17-spot data contract build and deterministic verification."""
    activate_fence(
        source_root=source_root,
        output_root=project_root,
        allow_writes=True,
    )

    anchors = verify_upstream_anchors(source_root)
    specs = load_file_specs(source_root)
    trace_flags = load_trace_flags(source_root)
    issues_by_symbol = load_issue_index(source_root)

    specs_by_symbol: dict[str, list[SourceFileSpec]] = defaultdict(list)
    for s in specs:
        specs_by_symbol[s.inst_id].append(s)
    for inst_id in FROZEN_SPOT_IDS:
        specs_by_symbol[inst_id].sort(key=lambda item: item.year_utc)

    payloads = [
        (
            str(source_root),
            inst_id,
            specs_by_symbol[inst_id],
            {ts: kind for (sym, ts), kind in trace_flags.items() if sym == inst_id},
            issues_by_symbol.get(inst_id, {}),
        )
        for inst_id in FROZEN_SPOT_IDS
    ]

    max_workers = workers if workers is not None else min(8, os.cpu_count() or 4)
    results: list[tuple[list[tuple[object, ...]], dict[str, object]]] = []
    if max_workers <= 1:
        for p in payloads:
            results.append(_aggregate_symbol_task(p))
    else:
        with ProcessPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(_worker_process_entry, payloads))

    all_rows: list[tuple[object, ...]] = []
    symbol_stats: list[dict[str, object]] = []
    global_row_hasher = sha256()

    for rows_sym, stats_sym in results:
        inst_id = str(stats_sym["inst_id"])
        expected = FROZEN_SPOT_MAP[inst_id]
        if stats_sym["first_minute_utc"] != expected.first_minute_utc:
            raise ValueError(
                f"first_minute mismatch for {inst_id}: {stats_sym['first_minute_utc']}"
            )
        if stats_sym["observed_minutes"] != expected.expected_minutes:
            raise ValueError(f"observed_minutes mismatch for {inst_id}")
        if stats_sym["zero_volume_minutes"] != expected.expected_zero_vol:
            raise ValueError(f"zero_volume_minutes mismatch for {inst_id}")
        if stats_sym["anomaly_minutes"] != expected.expected_anomalies:
            raise ValueError(f"anomaly_minutes mismatch for {inst_id}")
        if (
            stats_sym["complete_hours"] != expected.expected_complete_hours
            or stats_sym["incomplete_hours"] != expected.expected_incomplete_hours
            or stats_sym["unlisted_hours"] != expected.expected_unlisted_hours
        ):
            raise ValueError(f"hour breakdown mismatch for {inst_id}")

        for r in rows_sym:
            global_row_hasher.update(_canonical_row_line(r).encode("utf-8"))
        all_rows.extend(rows_sym)
        symbol_stats.append(stats_sym)

    totals = {
        "symbols": len(symbol_stats),
        "excluded_sealed_symbols": EXCLUDED_SEALED_ASSETS,
        "roster_total_symbols": ROSTER_TOTAL_ASSETS,
        "input_files": sum(len(s["files"]) for s in symbol_stats),  # type: ignore[arg-type]
        "input_bytes": sum(int(s["input_bytes"]) for s in symbol_stats),
        "observed_minutes": sum(int(s["observed_minutes"]) for s in symbol_stats),
        "zero_volume_minutes": sum(int(s["zero_volume_minutes"]) for s in symbol_stats),
        "anomaly_minutes": sum(int(s["anomaly_minutes"]) for s in symbol_stats),
        "below_low_minutes": sum(int(s["below_low_minutes"]) for s in symbol_stats),
        "above_high_minutes": sum(int(s["above_high_minutes"]) for s in symbol_stats),
        "zero_disagreement_minutes": sum(
            int(s["zero_disagreement_minutes"]) for s in symbol_stats
        ),
        "clean_minutes": sum(int(s["clean_minutes"]) for s in symbol_stats),
        "grid_hours_per_symbol": GRID_HOURS,
        "grid_cells": len(all_rows),
        "complete_hours": sum(int(s["complete_hours"]) for s in symbol_stats),
        "incomplete_hours": sum(int(s["incomplete_hours"]) for s in symbol_stats),
        "unlisted_hours": sum(int(s["unlisted_hours"]) for s in symbol_stats),
        "all_zero_vol_hours": sum(int(s["all_zero_vol_hours"]) for s in symbol_stats),
        "anomaly_hours": sum(int(s["anomaly_hours"]) for s in symbol_stats),
        "trace_mismatch_positive_different": EXPECTED_TRACE_MISMATCH_DIFF,
        "trace_matched_positive_changed": EXPECTED_TRACE_MATCHED_CHANGED,
    }

    expected_totals = {
        "input_files": EXPECTED_TOTAL_FILES,
        "input_bytes": EXPECTED_TOTAL_BYTES,
        "observed_minutes": EXPECTED_TOTAL_MINUTES,
        "zero_volume_minutes": EXPECTED_TOTAL_ZERO_VOL,
        "anomaly_minutes": EXPECTED_TOTAL_ANOMALIES,
        "below_low_minutes": EXPECTED_BELOW_LOW,
        "above_high_minutes": EXPECTED_ABOVE_HIGH,
        "zero_disagreement_minutes": 0,
        "clean_minutes": EXPECTED_CLEAN_MINUTES,
        "grid_cells": GRID_CELLS,
        "complete_hours": EXPECTED_COMPLETE_HOURS,
        "incomplete_hours": EXPECTED_INCOMPLETE_HOURS,
        "unlisted_hours": EXPECTED_UNLISTED_HOURS,
        "all_zero_vol_hours": EXPECTED_ALL_ZERO_VOL_HOURS,
        "anomaly_hours": EXPECTED_ANOMALY_HOURS,
    }
    for key, exp_val in expected_totals.items():
        if totals[key] != exp_val:
            raise ValueError(
                f"global total mismatch for {key}: {totals[key]} != {exp_val}"
            )

    panel_rows_sha256 = global_row_hasher.hexdigest()
    db_path = project_root / "data/c_p0/hourly_panel.sqlite3"
    meta_pairs = [
        ("disclaimer", DISCLAIMER),
        ("mode", MODE),
        ("project", PROJECT),
        ("stage", STAGE),
        ("zone", ZONE),
        ("strict_access", str(STRICT_ACCESS)),
        ("trials_M_C", "0"),
        ("mf_inherited_M_untouched", "71"),
        ("inner_start_utc", _utc_iso(INNER_START_MS)),
        ("inner_end_utc_exclusive", _utc_iso(INNER_END_MS)),
        ("panel_rows_sha256", panel_rows_sha256),
        ("survivor_bias_disclosure", SURVIVOR_BIAS_DISCLOSURE),
    ]
    db_sha256 = write_panel_sqlite(db_path, all_rows, meta_pairs)

    evidence_dir = project_root / "evidence/c_p0"
    evidence_dir.mkdir(parents=True, exist_ok=True)

    summary_csv_path = evidence_dir / "panel_summary.csv"
    summary_staging = summary_csv_path.with_name(summary_csv_path.name + ".staging")
    if summary_staging.exists():
        summary_staging.unlink()
    try:
        with summary_staging.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(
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
            for s in symbol_stats:
                writer.writerow(
                    [
                        s["inst_id"],
                        s["first_minute_utc"],
                        s["last_minute_utc"],
                        s["observed_minutes"],
                        s["zero_volume_minutes"],
                        s["anomaly_minutes"],
                        s["below_low_minutes"],
                        s["above_high_minutes"],
                        s["clean_minutes"],
                        s["complete_hours"],
                        s["incomplete_hours"],
                        s["unlisted_hours"],
                        s["all_zero_vol_hours"],
                        s["anomaly_hours"],
                        s["input_bytes"],
                        s["panel_rows_sha256"],
                    ]
                )
        summary_csv_sha256 = _sha256_file(summary_staging)
        os.replace(summary_staging, summary_csv_path)
    except Exception:
        if summary_staging.exists():
            summary_staging.unlink()
        raise

    manifest: dict[str, object] = {
        "disclaimer": DISCLAIMER,
        "mode": MODE,
        "project": PROJECT,
        "stage": STAGE,
        "zone": ZONE,
        "strict_access": STRICT_ACCESS,
        "trials_M_C": 0,
        "mf_series_isolated": True,
        "mf_series_M_untouched": 71,
        "returns_or_signals_computed": False,
        "survivor_bias_disclosure": SURVIVOR_BIAS_DISCLOSURE,
        "inner_window": {
            "start_utc": _utc_iso(INNER_START_MS),
            "start_ms": INNER_START_MS,
            "end_utc_exclusive": _utc_iso(INNER_END_MS),
            "end_ms_exclusive": INNER_END_MS,
            "grid_hours_per_symbol": GRID_HOURS,
        },
        "upstream_source_root": str(source_root),
        "upstream_anchors_sha256": anchors,
        "totals": totals,
        "outputs": {
            "hourly_panel_sqlite": {
                "rel_path": "data/c_p0/hourly_panel.sqlite3",
                "bytes": db_path.stat().st_size,
                "sha256": db_sha256,
                "panel_rows_sha256": panel_rows_sha256,
            },
            "panel_summary_csv": {
                "rel_path": "evidence/c_p0/panel_summary.csv",
                "bytes": summary_csv_path.stat().st_size,
                "sha256": summary_csv_sha256,
            },
        },
        "symbols": symbol_stats,
    }

    manifest_path = evidence_dir / "panel_manifest.json"
    manifest_text = (
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    manifest_sha256 = _atomic_write_text(manifest_path, manifest_text)

    sha_path = evidence_dir / "SHA256SUMS.txt"
    sha_lines = [
        f"{db_sha256}  data/c_p0/hourly_panel.sqlite3",
        f"{manifest_sha256}  evidence/c_p0/panel_manifest.json",
        f"{summary_csv_sha256}  evidence/c_p0/panel_summary.csv",
    ]
    _atomic_write_text(sha_path, "\n".join(sha_lines) + "\n")
    return manifest


def main() -> None:
    manifest = build_c_p0()
    print(DISCLAIMER)
    print(
        json.dumps(
            {
                "project": manifest["project"],
                "stage": manifest["stage"],
                "trials_M_C": manifest["trials_M_C"],
                "totals": manifest["totals"],
                "outputs": manifest["outputs"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
