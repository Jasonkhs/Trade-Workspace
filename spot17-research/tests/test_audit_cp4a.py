"""Synthetic and offline security/semantic tests for hardened spot17.audit_cp4a (P2-01/02/03)."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest

from spot17.audit_cp4a import (
    _check_audit_event,
    derive_sustained_halts_from_panel,
    validate_outer_daily_returns_csv,
    validate_sqlite_readonly_uri,
    verify_rfc3161_tsa_offline,
)
from spot17.contract import DEFAULT_PROJECT_ROOT, FROZEN_SPOT_IDS
from spot17.outer_panel import OUTER_DAYS, OUTER_HOURS


def test_audit_fence_blocks_mutations_forbidden_tokens_and_bad_sqlite_uris(
    tmp_path: Path,
) -> None:
    allowed = (tmp_path.resolve(),)

    # P2-01: filesystem mutation events must be blocked
    for ev in (
        "os.remove",
        "os.unlink",
        "os.rename",
        "os.mkdir",
        "os.truncate",
        "shutil.rmtree",
    ):
        with pytest.raises(PermissionError):
            _check_audit_event(ev, (), allowed)

    # P2-01: write open & outside-root read & forbidden zone tokens must be blocked
    with pytest.raises(PermissionError):
        _check_audit_event("open", (str(tmp_path / "x.txt"), "w", 0), allowed)
    with pytest.raises(PermissionError):
        _check_audit_event(
            "open", (str(tmp_path / "buffer" / "x.txt"), "r", 0), allowed
        )
    with pytest.raises(PermissionError):
        _check_audit_event(
            "open", (str(tmp_path.parent / "outside.txt"), "r", 0), allowed
        )

    # Allowed read inside root passes
    _check_audit_event("open", (str(tmp_path / "ok.txt"), "r", 0), allowed)

    # P2-01: SQLite URI parsing requires scheme=file, mode=ro, immutable=1
    db_file = tmp_path / "panel.sqlite3"
    valid_uri = db_file.resolve().as_uri() + "?mode=ro&immutable=1"
    assert validate_sqlite_readonly_uri(valid_uri) == db_file.resolve()

    for bad_uri in (
        str(db_file),
        db_file.resolve().as_uri() + "?mode=ro",
        db_file.resolve().as_uri() + "?mode=rw&immutable=1",
        "file:mode=ro_spoof.sqlite3?mode=rw",
    ):
        with pytest.raises(PermissionError):
            validate_sqlite_readonly_uri(bad_uri)


def test_offline_rfc3161_tsa_verifies_real_receipt_and_rejects_tampering() -> None:
    f02_sha = sha256(
        (DEFAULT_PROJECT_ROOT / "protocol" / "F02-C.json").read_bytes()
    ).hexdigest()
    tsr_bytes = (DEFAULT_PROJECT_ROOT / "evidence" / "c_p4a" / "F02-C.tsr").read_bytes()

    res = verify_rfc3161_tsa_offline(tsr_bytes, f02_sha)
    assert res["pki_status"] == 0
    assert res["imprint_sha256"] == f02_sha
    assert res["gen_time_utc"] == "2026-12-28T14:36:44Z"
    assert res["offline_signature_and_chain_verified"] is True

    # Reject wrong expected hash
    with pytest.raises(ValueError, match="MessageImprint"):
        verify_rfc3161_tsa_offline(tsr_bytes, "0" * 64)

    # Reject tampered byte inside TSA signature
    tampered = bytearray(tsr_bytes)
    tampered[-10] ^= 0xFF
    with pytest.raises(Exception):
        verify_rfc3161_tsa_offline(bytes(tampered), f02_sha)


def test_derive_sustained_halts_from_synthetic_panel() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE hourly_panel (inst_id TEXT, hour_ts INTEGER, status TEXT, all_zero_vol INTEGER)"
    )
    rows = []
    for sym in FROZEN_SPOT_IDS:
        for h in range(OUTER_HOURS):
            if sym == "BTC-USDT" and 100 <= h < 268:
                # 168h halt that resumes before outer end
                rows.append((sym, h, "missing", 1))
            elif sym == "ETH-USDT" and h >= OUTER_HOURS - 168:
                # 168h halt unresumed at outer end
                rows.append((sym, h, "complete", 1))
            else:
                rows.append((sym, h, "complete", 0))
    conn.executemany("INSERT INTO hourly_panel VALUES (?,?,?,?)", rows)
    sustained, unresumed = derive_sustained_halts_from_panel(conn)
    assert sustained == ["BTC-USDT", "ETH-USDT"]
    assert unresumed == ["ETH-USDT"]
    conn.close()


def test_validate_outer_daily_returns_csv_rejects_cold_start_and_gap(
    tmp_path: Path,
) -> None:
    csv_p = tmp_path / "bad.csv"
    zeros = [0.0] * OUTER_DAYS
    lines = [
        "day_utc,C05_1x,C05_2x,BM_EW17_1x,BM_BTC_BH_1x,USDT_CASH_0PCT,USDT_CASH_4PCT"
    ]
    from datetime import date, timedelta

    d0 = date(2025, 11, 21)
    for i in range(OUTER_DAYS):
        val = 0.001 if i == 0 else 0.0
        lines.append(
            f"{(d0 + timedelta(days=i)).isoformat()},{val:.10f},0.0,0.0,0.0,0.0,0.0"
        )
    csv_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cold-start"):
        validate_outer_daily_returns_csv(
            csv_p,
            c05_1x=[0.001] + zeros[1:],
            c05_2x=zeros,
            bm_ew17=zeros,
            bm_btc=zeros,
            cash4_daily_const=0.0,
        )
