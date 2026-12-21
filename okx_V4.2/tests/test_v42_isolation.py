"""V4.2 隔离层测试：字节锁、WAL/完整性、迁移回滚与场景 6/10/11。

测试先于实现编写。所有文件都落在 pytest 的 basetemp 下；sealed 目录只复制、
不写入，并在每个相关用例中复核其字节哈希未变化。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import isolation as iso  # noqa: E402

SEALED = iso.sealed_database_path()


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _make_legacy_copy(tmp_path: Path) -> Path:
    """把 sealed 库只读复制到临时目录；副本放开写权限，原件保持不动。"""
    target_dir = tmp_path / "legacy"
    target_dir.mkdir()
    target = target_dir / "orders.sqlite3"
    shutil.copy2(SEALED, target)
    os.chmod(target, target.stat().st_mode | stat.S_IWRITE | stat.S_IREAD)
    return target


def _make_app_db(path: Path, rows: int = 5) -> Path:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, payload BLOB)")
    con.executemany(
        "INSERT INTO t(payload) VALUES (?)", [(b"x" * 64,) for _ in range(rows)]
    )
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    return path


@pytest.fixture()
def sealed_copy(tmp_path: Path) -> Path:
    before = _sha256(SEALED)
    copy_path = _make_legacy_copy(tmp_path)
    assert _sha256(SEALED) == before
    return copy_path


@pytest.fixture()
def holder_runtime(tmp_path: Path):
    """启动一个持有字节锁的独立进程，测试结束前确保回收。"""
    script = tmp_path / "hold_lock.py"
    script.write_text(
        textwrap.dedent(
            """
            import os, sys, time
            from pathlib import Path

            sys.path.insert(0, sys.argv[1])
            from runtime.isolation import writer_lock

            lock, ready, release = (Path(p) for p in sys.argv[2:5])
            with writer_lock(lock, owner="holder"):
                ready.write_text(str(os.getpid()))
                while not release.exists():
                    time.sleep(0.02)
            """
        ),
        encoding="utf-8",
    )
    procs: list[subprocess.Popen] = []

    def start(
        lock_path: Path, ready: Path, release: Path, cwd: Path
    ) -> subprocess.Popen:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(script),
                str(ROOT),
                str(lock_path),
                str(ready),
                str(release),
            ],
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        procs.append(proc)
        return proc

    try:
        yield start
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)


def _wait_file(path: Path, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"等待文件超时: {path}")


# ---------------------------------------------------------------------------
# 字节锁
# ---------------------------------------------------------------------------


def test_writer_lock_exclusive_reentrant_rejected_and_reacquirable(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "nested" / "dir" / "writer.lock"
    with iso.writer_lock(lock_path, owner="unit-test") as handle:
        assert handle.pid == os.getpid()
        metadata = iso.lock_info(lock_path)
        assert metadata is not None
        assert metadata["pid"] == os.getpid()
        assert metadata["owner"] == "unit-test"
        assert metadata["backend"] in {"msvcrt", "fcntl"}
        with pytest.raises(RuntimeError):
            with iso.writer_lock(lock_path):
                pass
    with iso.writer_lock(lock_path, owner="second"):
        assert iso.lock_info(lock_path)["owner"] == "second"


def test_writer_lock_blocks_other_thread_until_release(tmp_path: Path) -> None:
    lock_path = tmp_path / "thread.lock"
    ready = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with iso.writer_lock(lock_path, owner="thread-holder"):
                ready.set()
                release.wait(10)
        except BaseException as exc:  # pragma: no cover - 仅失败时进入
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert ready.wait(10)
        with pytest.raises(RuntimeError) as excinfo:
            with iso.writer_lock(lock_path, timeout=0.1):
                pass
        assert "占用" in str(excinfo.value) or "lock" in str(excinfo.value).lower()
    finally:
        release.set()
        thread.join(10)
    assert not errors
    with iso.writer_lock(lock_path):
        pass


def test_writer_lock_conflicts_across_processes_and_directories(
    tmp_path: Path, holder_runtime
) -> None:
    lock_path = tmp_path / "shared" / "account.lock"
    ready = tmp_path / "holder.ready"
    release = tmp_path / "holder.release"
    other_dir = tmp_path / "dashboard-view"
    other_dir.mkdir()
    proc = holder_runtime(lock_path, ready, release, other_dir)
    _wait_file(ready)
    # venv 的 python.exe 可能是启动器，Popen.pid 未必等于子进程内 os.getpid()。
    holder_pid = int(ready.read_text(encoding="utf-8"))
    try:
        with pytest.raises(RuntimeError) as excinfo:
            with iso.writer_lock(lock_path, timeout=0.3):
                pass
        message = str(excinfo.value)
        assert str(holder_pid) in message or "占用" in message
        assert iso.lock_info(lock_path)["pid"] == holder_pid
    finally:
        release.write_text("go", encoding="utf-8")
        proc.communicate(timeout=15)
    assert proc.returncode == 0
    with iso.writer_lock(lock_path, owner="after-holder"):
        pass


def test_posix_lockf_backend_is_used_when_not_windows(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[int] = []

    class FakeFcntl:
        LOCK_EX = 2
        LOCK_NB = 4
        LOCK_UN = 0

        @staticmethod
        def lockf(fd: int, cmd: int, length: int, start: int, whence: int) -> None:
            calls.append(cmd)

    monkeypatch.setattr(iso, "_IS_WINDOWS", False)
    monkeypatch.setattr(iso, "_fcntl", FakeFcntl)
    monkeypatch.setattr(iso, "_msvcrt", None)
    lock_path = tmp_path / "posix.lock"
    with iso.writer_lock(lock_path):
        pass
    assert calls and calls[0] == FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB
    assert calls[-1] == 0  # LOCK_UN


# ---------------------------------------------------------------------------
# WAL 与完整性
# ---------------------------------------------------------------------------


def test_wal_integrity_and_readonly_connection(tmp_path: Path) -> None:
    db = _make_app_db(tmp_path / "wal.sqlite3")
    con = iso.open_writer(db)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        report = iso.integrity_report(db)
        assert report["ok"] is True
        assert iso.refuse_if_corrupt(db)["ok"] is True
    finally:
        con.close()

    reader = iso.connect_readonly(db)
    try:
        assert reader.execute("PRAGMA query_only").fetchone()[0] == 1
        assert reader.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 5
    finally:
        reader.close()


def test_corruption_is_refused_and_file_preserved(tmp_path: Path) -> None:
    db = tmp_path / "healthy.sqlite3"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    con.executemany(
        "INSERT INTO t(v) VALUES (?)", [(f"row-{i}" * 40,) for i in range(200)]
    )
    con.commit()
    con.close()

    with db.open("r+b") as handle:
        handle.seek(4096)
        handle.write(b"\xde\xad\xbe\xef" * 512)
    damaged = _sha256(db)

    with pytest.raises(iso.DatabaseCorrupt):
        iso.refuse_if_corrupt(db)
    report = iso.integrity_report(db)
    assert report["ok"] is False
    assert _sha256(db) == damaged  # 拒启但不删除、不重建

    with pytest.raises(iso.DatabaseCorrupt):
        iso.open_verified(db)


# ---------------------------------------------------------------------------
# 迁移与回滚
# ---------------------------------------------------------------------------


def _initialize_v42(con: sqlite3.Connection) -> None:
    con.execute(
        "CREATE TABLE IF NOT EXISTS v42_exercise_runs "
        "(run_id TEXT PRIMARY KEY, scenario INTEGER NOT NULL, created_at TEXT NOT NULL)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS v42_exercise_events "
        "(event_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL)"
    )
    con.execute(
        "INSERT INTO v42_exercise_runs(run_id, scenario, created_at) VALUES (?, ?, ?)",
        ("run-1", 11, "2026-12-13T00:00:00+00:00"),
    )


def _initialize_then_fail(con: sqlite3.Connection) -> None:
    con.execute("CREATE TABLE v42_should_vanish (x INTEGER)")
    con.execute("INSERT INTO v42_should_vanish VALUES (1)")
    raise RuntimeError("注入迁移失败")


def _initialize_v42_autoincrement(con: sqlite3.Connection) -> None:
    con.execute(
        "CREATE TABLE IF NOT EXISTS v42_autoincrement_items ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)"
    )
    con.execute("INSERT INTO v42_autoincrement_items(name) VALUES ('first')")


def _initialize_v42_autoincrement_and_plain(con: sqlite3.Connection) -> None:
    _initialize_v42_autoincrement(con)
    con.execute("CREATE TABLE plain_audit (x INTEGER)")


def test_created_tables_filters_only_sqlite_sequence() -> None:
    before: set[str] = set()
    after = {"v42_items", "sqlite_sequence", "sqlite_stat1", "plain_audit"}
    assert iso._created_tables(before, after) == [
        "plain_audit",
        "sqlite_stat1",
        "v42_items",
    ]


def test_migrate_allows_autoincrement_sqlite_sequence(sealed_copy: Path) -> None:
    result = iso.migrate(sealed_copy, _initialize_v42_autoincrement)
    assert result["ok"] is True, result
    assert "v42_autoincrement_items" in result["created_tables"]
    assert "sqlite_sequence" not in result["created_tables"]
    assert "sqlite_sequence" in result["sqlite_internal_tables"]

    con = iso.connect_readonly(sealed_copy)
    try:
        names = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "sqlite_sequence" in names
        assert (
            con.execute("SELECT COUNT(*) FROM v42_autoincrement_items").fetchone()[0]
            == 1
        )
    finally:
        con.close()


def test_migrate_still_rejects_non_v42_table_with_autoincrement(
    sealed_copy: Path,
) -> None:
    result = iso.migrate(sealed_copy, _initialize_v42_autoincrement_and_plain)
    assert result["ok"] is False
    assert result["rolled_back"] is True
    assert "v42_ 前缀" in result["error"]
    con = iso.connect_readonly(sealed_copy)
    try:
        names = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        con.close()
    assert "plain_audit" not in names
    assert "v42_autoincrement_items" not in names
    assert "v42_meta" not in names


def test_migrate_creates_v42_tables_and_freezes_legacy(sealed_copy: Path) -> None:
    sealed_hash = _sha256(SEALED)
    before = iso.legacy_snapshot(sealed_copy)
    reads_before = iso.old_reader_check(sealed_copy)

    result = iso.migrate(sealed_copy, _initialize_v42)
    assert result["ok"] is True, result
    assert result["schema_version"] == iso.SCHEMA_VERSION
    assert result["legacy_frozen"] is True
    assert Path(result["backup"]).exists()
    assert result["backup_sha256"] == _sha256(Path(result["backup"]))
    assert result["user_version"] == iso.SCHEMA_VERSION
    assert result["journal_mode"].lower() == "wal"
    assert "v42_exercise_runs" in result["created_tables"]

    after = iso.legacy_snapshot(sealed_copy)
    assert after["tables"] == before["tables"]
    assert after["digest"] == before["digest"]
    reads_after = iso.old_reader_check(sealed_copy)
    assert reads_after["queries"] == reads_before["queries"]
    assert reads_after["table_counts"] == reads_before["table_counts"]
    assert _sha256(SEALED) == sealed_hash

    con = iso.connect_readonly(sealed_copy)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == iso.SCHEMA_VERSION
        names = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"v42_meta", "v42_migrations", "v42_exercise_runs"} <= names
        assert con.execute("SELECT COUNT(*) FROM events").fetchone()[0] > 0
    finally:
        con.close()


def test_migrate_failure_restores_byte_identical_backup(sealed_copy: Path) -> None:
    sealed_hash = _sha256(SEALED)
    source_hash = _sha256(sealed_copy)
    before = iso.legacy_snapshot(sealed_copy)
    reads_before = iso.old_reader_check(sealed_copy)

    result = iso.migrate(sealed_copy, _initialize_then_fail)
    assert result["ok"] is False
    assert result["rolled_back"] is True
    assert result["restored_sha256"] == result["backup_sha256"]
    assert _sha256(sealed_copy) == result["restored_sha256"]
    assert iso.legacy_snapshot(sealed_copy) == before
    reads_after = iso.old_reader_check(sealed_copy)
    assert reads_after["queries"] == reads_before["queries"]
    assert reads_after["table_counts"] == reads_before["table_counts"]
    assert iso.integrity_report(sealed_copy)["ok"] is True

    con = iso.connect_readonly(sealed_copy)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 0
        names = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "v42_should_vanish" not in names
        assert "v42_meta" not in names
    finally:
        con.close()
    assert _sha256(SEALED) == sealed_hash
    assert source_hash != result["backup_sha256"] or source_hash == _sha256(sealed_copy)


def test_migrate_is_idempotent_and_skips_callback(sealed_copy: Path) -> None:
    first = iso.migrate(sealed_copy, _initialize_v42)
    assert first["ok"] is True
    second = iso.migrate(sealed_copy, _initialize_then_fail)
    assert second["ok"] is True
    assert second["already_migrated"] is True
    assert second["backup"] is None
    assert second["backup_sha256"] is None


def test_migrate_refuses_to_write_sealed_directory(tmp_path: Path) -> None:
    before = _sha256(SEALED)
    with pytest.raises(PermissionError):
        iso.migrate(SEALED, _initialize_v42)
    assert _sha256(SEALED) == before
    assert not (SEALED.parent / "backups").exists()


# ---------------------------------------------------------------------------
# 场景 6 / 10 / 11
# ---------------------------------------------------------------------------


def _assert_exercise_ok(result: dict, scenario: int) -> None:
    assert result["scenario"] == scenario
    assert result["ok"] is True, json.dumps(result, ensure_ascii=False, indent=2)
    assert all(check["ok"] for check in result["checks"])
    json.dumps(result, ensure_ascii=False)  # 结果必须可 JSON 序列化


def test_exercise_scenario_6_lock_and_restart(tmp_path: Path) -> None:
    db = _make_app_db(tmp_path / "s6.sqlite3", rows=2)
    result = iso.exercise(db, 6)
    _assert_exercise_ok(result, 6)
    names = {check["name"] for check in result["checks"]}
    assert {
        "second_instance_conflict",
        "single_writer_restart",
        "readonly_dashboard_read",
    } <= names


def test_exercise_scenario_10_disk_full_crash_and_readers(tmp_path: Path) -> None:
    db = _make_app_db(tmp_path / "s10.sqlite3", rows=3)
    result = iso.exercise(db, 10)
    _assert_exercise_ok(result, 10)
    names = {check["name"] for check in result["checks"]}
    assert {
        "concurrent_readonly",
        "disk_full_rollback",
        "midwrite_crash_no_half_row",
        "corrupt_database_refused",
    } <= names


def test_exercise_scenario_11_migrate_rollback_and_old_reads(tmp_path: Path) -> None:
    sealed_hash = _sha256(SEALED)
    work_dir = tmp_path / "drill"
    work_dir.mkdir()
    db = work_dir / "orders.sqlite3"
    shutil.copy2(SEALED, db)
    source_hash = _sha256(db)

    result = iso.exercise(db, 11)
    _assert_exercise_ok(result, 11)
    names = {check["name"] for check in result["checks"]}
    assert {
        "sealed_untouched",
        "legacy_frozen_after_migrate",
        "old_version_reads_match",
        "rollback_hash_identical",
        "failed_migration_left_no_v42_tables",
    } <= names
    assert _sha256(SEALED) == sealed_hash
    assert _sha256(db) == source_hash


def test_exercise_rejects_sealed_or_unknown_scenario(tmp_path: Path) -> None:
    with pytest.raises(PermissionError):
        iso.exercise(SEALED, 11)
    db = _make_app_db(tmp_path / "tiny.sqlite3", rows=1)
    with pytest.raises(ValueError):
        iso.exercise(db, 99)
