"""Read-only outer encrypted .m1 aggregator & stitched warmup+outer loader for C-P4A."""

from __future__ import annotations

from compression import zstd
import csv
import ctypes
from ctypes import wintypes
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from .backtest import PanelDataset, build_dataset_from_arrays
from .contract import (
    DEFAULT_PROJECT_ROOT,
    DEFAULT_SOURCE_ROOT,
    DISCLAIMER,
    FROZEN_SPOT_IDS,
    HOUR_MS,
    INNER_START_MS,
    MINUTE_MS,
    MODE,
    STRICT_ACCESS,
)
from .protocol import DELAY_MINUTES

DAY_MS = 86_400_000
OUTER_START_MS = 1763683200000  # 2025-11-21T00:00:00.000Z (Friday)
OUTER_END_MS = 1797984000000  # 2026-12-23T00:00:00.000Z (exclusive)
OUTER_DAYS = 397
OUTER_HOURS = OUTER_DAYS * 24  # 9,528
OUTER_GRID_CELLS = len(FROZEN_SPOT_IDS) * OUTER_HOURS  # 161,976
OUTER_MIDPOINT_MS = 1780876800000  # 2026-06-08T00:00:00.000Z (Monday)
OUTER_WARMUP_DAYS = 100  # 2,400 complete inner hours (>= 2,160h & >= 91 daily closes)
SUSTAINED_HALT_HOURS = 168  # 7 consecutive days

OUTER_PANEL_REL = "data/c_p4a/outer_hourly_panel.sqlite3"
OUTER_SLICES_REL = "data/c_p4a/outer_rebalance_slices.sqlite3"

MORNING_WEEKLY_REL = "data/quality/morning_weekly.tsv"
MORNING_WEEKLY_SHA256 = (
    "b14c79e12ef0dfb2daa41d438f00614c1af0c43899a4e38507b6cd94de779b47"
)
UPSTREAM_FORM_PIN = "2c9c50888ddfecede9d2e8c13b3f7c14a1b8f3a1907a513e8f4dd652d42bad53"
M1_FORMAT = "okx_trade_1m_v1"
M1_MAGIC = b"MF02M1\x01"

TARGET_MINUTE_OFFSETS_MS: frozenset[int] = frozenset(
    d * MINUTE_MS for d in DELAY_MINUTES
)

OUTER_PANEL_SCHEMA_SQL = """
CREATE TABLE panel_meta (
    key TEXT PRIMARY KEY NOT NULL,
    value TEXT NOT NULL
);

CREATE TABLE hourly_panel (
    inst_id TEXT NOT NULL,
    hour_ts INTEGER NOT NULL,
    hour_utc TEXT NOT NULL,
    status TEXT NOT NULL,
    bar_count INTEGER NOT NULL,
    open TEXT,
    high TEXT,
    low TEXT,
    close TEXT,
    vol TEXT,
    vol_ccy TEXT,
    vol_quote TEXT,
    zero_vol_minutes INTEGER NOT NULL,
    all_zero_vol INTEGER NOT NULL,
    anomaly_minutes INTEGER NOT NULL,
    below_low_minutes INTEGER NOT NULL,
    above_high_minutes INTEGER NOT NULL,
    has_anomaly INTEGER NOT NULL,
    strict_access INTEGER NOT NULL,
    PRIMARY KEY (inst_id, hour_ts)
) WITHOUT ROWID;
"""

