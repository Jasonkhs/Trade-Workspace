"""Tests proving the C-P0 audit fence enforces exact whitelist, dir enum, URI, and network rules."""

from __future__ import annotations

import os
from pathlib import Path
import socket

import pytest

from spot17.contract import FROZEN_INNER_FILES, FROZEN_SOURCE_WHITELIST
from spot17.fence import (
    activate_fence,
    deactivate_fence_for_tests,
    inspect_audit_event,
)


@pytest.fixture(autouse=True)
def _cleanup_fence():
    yield
    deactivate_fence_for_tests()


def test_frozen_whitelist_has_exact_71_entries() -> None:
    assert len(FROZEN_INNER_FILES) == 67
    assert len(FROZEN_SOURCE_WHITELIST) == 71
    assert "data/inner/minute/csv/SUI-USDT/2022.csv.gz" not in FROZEN_INNER_FILES
    assert "data/inner/minute/csv/SUI-USDT/2023.csv.gz" in FROZEN_INNER_FILES
    assert "data/inner/minute/csv/BTC-USDT/2022.csv.gz" in FROZEN_INNER_FILES


def test_fence_blocks_forbidden_zones_and_repos(tmp_path: Path) -> None:
    src = tmp_path / "src"
    out = tmp_path / "out"
    src.mkdir()
    out.mkdir()
    activate_fence(source_root=src, output_root=out, allow_writes=True)

    for bad_name in (
        "outer_data.csv",
        "buffer_20261223.csv",
        "forward_live.csv",
        "sealed_archive.bin",
        "okx_V5.0/run.py",
        "okx-v5-multifactor/README.md",
        "morning_audit_outer.json",
    ):
        with pytest.raises(PermissionError):
            open(out / bad_name, "w", encoding="utf-8")


def test_fence_blocks_writes_inside_source_and_outside_output(tmp_path: Path) -> None:
    src = tmp_path / "src"
    out = tmp_path / "out"
    other = tmp_path / "other"
    src.mkdir()
    out.mkdir()
    other.mkdir()
    activate_fence(source_root=src, output_root=out, allow_writes=True)

    with pytest.raises(PermissionError):
        open(src / "tamper.txt", "w", encoding="utf-8")

    with pytest.raises(PermissionError):
        open(other / "escape.txt", "w", encoding="utf-8")

    ok_file = out / "ok.txt"
    with open(ok_file, "w", encoding="utf-8") as f:
        f.write("clean")
    assert ok_file.read_text(encoding="utf-8") == "clean"


def test_fence_enforces_exact_67_plus_4_source_whitelist(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "data/inner/minute/csv/BTC-USDT").mkdir(parents=True)
    (src / "data/inner/minute/csv/SUI-USDT").mkdir(parents=True)
    (src / "data/inner/minute/csv/TAO-USDT").mkdir(parents=True)

    ok_file = src / "data/inner/minute/csv/BTC-USDT/2022.csv.gz"
    ok_file.write_bytes(b"ok")
    bad_sui_2022 = src / "data/inner/minute/csv/SUI-USDT/2022.csv.gz"
    bad_sui_2022.write_bytes(b"unlisted_year")
    bad_btc_extra = src / "data/inner/minute/csv/BTC-USDT/extra.csv.gz"
    bad_btc_extra.write_bytes(b"extra")
    bad_tao = src / "data/inner/minute/csv/TAO-USDT/2022.csv.gz"
    bad_tao.write_bytes(b"nope")

    activate_fence(source_root=src, output_root=None, allow_writes=False)

    assert ok_file.read_bytes() == b"ok"
    for blocked in (bad_sui_2022, bad_btc_extra, bad_tao):
        with pytest.raises(PermissionError):
            blocked.read_bytes()


def test_fence_blocks_directory_enumeration_and_dns_network(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "data/inner/minute/csv").mkdir(parents=True)
    activate_fence(source_root=src, output_root=None, allow_writes=False)

    with pytest.raises(PermissionError):
        os.listdir(src / "data/inner/minute/csv")

    with pytest.raises(PermissionError):
        with os.scandir(src / "data"):
            pass

    for net_event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.connect"):
        with pytest.raises(PermissionError):
            inspect_audit_event(net_event, ("example.com", 443))

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(PermissionError):
            s.connect(("127.0.0.1", 80))
    finally:
        s.close()


def test_fence_sqlite_uri_decoding_handles_hash_percent_and_spoofed_ro(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    proj = tmp_path / "dir#hash%pct"
    src.mkdir()
    proj.mkdir()
    db_file = proj / "panel.sqlite3"
    db_file.write_bytes(b"")

    activate_fence(source_root=src, output_root=None, allow_writes=False)

    # Exact mode=ro URI with # and % encoded is allowed in read-only mode
    ro_uri = f"{db_file.resolve().as_uri()}?mode=ro&immutable=1"
    inspect_audit_event("sqlite3.connect", (ro_uri,))

    # Spoofed query string or read-write URI must be blocked in read-only mode
    for bad_uri in (
        f"{db_file.resolve().as_uri()}?foo=mode=ro",
        f"{db_file.resolve().as_uri()}?mode=rw",
        str(db_file),
    ):
        with pytest.raises(PermissionError):
            inspect_audit_event("sqlite3.connect", (bad_uri,))


def test_fence_blocks_in_source_alias_and_cross_root_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spot17.fence as fence_mod

    src = tmp_path / "src"
    other = tmp_path / "outside"
    target_rel = "data/inner/minute/csv/BTC-USDT/2022.csv.gz"
    target = src / target_rel
    target.parent.mkdir(parents=True)
    target.write_bytes(b"real")
    alias = src / "data/inner/minute/csv/BTC-USDT/alias_not_whitelisted.csv.gz"
    outside_link = other / "escaped.csv.gz"
    other.mkdir()
    outside_link.write_bytes(b"escaped")

    activate_fence(source_root=src, output_root=None, allow_writes=False)

    # Case 1: Logical alias inside source_root resolving to a whitelisted real target must be blocked
    orig_realpath = os.path.realpath

    def fake_realpath_alias(p: str | os.PathLike[str]) -> str:
        if Path(os.path.abspath(os.fspath(p))) == Path(os.path.abspath(alias)):
            return orig_realpath(target)
        return orig_realpath(p)

    monkeypatch.setattr(fence_mod.os.path, "realpath", fake_realpath_alias)
    with pytest.raises(PermissionError, match="non-whitelisted source path"):
        inspect_audit_event("open", (str(alias), "rb", 0))

    # Case 2: Whitelisted logical path inside source_root resolving outside source_root must be blocked
    def fake_realpath_escape(p: str | os.PathLike[str]) -> str:
        if Path(os.path.abspath(os.fspath(p))) == Path(os.path.abspath(target)):
            return orig_realpath(outside_link)
        return orig_realpath(p)

    monkeypatch.setattr(fence_mod.os.path, "realpath", fake_realpath_escape)
    with pytest.raises(PermissionError, match="reparse/symlink escape"):
        inspect_audit_event("open", (str(target), "rb", 0))