OUTER_SLICE_SCHEMA_SQL = """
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


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _canonical_encoded(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def _packet_key(name: str, key: Any) -> str:
    return _sha256_bytes(_canonical_encoded([UPSTREAM_FORM_PIN, name, key]))


def _dpapi_unprotect(data: bytes, binding: bytes) -> bytes:
    if not data or not binding:
        raise ValueError("empty DPAPI payload or binding")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt.CryptUnprotectData
    ptr = ctypes.POINTER(_DataBlob)
    fn.argtypes = [
        ptr,
        ctypes.c_void_p,
        ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ptr,
    ]
    fn.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p

    src_buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    ent_buf = (ctypes.c_ubyte * len(binding)).from_buffer_copy(binding)
    src = _DataBlob(len(data), src_buf)
    ent = _DataBlob(len(binding), ent_buf)
    dest = _DataBlob()
    if not fn(
        ctypes.byref(src),
        None,
        ctypes.byref(ent),
        None,
        None,
        1,
        ctypes.byref(dest),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        kernel.LocalFree(dest.data)


def _dpapi_protect_for_tests(data: bytes, binding: bytes) -> bytes:
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt.CryptProtectData
    ptr = ctypes.POINTER(_DataBlob)
    fn.argtypes = [
        ptr,
        ctypes.c_void_p,
        ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ptr,
    ]
    fn.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p

    src_buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    ent_buf = (ctypes.c_ubyte * len(binding)).from_buffer_copy(binding)
    src = _DataBlob(len(data), src_buf)
    ent = _DataBlob(len(binding), ent_buf)
    dest = _DataBlob()
    if not fn(
        ctypes.byref(src),
        None,
        ctypes.byref(ent),
        None,
        None,
        1,
        ctypes.byref(dest),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        kernel.LocalFree(dest.data)


def unpack_outer_m1_bytes(
    payload: bytes, identity: dict[str, Any]
) -> tuple[list[list[str]], str]:
    """Verify header digest, DPAPI-unprotect, zstd-decompress, and verify rows_sha256."""
    offset = len(M1_MAGIC) + 32
    if len(payload) <= offset:
        raise ValueError("truncated .m1 shard payload")
    protected = payload[offset:]
    expected_hdr = M1_MAGIC + bytes.fromhex(_sha256_bytes(protected))
    if payload[:offset] != expected_hdr:
        raise ValueError(f"header SHA-256 mismatch for shard {identity}")
    key = _packet_key(M1_FORMAT, identity)
    binding = _canonical_encoded([UPSTREAM_FORM_PIN, identity["zone"], key])
    compressed = _dpapi_unprotect(protected, binding)
    raw = zstd.decompress(compressed)
    obj = json.loads(raw.decode("utf-8"))
    if obj.get("id") != identity or _canonical_encoded(obj) != raw:
        raise ValueError(f"shard identity or canonical encoding mismatch: {identity}")
    columns = obj["columns"]
    if len(columns) != 9:
        raise ValueError(f"unexpected .m1 column count: {len(columns)}")
    t = int(identity["start"]) - MINUTE_MS
    ts_col: list[str] = []
    for step in columns[0]:
        if type(step) is not int or step <= 0:
            raise ValueError(f"invalid minute delta in {identity}: {step}")
        t += step * MINUTE_MS
        ts_col.append(str(t))
    rebuilt_cols = [ts_col] + columns[1:]
    rows = [list(r) for r in zip(*rebuilt_cols, strict=True)]
    if _sha256_bytes(_canonical_encoded(rows)) != obj["rows_sha256"]:
        raise ValueError(f"rows_sha256 mismatch for shard {identity}")
    return rows, obj["rows_sha256"]


def _ms_to_iso_utc(ts_ms: int) -> str:
    from datetime import datetime, timezone

    return (
        datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def compute_outer_panel_rows_sha256(conn: sqlite3.Connection) -> tuple[int, str]:
    h = sha256()
    count = 0
    cur = conn.execute(
        "SELECT inst_id, hour_ts, hour_utc, status, bar_count, open, high, low, close, "
        "vol, vol_ccy, vol_quote, zero_vol_minutes, all_zero_vol, anomaly_minutes, "
        "below_low_minutes, above_high_minutes, has_anomaly, strict_access "
        "FROM hourly_panel ORDER BY inst_id, hour_ts"
    )
    for row in cur:
        line = "\t".join("" if v is None else str(v) for v in row) + "\n"
        h.update(line.encode("utf-8"))
        count += 1
    return count, h.hexdigest()


def compute_outer_slices_rows_sha256(conn: sqlite3.Connection) -> tuple[int, str]:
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


def build_outer_panel_and_slices(
    *,
    source_root: Path = DEFAULT_SOURCE_ROOT,
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> dict[str, Any]:
    """Read-only decrypt & aggregate ONLY the 17 frozen spot symbols' outer .m1 shards."""
    weekly_path = source_root / MORNING_WEEKLY_REL
    weekly_bytes = weekly_path.read_bytes()
    if _sha256_bytes(weekly_bytes) != MORNING_WEEKLY_SHA256:
        raise ValueError("morning_weekly.tsv SHA-256 mismatch")

    frozen_set = set(FROZEN_SPOT_IDS)
    shards_by_symbol: dict[str, list[dict[str, str]]] = {s: [] for s in FROZEN_SPOT_IDS}
    with weekly_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            if row["zone"] == "outer" and row["instId"] in frozen_set:
                # Strict guard: never touch buffer or forward paths
                rel_p = row["path"].replace("\\", "/")
                if not rel_p.startswith("data/sealed/outer/minute/trade/"):
                    raise PermissionError(f"non-outer shard path blocked: {rel_p}")
                shards_by_symbol[row["instId"]].append(row)

    total_shards = sum(len(v) for v in shards_by_symbol.values())
    if total_shards != len(FROZEN_SPOT_IDS) * 57:
        raise ValueError(
            f"unexpected outer shard count for 17 spots: {total_shards} != {len(FROZEN_SPOT_IDS) * 57}"
        )

    panel_rows: list[tuple[Any, ...]] = []
    slice_rows: list[tuple[Any, ...]] = []
    symbol_stats: dict[str, dict[str, Any]] = {}
    dec_zero = Decimal("0")

    for inst_id in FROZEN_SPOT_IDS:
        shards = sorted(shards_by_symbol[inst_id], key=lambda r: r["start_utc"])
        # Group outer 1m rows by hour index [0, OUTER_HOURS)
        hour_buckets: list[list[list[str]]] = [[] for _ in range(OUTER_HOURS)]
        obs_minutes = 0
        prev_ts = OUTER_START_MS - MINUTE_MS

        for sh in shards:
            from datetime import datetime, timezone

            start_ms = int(
                datetime.fromisoformat(sh["start_utc"].replace("Z", "+00:00"))
                .astimezone(timezone.utc)
                .timestamp()
                * 1000
            )
            stop_ms = int(
                datetime.fromisoformat(sh["stop_utc"].replace("Z", "+00:00"))
                .astimezone(timezone.utc)
                .timestamp()
                * 1000
            )
            if not (OUTER_START_MS <= start_ms < stop_ms <= OUTER_END_MS):
                raise ValueError(f"shard out of outer bounds: {sh}")
            shard_path = source_root / sh["path"]
            payload = shard_path.read_bytes()
            if _sha256_bytes(payload) != sh["sha256"]:
                raise ValueError(f"outer shard SHA-256 mismatch: {sh['path']}")
            identity = {
                "zone": "outer",
                "kind": "trade",
                "instrument": inst_id,
                "start": start_ms,
                "stop": stop_ms,
            }
            rows, _ = unpack_outer_m1_bytes(payload, identity)
            if len(rows) != int(sh["rows"]):
                raise ValueError(
                    f"outer shard row count mismatch for {sh['path']}: "
                    f"{len(rows)} != {sh['rows']}"
                )
            for rec in rows:
                ts = int(rec[0])
                if ts <= prev_ts or ts < OUTER_START_MS or ts >= OUTER_END_MS:
                    raise ValueError(f"invalid outer timestamp {ts} in {sh['path']}")
                if rec[8] != "1":
                    raise ValueError(f"unconfirmed outer bar at {ts} in {sh['path']}")
                prev_ts = ts
                obs_minutes += 1
                hi = (ts - OUTER_START_MS) // HOUR_MS
                hour_buckets[hi].append(rec)

                mod_day = (ts - OUTER_START_MS) % DAY_MS
                if mod_day in TARGET_MINUTE_OFFSETS_MS:
                    day_ts = ts - mod_day
                    delay_min = mod_day // MINUTE_MS
                    slice_rows.append(
                        (
                            inst_id,
                            day_ts,
                            delay_min,
                            ts,
                            rec[1],
                            rec[2],
                            rec[3],
                            rec[4],
                            rec[5],
                            rec[6],
                            rec[7],
                        )
                    )

        complete_h = 0
        incomplete_h = 0
        missing_h = 0
        zero_vol_m_tot = 0
        all_zero_h = 0
        anom_m_tot = 0
        anom_h = 0
        max_consec_untradeable = 0
        curr_consec_untradeable = 0
        unresumed_at_end_hours = 0

        for hi in range(OUTER_HOURS):
            h_ts = OUTER_START_MS + hi * HOUR_MS
            h_utc = _ms_to_iso_utc(h_ts)
            bars = hour_buckets[hi]
            bc = len(bars)

            if bc == 0:
                missing_h += 1
                curr_consec_untradeable += 1
                if curr_consec_untradeable > max_consec_untradeable:
                    max_consec_untradeable = curr_consec_untradeable
                panel_rows.append(
                    (
                        inst_id,
                        h_ts,
                        h_utc,
                        "missing",
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        0,
                        1,
                        0,
                        0,
                        0,
                        0,
                        STRICT_ACCESS,
                    )
                )
                continue

            zv = 0
            bl = 0
            ah = 0
            vol_sum = dec_zero
            vccy_sum = dec_zero
            vquote_sum = dec_zero
            high_max: Decimal | None = None
            low_min: Decimal | None = None

            for b in bars:
                h_d = Decimal(b[2])
                l_d = Decimal(b[3])
                v_d = Decimal(b[5])
                vc_d = Decimal(b[6])
                vq_d = Decimal(b[7])
                if high_max is None or h_d > high_max:
                    high_max = h_d
                if low_min is None or l_d < low_min:
                    low_min = l_d
                vol_sum += v_d
                vccy_sum += vc_d
                vquote_sum += vq_d
                if v_d == dec_zero and vc_d == dec_zero and vq_d == dec_zero:
                    zv += 1
                elif v_d > dec_zero:
                    if vq_d < l_d * v_d:
                        bl += 1
                    elif vq_d > h_d * v_d:
                        ah += 1

            azv = 1 if zv == bc else 0
            am = bl + ah
            ha = 1 if am > 0 else 0
            zero_vol_m_tot += zv
            anom_m_tot += am
            if azv:
                all_zero_h += 1
            if ha:
                anom_h += 1

            if bc == 60:
                complete_h += 1
                status = "complete"
                op_s = bars[0][1]
                hi_s = str(high_max)
                lo_s = str(low_min)
                cl_s = bars[-1][4]
                v_s = str(vol_sum)
                vc_s = str(vccy_sum)
                vq_s = str(vquote_sum)
            else:
                incomplete_h += 1
                status = "incomplete"
                op_s = hi_s = lo_s = cl_s = v_s = vc_s = vq_s = None

            if status != "complete" or azv == 1:
                curr_consec_untradeable += 1
                if curr_consec_untradeable > max_consec_untradeable:
                    max_consec_untradeable = curr_consec_untradeable
            else:
                curr_consec_untradeable = 0

            panel_rows.append(
                (
                    inst_id,
                    h_ts,
                    h_utc,
                    status,
                    bc,
                    op_s,
                    hi_s,
                    lo_s,
                    cl_s,
                    v_s,
                    vc_s,
                    vq_s,
                    zv,
                    azv,
                    am,
                    bl,
                    ah,
                    ha,
                    STRICT_ACCESS,
                )
            )

        unresumed_at_end_hours = curr_consec_untradeable
        symbol_stats[inst_id] = {
            "observed_minutes": obs_minutes,
            "missing_minutes": OUTER_HOURS * 60 - obs_minutes,
            "complete_hours": complete_h,
            "incomplete_hours": incomplete_h,
            "missing_hours": missing_h,
            "zero_volume_minutes": zero_vol_m_tot,
            "all_zero_vol_hours": all_zero_h,
            "anomaly_minutes": anom_m_tot,
            "anomaly_hours": anom_h,
            "max_consecutive_untradeable_hours": max_consec_untradeable,
            "unresumed_at_outer_end_hours": unresumed_at_end_hours,
            "sustained_halt_triggered": max_consec_untradeable >= SUSTAINED_HALT_HOURS,
            "unresumed_sustained_halt_at_end": (
                unresumed_at_end_hours >= SUSTAINED_HALT_HOURS
            ),
        }

    # Publish outer_hourly_panel.sqlite3 atomically
    out_panel = project_root / OUTER_PANEL_REL
    out_panel.parent.mkdir(parents=True, exist_ok=True)
    panel_staging = out_panel.with_suffix(".sqlite3.staging")
    if panel_staging.exists():
        panel_staging.unlink()

    pconn = sqlite3.connect(str(panel_staging))
    try:
        pconn.executescript(OUTER_PANEL_SCHEMA_SQL)
        pconn.executemany(
            "INSERT INTO hourly_panel VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            panel_rows,
        )
        p_count, p_rows_sha = compute_outer_panel_rows_sha256(pconn)
        pconn.executemany(
            "INSERT INTO panel_meta VALUES (?, ?)",
            [
                ("disclaimer", DISCLAIMER),
                ("mode", MODE),
                ("stage", "C-P4A"),
                ("zone", "outer"),
                ("strict_access", str(STRICT_ACCESS)),
                ("outer_start_ms", str(OUTER_START_MS)),
                ("outer_end_ms", str(OUTER_END_MS)),
                ("row_count", str(p_count)),
                ("rows_sha256", p_rows_sha),
                ("morning_weekly_sha256", MORNING_WEEKLY_SHA256),
            ],
        )
        pconn.commit()
        ic = pconn.execute("PRAGMA integrity_check").fetchone()
        if not ic or ic[0] != "ok":
            raise RuntimeError(f"outer panel integrity_check failed: {ic}")
    finally:
        pconn.close()
    os.replace(panel_staging, out_panel)

    # Publish outer_rebalance_slices.sqlite3 atomically
    slice_rows.sort(key=lambda r: (r[0], r[1], r[2]))
    out_slices = project_root / OUTER_SLICES_REL
    slices_staging = out_slices.with_suffix(".sqlite3.staging")
    if slices_staging.exists():
        slices_staging.unlink()

    sconn = sqlite3.connect(str(slices_staging))
    try:
        sconn.executescript(OUTER_SLICE_SCHEMA_SQL)
        sconn.executemany(
            "INSERT INTO rebalance_slices VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            slice_rows,
        )
        s_count, s_rows_sha = compute_outer_slices_rows_sha256(sconn)
        sconn.executemany(
            "INSERT INTO slice_meta VALUES (?, ?)",
            [
                ("disclaimer", DISCLAIMER),
                ("mode", MODE),
                ("stage", "C-P4A"),
                ("zone", "outer"),
                ("strict_access", str(STRICT_ACCESS)),
                ("delay_minutes", ",".join(str(d) for d in DELAY_MINUTES)),
                ("row_count", str(s_count)),
                ("rows_sha256", s_rows_sha),
            ],
        )
        sconn.commit()
        ic2 = sconn.execute("PRAGMA integrity_check").fetchone()
        if not ic2 or ic2[0] != "ok":
            raise RuntimeError(f"outer slices integrity_check failed: {ic2}")
    finally:
        sconn.close()
    os.replace(slices_staging, out_slices)

    return {
        "outer_panel": {
            "path": OUTER_PANEL_REL,
            "row_count": p_count,
            "rows_sha256": p_rows_sha,
            "file_sha256": _sha256_bytes(out_panel.read_bytes()),
        },
        "outer_slices": {
            "path": OUTER_SLICES_REL,
            "row_count": s_count,
            "rows_sha256": s_rows_sha,
            "file_sha256": _sha256_bytes(out_slices.read_bytes()),
        },
        "total_shards_verified": total_shards,
        "symbol_stats": symbol_stats,
    }


def load_stitched_outer_dataset(
    *,
    project_root: Path = DEFAULT_PROJECT_ROOT,
    warmup_days: int = OUTER_WARMUP_DAYS,
) -> PanelDataset:
    """Stitch last warmup_days of verified inner panel + all 397 outer days (zero buffer)."""
    if warmup_days < 91:
        raise ValueError("warmup_days must be >= 91 for C05 90d momentum + 2,160h rule")
    symbols = FROZEN_SPOT_IDS
    sym_to_idx = {s: i for i, s in enumerate(symbols)}
    n_sym = len(symbols)

    start_ms = OUTER_START_MS - warmup_days * DAY_MS
    if start_ms < INNER_START_MS:
        raise ValueError("warmup_days extends before INNER_START_MS")
    total_hours = (warmup_days + OUTER_DAYS) * 24

    status = [["missing"] * total_hours for _ in range(n_sym)]
    open_dec: list[list[Decimal | None]] = [[None] * total_hours for _ in range(n_sym)]
    close_dec: list[list[Decimal | None]] = [[None] * total_hours for _ in range(n_sym)]
    vol_quote_flt = [[0.0] * total_hours for _ in range(n_sym)]
    all_zero_vol = [[1] * total_hours for _ in range(n_sym)]
    has_anomaly = [[0] * total_hours for _ in range(n_sym)]

    # 1. Load strictly < OUTER_START_MS warmup tail from verified C-P0 inner panel
    inner_path = project_root / "data" / "c_p0" / "hourly_panel.sqlite3"
    iconn = sqlite3.connect(
        inner_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        cur = iconn.execute(
            "SELECT inst_id, hour_ts, status, open, close, vol_quote, "
            "all_zero_vol, has_anomaly FROM hourly_panel "
            "WHERE hour_ts >= ? AND hour_ts < ?",
            (start_ms, OUTER_START_MS),
        )
        for inst_id, hour_ts, st, op, cl, vq, azv, anom in cur:
            si = sym_to_idx[inst_id]
            hi = (hour_ts - start_ms) // HOUR_MS
            status[si][hi] = st
            if op is not None:
                open_dec[si][hi] = Decimal(op)
            if cl is not None:
                close_dec[si][hi] = Decimal(cl)
            if vq is not None:
                vol_quote_flt[si][hi] = float(vq)
            all_zero_vol[si][hi] = int(azv)
            has_anomaly[si][hi] = int(anom)
    finally:
        iconn.close()

    # 2. Load [OUTER_START_MS, OUTER_END_MS) from outer_hourly_panel.sqlite3
    outer_path = project_root / OUTER_PANEL_REL
    oconn = sqlite3.connect(
        outer_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        cur = oconn.execute(
            "SELECT inst_id, hour_ts, status, open, close, vol_quote, "
            "all_zero_vol, has_anomaly FROM hourly_panel"
        )
        for inst_id, hour_ts, st, op, cl, vq, azv, anom in cur:
            si = sym_to_idx[inst_id]
            hi = (hour_ts - start_ms) // HOUR_MS
            status[si][hi] = st
            if op is not None:
                open_dec[si][hi] = Decimal(op)
            if cl is not None:
                close_dec[si][hi] = Decimal(cl)
            if vq is not None:
                vol_quote_flt[si][hi] = float(vq)
            all_zero_vol[si][hi] = int(azv)
            has_anomaly[si][hi] = int(anom)
    finally:
        oconn.close()

    # 3. Load outer 1m rebalance slices
    slices: dict[tuple[int, int, int], tuple[Decimal, float, Decimal, float]] = {}
    slice_path = project_root / OUTER_SLICES_REL
    sconn = sqlite3.connect(
        slice_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )
    try:
        for inst_id, day_ts, delay_min, op, vq in sconn.execute(
            "SELECT inst_id, day_ts, delay_min, open, vol_quote FROM rebalance_slices"
        ):
            si = sym_to_idx[inst_id]
            op_d = Decimal(op)
            vq_d = Decimal(vq)
            slices[(si, int(day_ts), int(delay_min))] = (
                op_d,
                float(op_d),
                vq_d,
                float(vq_d),
            )
    finally:
        sconn.close()

    return build_dataset_from_arrays(
        symbols=symbols,
        start_ms=start_ms,
        total_hours=total_hours,
        status=status,
        open_dec=open_dec,
        close_dec=close_dec,
        vol_quote_flt=vol_quote_flt,
        all_zero_vol=all_zero_vol,
        has_anomaly=has_anomaly,
        rebalance_slices=slices,
    )
