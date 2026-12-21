"""OKX V4.2 隔离层：跨目录字节锁、SQLite 完整性与迁移回滚。

本模块只使用 Python 3.12 标准库，不访问网络、密钥、账户或原始运行目录。
公开接口：

- ``writer_lock(lock_path, *, timeout=0.0, owner=None)``
  跨进程、跨目录的写者互斥；冲突抛 ``RuntimeError``（``LockConflict``）。
- ``lock_info(lock_path)``：读取锁文件中的持有者证据。
- ``open_writer`` / ``connect_readonly`` / ``open_verified`` /
  ``integrity_report`` / ``refuse_if_corrupt``：WAL、只读与完整性。
- ``create_backup`` / ``migrate`` / ``restore_backup``：迁移、备份与回滚。
- ``legacy_snapshot`` / ``old_reader_check``：旧表冻结与旧版实际查询核对。
- ``exercise(db, scenario)``：真实执行场景 6/10/11，返回可 JSON 化证据。

约定：所有写入目标都先经过 sealed 目录保护；迁移只允许新增 ``v42_`` 前缀表。
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import errno
import hashlib
import json
import math
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import quote

SCHEMA_VERSION = 42
LOCK_MAGIC = "okx-v42-writer-lock/1"
LEGACY_LOCK_BYTES = 1
# SQLite 为 AUTOINCREMENT 自动创建的内建表。它没有业务语义，迁移校验时
# 只放行这一张表；其他非 v42_ 前缀的新表仍必须拒绝。
SQLITE_INTERNAL_TABLES = frozenset({"sqlite_sequence"})

_IS_WINDOWS = os.name == "nt"
try:  # Windows 字节锁
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - 非 Windows 平台
    _msvcrt = None
try:  # POSIX 记录锁
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows 平台
    _fcntl = None

# 同进程内先用注册表挡住重复持锁：POSIX 记录锁按进程生效，单靠 fcntl
# 无法让同一进程的两个线程互相冲突。
_REGISTRY: dict[str, str] = {}
_REGISTRY_LOCK = threading.Lock()

_CONTENTION_ERRNOS = {
    errno.EACCES,
    errno.EAGAIN,
    errno.EDEADLK,
    getattr(errno, "EDEADLOCK", errno.EDEADLK),
}


class LockConflict(RuntimeError):
    """锁已被其他进程或线程占用。"""


class LockError(RuntimeError):
    """锁文件无法打开或底层系统调用失败。"""


class DatabaseCorrupt(RuntimeError):
    """数据库完整性检查失败；调用方必须拒启并保留原文件。"""


class MigrationError(RuntimeError):
    """迁移失败，异常信息中带有回滚证据。"""


class _MigrationFailure(RuntimeError):
    """迁移过程内部校验失败，触发回滚。"""


@dataclasses.dataclass
class LockHandle:
    """一次成功持锁的凭据，供日志与证据引用。"""

    path: str
    pid: int
    owner: str | None
    token: str
    acquired_at: str
    backend: str
    metadata_written: bool
    # Windows 字节锁必须由“取得锁的同一个句柄”释放，因此保留 fd 不公开。
    fd: int = dataclasses.field(default=-1, repr=False, compare=False)

    def as_dict(self) -> dict[str, Any]:
        payload = dataclasses.asdict(self)
        payload.pop("fd", None)
        return payload


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str) -> str:
    """按字节计算文件 SHA-256。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical(value: Any) -> Any:
    """把 SQLite 值变成稳定、可 JSON 化的结构。"""
    if isinstance(value, bytes):
        return {"__blob_b64__": base64.b64encode(value).decode("ascii")}
    if isinstance(value, float):
        if math.isnan(value):
            return {"__float__": "nan"}
        if math.isinf(value):
            return {"__float__": "inf" if value > 0 else "-inf"}
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _resolve(path: Path | str) -> Path:
    return Path(path).expanduser().resolve()


def _sealed_guard(path: Path | str) -> None:
    """禁止任何写入落进名为 sealed 的目录（含其子目录）。"""
    parents = [part.lower() for part in _resolve(path).parts[:-1]]
    if "sealed" in parents:
        raise PermissionError(f"禁止写入 sealed 目录: {_resolve(path)}")


def _make_writable(path: Path | str) -> None:
    """把复制出来的临时副本改为可写；sealed 原件不经过这里。"""
    target = Path(path)
    try:
        mode = target.stat().st_mode
        os.chmod(target, mode | stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def sealed_database_path() -> Path:
    """定位只读 sealed 库，兼容 build 与部署两种目录布局。

    优先读取环境变量 ``OKX_V42_SEALED_DB``（文件）或
    ``OKX_V42_SEALED_DIR``（目录），否则从本文件的各级祖先目录中查找
    ``sealed/orders.sqlite3`` 或 ``okx_V4.2_evidence/sealed/orders.sqlite3``。
    因此 ``...\\okx_V4.2_evidence\\build\\runtime`` 与
    ``...\\okx_V4.2\\runtime`` 都能找到同一份
    ``...\\okx_V4.2_evidence\\sealed``。
    """
    override_db = os.environ.get("OKX_V42_SEALED_DB")
    if override_db:
        candidate = Path(override_db).expanduser()
        if candidate.is_file():
            return candidate.resolve()
        raise FileNotFoundError(f"OKX_V42_SEALED_DB 指向的文件不存在: {candidate}")
    override_dir = os.environ.get("OKX_V42_SEALED_DIR")
    if override_dir:
        candidate = Path(override_dir).expanduser() / "orders.sqlite3"
        if candidate.is_file():
            return candidate.resolve()
        raise FileNotFoundError(
            f"OKX_V42_SEALED_DIR 下缺少 orders.sqlite3: {candidate}"
        )

    searched: list[Path] = []
    for base in Path(__file__).resolve().parents:
        for candidate in (base / "sealed", base / "okx_V4.2_evidence" / "sealed"):
            if candidate in searched:
                continue
            searched.append(candidate)
            database = candidate / "orders.sqlite3"
            if database.is_file():
                return database.resolve()
    raise FileNotFoundError(
        "未找到 sealed/orders.sqlite3；已查找: " + ", ".join(map(str, searched))
    )


def _readonly_uri(path: Path) -> str:
    return f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"


def _read_json(path: Path | str) -> Any | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _wait_file(path: Path | str, timeout: float) -> bool:
    target = Path(path)
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if target.exists():
            return True
        time.sleep(0.02)
    return target.exists()


# ---------------------------------------------------------------------------
# 跨目录字节锁
# ---------------------------------------------------------------------------


def _path_key(path: Path) -> str:
    return str(path.resolve())


def _acquire_os_lock(fd: int) -> None:
    if _IS_WINDOWS:
        if _msvcrt is None:  # pragma: no cover - 仅在异常环境触发
            raise LockError("当前 Python 缺少 msvcrt，无法使用 Windows 字节锁")
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, LEGACY_LOCK_BYTES)
        return
    if _fcntl is None:  # pragma: no cover - 仅在异常环境触发
        raise LockError("当前 Python 缺少 fcntl，无法使用 POSIX 记录锁")
    _fcntl.lockf(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB, LEGACY_LOCK_BYTES, 0, os.SEEK_SET)


def _release_os_lock(fd: int) -> None:
    if _IS_WINDOWS:
        if _msvcrt is None:  # pragma: no cover
            return
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, LEGACY_LOCK_BYTES)
        return
    if _fcntl is None:  # pragma: no cover
        return
    _fcntl.lockf(fd, _fcntl.LOCK_UN, LEGACY_LOCK_BYTES, 0, os.SEEK_SET)


def _is_contention(exc: OSError) -> bool:
    if getattr(exc, "winerror", None) == 33:  # ERROR_LOCK_VIOLATION
        return True
    return exc.errno in _CONTENTION_ERRNOS


def _read_lock_meta(path: Path) -> dict[str, Any] | None:
    try:
        # 第 0 字节处于字节锁保护下，Windows 从偏移 1 读才不会触发共享冲突。
        with path.open("rb") as handle:
            handle.seek(1)
            raw = handle.read()
    except OSError:
        return None
    if not raw:
        return None
    try:
        meta = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def _write_lock_meta(fd: int, meta: dict[str, Any]) -> None:
    payload = json.dumps(meta, ensure_ascii=False, sort_keys=True).encode("utf-8")
    # 第 0 字节留给操作系统字节锁，元数据从偏移 1 开始。
    os.lseek(fd, 1, os.SEEK_SET)
    os.write(fd, payload)
    os.ftruncate(fd, 1 + len(payload))
    os.fsync(fd)


def _lock_backend() -> str:
    return "msvcrt" if _IS_WINDOWS else "fcntl"


def _acquire(path: Path, *, timeout: float, owner: str | None) -> LockHandle:
    if timeout < 0:
        raise ValueError("timeout 不能为负数")
    _sealed_guard(path)
    if path.exists() and path.is_dir():
        raise LockError(f"锁路径是目录: {path}")
    key = _path_key(path)
    token = uuid.uuid4().hex
    with _REGISTRY_LOCK:
        if key in _REGISTRY:
            meta = _read_lock_meta(path) or {}
            raise LockConflict(
                f"写者锁已在同进程内被占用: {path} 持有者={json.dumps(meta, ensure_ascii=False)}"
            )
        _REGISTRY[key] = token

    fd = -1
    acquired = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(str(path), flags, 0o600)
        except OSError as exc:
            raise LockError(f"无法打开锁文件: {path}: {exc}") from exc

        deadline = time.monotonic() + timeout
        while True:
            try:
                _acquire_os_lock(fd)
                acquired = True
                break
            except OSError as exc:
                if not _is_contention(exc):
                    raise LockError(f"字节锁调用失败: {path}: {exc}") from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    meta = _read_lock_meta(path) or {}
                    raise LockConflict(
                        "写者锁被占用: "
                        f"{path} 持有者={json.dumps(meta, ensure_ascii=False)}"
                    ) from exc
                time.sleep(min(0.05, remaining))

        meta = {
            "magic": LOCK_MAGIC,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "owner": owner,
            "token": token,
            "backend": _lock_backend(),
            "acquired_at": _now_iso(),
            "cwd": os.getcwd(),
            "path": str(path),
            "released": False,
        }
        written = True
        try:
            _write_lock_meta(fd, meta)
        except OSError:
            # 元数据只用于取证，写不进去不应破坏互斥本身。
            written = False
        return LockHandle(
            path=str(path),
            pid=os.getpid(),
            owner=owner,
            token=token,
            acquired_at=meta["acquired_at"],
            backend=_lock_backend(),
            metadata_written=written,
            fd=fd,
        )
    except BaseException:
        if acquired and fd >= 0:
            with contextlib.suppress(OSError):
                _release_os_lock(fd)
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with _REGISTRY_LOCK:
            if _REGISTRY.get(key) == token:
                _REGISTRY.pop(key, None)
        raise


def _release(path: Path, handle: LockHandle) -> None:
    key = _path_key(path)
    fd = handle.fd
    try:
        if fd >= 0:
            meta = _read_lock_meta(path) or {}
            meta.update(
                {
                    "released": True,
                    "released_at": _now_iso(),
                    "released_pid": os.getpid(),
                }
            )
            with contextlib.suppress(OSError):
                _write_lock_meta(fd, meta)
            # 必须由取得锁的同一个句柄释放 Windows 字节锁。
            with contextlib.suppress(OSError):
                _release_os_lock(fd)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
            handle.fd = -1
        with _REGISTRY_LOCK:
            if _REGISTRY.get(key) == handle.token:
                _REGISTRY.pop(key, None)


@contextlib.contextmanager
def writer_lock(
    lock_path: Path,
    *,
    timeout: float = 0.0,
    owner: str | None = None,
) -> Iterator[LockHandle]:
    """获取跨目录写者字节锁；冲突时抛 ``RuntimeError``。

    锁落在 ``lock_path`` 指向的文件第 0 字节。同一文件的绝对路径在不同工作
    目录下解析一致，因此不同目录的进程也会互斥。``timeout`` 为等待秒数，
    默认 0 表示立即失败。
    """
    path = Path(lock_path).expanduser().resolve()
    handle = _acquire(path, timeout=timeout, owner=owner)
    try:
        yield handle
    finally:
        _release(path, handle)


def lock_info(lock_path: Path | str) -> dict[str, Any] | None:
    """读取锁文件中的持有者元数据；文件不存在或内容无效时返回 None。"""
    return _read_lock_meta(Path(lock_path).expanduser().resolve())


# ---------------------------------------------------------------------------
# SQLite：只读、WAL、完整性
# ---------------------------------------------------------------------------


def connect_readonly(path: Path | str, *, timeout: float = 5.0) -> sqlite3.Connection:
    """打开只读连接；看板与旧版核对只能用这个入口。"""
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"数据库不存在: {target}")
    con = sqlite3.connect(
        _readonly_uri(target),
        uri=True,
        timeout=timeout,
        isolation_level=None,
    )
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def open_writer(
    path: Path | str,
    *,
    wal: bool = True,
    timeout: float = 10.0,
    create: bool = False,
) -> sqlite3.Connection:
    """打开唯一写入者连接；默认切到 WAL 并提高同步级别。"""
    target = Path(path)
    _sealed_guard(target)
    if not target.exists():
        if not create:
            raise FileNotFoundError(f"数据库不存在: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(target), timeout=timeout, isolation_level=None)
    con.execute("PRAGMA busy_timeout=5000")
    con.execute("PRAGMA foreign_keys=ON")
    if wal:
        mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":  # pragma: no cover - 文件系统不支持时
            con.close()
            raise sqlite3.DatabaseError(f"无法启用 WAL: {target} -> {mode}")
    con.execute("PRAGMA synchronous=FULL")
    return con


def checkpoint(con: sqlite3.Connection, mode: str = "TRUNCATE") -> tuple[Any, ...]:
    """合并 WAL；返回 (busy, log, checkpointed)。"""
    allowed = {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}
    upper = mode.upper()
    if upper not in allowed:
        raise ValueError(f"不支持的 checkpoint 模式: {mode}")
    row = con.execute(f"PRAGMA wal_checkpoint({upper})").fetchone()
    return tuple(row) if row is not None else ()


def integrity_report(path: Path | str) -> dict[str, Any]:
    """只读执行 ``PRAGMA integrity_check``，返回可 JSON 化报告。"""
    target = Path(path)
    report: dict[str, Any] = {
        "path": str(target),
        "ok": False,
        "messages": [],
        "errors": [],
        "size": None,
        "sha256": None,
        "checked_at": _now_iso(),
    }
    if not target.exists():
        report["errors"].append("文件不存在")
        return report
    try:
        report["size"] = target.stat().st_size
        report["sha256"] = sha256_file(target)
    except OSError as exc:
        report["errors"].append(f"读取文件失败: {exc}")
        return report
    if report["size"] == 0:
        report["errors"].append("文件为空")
        return report
    try:
        con = connect_readonly(target)
        try:
            messages = [str(row[0]) for row in con.execute("PRAGMA integrity_check")]
        finally:
            con.close()
    except (sqlite3.DatabaseError, OSError) as exc:
        report["errors"].append(f"{type(exc).__name__}: {exc}")
        return report
    report["messages"] = messages[:50]
    report["ok"] = messages == ["ok"]
    if not report["ok"]:
        report["errors"].extend(m for m in messages if m != "ok")
    return report


def refuse_if_corrupt(path: Path | str) -> dict[str, Any]:
    """完整性失败时抛 ``DatabaseCorrupt``；绝不自动重建或清空。"""
    report = integrity_report(path)
    if not report["ok"]:
        detail = "; ".join(report["errors"]) or "未知原因"
        raise DatabaseCorrupt(
            f"数据库完整性检查失败，拒绝启动: {report['path']} ({detail})"
        )
    return report


def open_verified(path: Path | str, *, readonly: bool = False) -> sqlite3.Connection:
    """先做完整性检查，再打开连接。"""
    refuse_if_corrupt(path)
    if readonly:
        return connect_readonly(path)
    return open_writer(path)


# ---------------------------------------------------------------------------
# 备份、恢复、迁移
# ---------------------------------------------------------------------------


def _has_live_sidecar(path: Path) -> bool:
    for suffix in ("-wal", "-journal"):
        side = path.with_name(path.name + suffix)
        with contextlib.suppress(OSError):
            if side.exists() and side.stat().st_size > 0:
                return True
    return False


def create_backup(
    path: Path | str,
    backup_dir: Path | str | None = None,
) -> dict[str, Any]:
    """生成一致备份。

    没有活动 WAL/回滚日志时按字节复制，便于回滚后逐字节比对；存在旁路
    日志时改用 SQLite 备份 API，保证快照一致。
    """
    target = Path(path)
    _sealed_guard(target)
    if not target.exists():
        raise FileNotFoundError(f"数据库不存在: {target}")
    directory = (
        Path(backup_dir) if backup_dir is not None else target.parent / "backups"
    )
    _sealed_guard(directory / "placeholder")
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    dest = directory / f"{target.stem}.{stamp}.{uuid.uuid4().hex[:6]}.bak.sqlite3"
    if _has_live_sidecar(target):
        source = connect_readonly(target, timeout=15.0)
        backup_con = sqlite3.connect(str(dest))
        try:
            source.backup(backup_con)
            backup_con.execute("PRAGMA journal_mode=DELETE")
            backup_con.commit()
        finally:
            backup_con.close()
            source.close()
        mode = "sqlite-backup-api"
    else:
        shutil.copy2(target, dest)
        # sealed 原件可能是只读属性，复制后必须显式放开副本，原件不动。
        _make_writable(dest)
        mode = "byte-copy"

    report = integrity_report(dest)
    if not report["ok"]:
        with contextlib.suppress(OSError):
            dest.unlink()
        raise DatabaseCorrupt(f"备份文件完整性失败: {dest} ({report['errors']})")
    return {
        "path": str(dest),
        "backup_dir": str(directory),
        "sha256": sha256_file(dest),
        "size": dest.stat().st_size,
        "mode": mode,
        "created_at": _now_iso(),
    }


def restore_backup(path: Path | str, backup_path: Path | str) -> dict[str, Any]:
    """用备份覆盖目标库，返回逐字节比对证据。"""
    target = Path(path)
    backup = Path(backup_path)
    _sealed_guard(target)
    if not backup.exists():
        raise FileNotFoundError(f"备份不存在: {backup}")
    expected = sha256_file(backup)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.restore-{uuid.uuid4().hex}.tmp")
    shutil.copyfile(backup, temp)
    _make_writable(temp)
    if sha256_file(temp) != expected:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise MigrationError("备份复制后哈希不一致，拒绝覆盖目标库")
    with temp.open("rb+") as handle:
        os.fsync(handle.fileno())
    for suffix in ("-wal", "-shm", "-journal"):
        side = target.with_name(target.name + suffix)
        with contextlib.suppress(OSError):
            if side.exists():
                side.unlink()
    _make_writable(target)
    os.replace(temp, target)
    restored = sha256_file(target)
    report = integrity_report(target)
    return {
        "ok": restored == expected and report["ok"],
        "path": str(target),
        "backup": str(backup),
        "backup_sha256": expected,
        "restored_sha256": restored,
        "byte_identical": restored == expected,
        "integrity": report,
        "restored_at": _now_iso(),
    }


def rollback_to_backup(path: Path | str, backup_path: Path | str) -> dict[str, Any]:
    """``restore_backup`` 的语义化别名，供上层回滚调用。"""
    return restore_backup(path, backup_path)


def _legacy_table_names(con: sqlite3.Connection) -> list[str]:
    names = [
        str(row[0])
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    ]
    return [
        name
        for name in names
        if not name.startswith("sqlite_") and not name.startswith("v42_")
    ]


def _table_digest(con: sqlite3.Connection, table: str) -> dict[str, Any]:
    info = list(con.execute(f"PRAGMA table_info({_quote_ident(table)})"))
    columns = [str(row[1]) for row in info]
    schema_row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    schema_sql = str(schema_row[0]) if schema_row and schema_row[0] else ""
    rows = list(con.execute(f"SELECT * FROM {_quote_ident(table)}"))
    encoded = sorted(
        _canonical_json([_canonical(value) for value in row]) for row in rows
    )
    digest = _sha256_bytes("\n".join(encoded).encode("utf-8"))
    return {
        "rows": len(rows),
        "columns": columns,
        "sha256": digest,
        "schema_sha256": _sha256_bytes(schema_sql.encode("utf-8")),
    }


def _snapshot_connection(con: sqlite3.Connection) -> dict[str, Any]:
    snapshot: dict[str, Any] = {"tables": {}, "user_version": 0}
    snapshot["user_version"] = int(con.execute("PRAGMA user_version").fetchone()[0])
    for table in _legacy_table_names(con):
        snapshot["tables"][table] = _table_digest(con, table)
    snapshot["digest"] = _sha256_bytes(
        _canonical_json(snapshot["tables"]).encode("utf-8")
    )
    return snapshot


def legacy_snapshot(path: Path | str) -> dict[str, Any]:
    """对全部旧表（非 ``v42_``）做行与结构指纹，用于冻结比对。"""
    con = connect_readonly(path)
    try:
        return _snapshot_connection(con)
    finally:
        con.close()


def verify_legacy_frozen(
    before: dict[str, Any], after: dict[str, Any]
) -> dict[str, Any]:
    """只比较迁移前已存在的旧表，新增表不计入冻结结论。"""
    before_tables = before.get("tables", {})
    after_tables = after.get("tables", {})
    changed = [
        name
        for name, detail in before_tables.items()
        if after_tables.get(name) != detail
    ]
    missing = [name for name in before_tables if name not in after_tables]
    return {
        "ok": not changed and not missing,
        "changed_tables": changed,
        "missing_tables": missing,
        "compared_tables": sorted(before_tables),
    }


_LEGACY_READ_QUERIES: dict[str, str] = {
    "safety_latches": (
        "SELECT latch_id, active, reason, details FROM safety_latches ORDER BY latch_id"
    ),
    "orders": (
        "SELECT client_order_id, instrument, side, size, state "
        "FROM orders ORDER BY client_order_id"
    ),
    "ledger_positions": (
        "SELECT instrument, size, avg_entry_price, contract_value "
        "FROM ledger_positions ORDER BY instrument"
    ),
    "positions": "SELECT position_key, size FROM positions ORDER BY position_key",
    "events_recent": "SELECT id, kind FROM events ORDER BY id DESC LIMIT 5",
}


def old_reader_check(path: Path | str) -> dict[str, Any]:
    """用旧版真实 SQL 只读核对，返回行值；缺表则显式记录。"""
    con = connect_readonly(path)
    try:
        names = {
            str(row[0])
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        queries: dict[str, Any] = {}
        for name in _LEGACY_READ_QUERIES:
            if name not in names:
                queries[name] = {"missing": True}
                continue
            rows = [
                [_canonical(value) for value in row]
                for row in con.execute(_LEGACY_READ_QUERIES[name])
            ]
            queries[name] = {"rows": rows, "count": len(rows)}
        counts: dict[str, int] = {}
        for table in _legacy_table_names(con):
            counts[table] = int(
                con.execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}").fetchone()[0]
            )
        return {
            "ok": True,
            "opened": "readonly",
            "user_version": int(con.execute("PRAGMA user_version").fetchone()[0]),
            "queries": queries,
            "table_counts": counts,
        }
    finally:
        con.close()


def _migration_state(path: Path) -> dict[str, Any] | None:
    try:
        con = connect_readonly(path)
    except (sqlite3.Error, OSError):
        return None
    try:
        names = {
            str(row[0])
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "v42_meta" not in names:
            return None
        row = con.execute(
            "SELECT value FROM v42_meta WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            return None
        return {
            "schema_version": int(row[0]),
            "user_version": int(con.execute("PRAGMA user_version").fetchone()[0]),
            "journal_mode": str(con.execute("PRAGMA journal_mode").fetchone()[0]),
        }
    except (sqlite3.Error, ValueError, TypeError):
        return None
    finally:
        con.close()


def _created_tables(before: set[str], after: set[str]) -> list[str]:
    # 只排除 SQLite 内建 sqlite_sequence；其他新增表（含 sqlite_ 其它名字）
    # 一律由调用方继续按 v42_ 前缀校验。
    return sorted(name for name in after - before if name not in SQLITE_INTERNAL_TABLES)


def _table_names(con: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _already_migrated_result(
    target: Path,
    state: dict[str, Any],
    started_at: str,
    started: float,
) -> dict[str, Any]:
    return {
        "ok": True,
        "already_migrated": True,
        "path": str(target),
        "schema_version": SCHEMA_VERSION,
        "user_version": state["user_version"],
        "journal_mode": state["journal_mode"],
        "backup": None,
        "backup_sha256": None,
        "source_sha256": sha256_file(target),
        "created_tables": [],
        "sqlite_internal_tables": [],
        "legacy_frozen": True,
        "old_reads_match": True,
        "rolled_back": False,
        "restored_sha256": None,
        "error": None,
        "started_at": started_at,
        "finished_at": _now_iso(),
        "duration_ms": round((time.monotonic() - started) * 1000, 3),
    }


def migrate(
    path: Path,
    initialize: Callable[[sqlite3.Connection], None],
    *,
    backup_dir: Path | str | None = None,
    timeout: float = 30.0,
    force: bool = False,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """在事务中执行增量迁移；初始化失败则回滚到逐字节一致的备份。

    ``initialize`` 由调用方提供，用来创建其他模块的 ``v42_`` 新表；它不得
    自行提交事务或调用 ``executescript``。迁移前做完整性检查并备份，迁移后
    比对旧表冻结、旧版查询结果与新表前缀。失败时恢复备份并返回证据。
    """
    started_at = _now_iso()
    started = time.monotonic()
    target = _resolve(path)
    _sealed_guard(target)
    if not target.exists():
        raise FileNotFoundError(f"数据库不存在: {target}")
    if not callable(initialize):
        raise TypeError("initialize 必须可调用")

    if not force:
        state = _migration_state(target)
        if state and state["schema_version"] >= SCHEMA_VERSION:
            return _already_migrated_result(target, state, started_at, started)

    lock_file = target.with_name(target.name + ".migrate.lock")
    try:
        with writer_lock(lock_file, timeout=timeout, owner="v42-migrate"):
            # 排队期间可能已被另一实例迁移，拿锁后必须重新判定。
            if not force:
                state = _migration_state(target)
                if state and state["schema_version"] >= SCHEMA_VERSION:
                    return _already_migrated_result(target, state, started_at, started)
            return _migrate_locked(
                target,
                initialize,
                backup_dir=backup_dir,
                timeout=timeout,
                raise_on_error=raise_on_error,
                started_at=started_at,
                started=started,
            )
    except LockConflict as exc:
        result = {
            "ok": False,
            "already_migrated": False,
            "path": str(target),
            "schema_version": SCHEMA_VERSION,
            "user_version": None,
            "journal_mode": None,
            "backup": None,
            "backup_sha256": None,
            "source_sha256": sha256_file(target),
            "created_tables": [],
            "legacy_frozen": False,
            "old_reads_match": False,
            "rolled_back": False,
            "restored_sha256": None,
            "error": f"迁移锁被占用: {exc}",
            "started_at": started_at,
            "finished_at": _now_iso(),
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
        }
        if raise_on_error:
            raise MigrationError(result["error"]) from exc
        return result


def _migrate_locked(
    target: Path,
    initialize: Callable[[sqlite3.Connection], None],
    *,
    backup_dir: Path | str | None,
    timeout: float,
    raise_on_error: bool,
    started_at: str,
    started: float,
) -> dict[str, Any]:
    refuse_if_corrupt(target)
    before_snapshot = legacy_snapshot(target)
    before_reads = old_reader_check(target)
    source_sha256 = sha256_file(target)
    backup = create_backup(target, backup_dir)
    pre_tables: set[str] = set()

    result: dict[str, Any] = {
        "ok": False,
        "already_migrated": False,
        "path": str(target),
        "schema_version": SCHEMA_VERSION,
        "user_version": None,
        "journal_mode": None,
        "backup": backup["path"],
        "backup_sha256": backup["sha256"],
        "backup_mode": backup["mode"],
        "source_sha256": source_sha256,
        "created_tables": [],
        "sqlite_internal_tables": [],
        "legacy_frozen": False,
        "old_reads_match": False,
        "rolled_back": False,
        "restored_sha256": None,
        "error": None,
        "started_at": started_at,
        "finished_at": None,
        "duration_ms": None,
    }

    con: sqlite3.Connection | None = None
    try:
        _make_writable(target)
        con = open_writer(target, wal=True, timeout=timeout)
        pre_user_version = int(con.execute("PRAGMA user_version").fetchone()[0])
        result["pre_user_version"] = pre_user_version
        pre_tables = _table_names(con)

        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "CREATE TABLE IF NOT EXISTS v42_meta "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS v42_migrations ("
            "migration_id TEXT PRIMARY KEY, applied_at TEXT NOT NULL, "
            "backup_path TEXT, backup_sha256 TEXT, schema_version INTEGER NOT NULL, "
            "source_sha256 TEXT, notes TEXT)"
        )
        initialize(con)
        if not con.in_transaction:
            raise _MigrationFailure("initialize 自行提交或回滚，破坏迁移事务原子性")

        applied_at = _now_iso()
        meta_rows = {
            "schema_version": str(SCHEMA_VERSION),
            "migrated_at": applied_at,
            "source_sha256": source_sha256,
            "backup_sha256": backup["sha256"],
            "backup_path": backup["path"],
        }
        con.executemany(
            "INSERT OR REPLACE INTO v42_meta(key, value) VALUES (?, ?)",
            sorted(meta_rows.items()),
        )
        con.execute(
            "INSERT INTO v42_migrations("
            "migration_id, applied_at, backup_path, backup_sha256, schema_version, "
            "source_sha256, notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                applied_at,
                backup["path"],
                backup["sha256"],
                SCHEMA_VERSION,
                source_sha256,
                "runtime.isolation.migrate",
            ),
        )
        con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        con.execute("COMMIT")

        user_version = int(con.execute("PRAGMA user_version").fetchone()[0])
        journal_mode = str(con.execute("PRAGMA journal_mode").fetchone()[0])
        tables_after = _table_names(con)
        created_all = sorted(tables_after - pre_tables)
        created = _created_tables(pre_tables, tables_after)
        internal_created = [
            name for name in created_all if name in SQLITE_INTERNAL_TABLES
        ]
        illegal = [name for name in created if not name.startswith("v42_")]
        if illegal:
            raise _MigrationFailure(f"迁移新增表未使用 v42_ 前缀: {illegal}")
        if user_version != SCHEMA_VERSION:
            raise _MigrationFailure(f"user_version 未写入: {user_version}")

        # 合并 WAL，避免证据目录残留大日志；忙时保持原状，不影响正确性。
        with contextlib.suppress(sqlite3.Error):
            checkpoint(con)
        con.close()
        con = None

        after_snapshot = legacy_snapshot(target)
        frozen = verify_legacy_frozen(before_snapshot, after_snapshot)
        if not frozen["ok"]:
            raise _MigrationFailure(f"旧表在迁移后发生变化: {frozen}")
        after_reads = old_reader_check(target)
        reads_match = (
            after_reads["queries"] == before_reads["queries"]
            and after_reads["table_counts"] == before_reads["table_counts"]
        )
        if not reads_match:
            raise _MigrationFailure("旧版查询结果在迁移后不一致")
        report = integrity_report(target)
        if not report["ok"]:
            raise _MigrationFailure(f"迁移后完整性失败: {report['errors']}")

        result.update(
            {
                "ok": True,
                "user_version": user_version,
                "journal_mode": journal_mode,
                "created_tables": created,
                "sqlite_internal_tables": internal_created,
                "legacy_frozen": True,
                "old_reads_match": True,
                "finished_at": _now_iso(),
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
            }
        )
        return result
    except BaseException as exc:
        if con is not None:
            with contextlib.suppress(sqlite3.Error):
                con.execute("ROLLBACK")
            with contextlib.suppress(sqlite3.Error, OSError):
                con.close()
            con = None
        error_text = f"{type(exc).__name__}: {exc}"
        restore: dict[str, Any] | None = None
        try:
            restore = restore_backup(target, backup["path"])
        except BaseException as restore_exc:  # 恢复失败也必须给出证据
            result["rollback_error"] = f"{type(restore_exc).__name__}: {restore_exc}"
        frozen_after_restore = False
        reads_after_restore = False
        if restore is not None:
            with contextlib.suppress(Exception):
                restored_snapshot = legacy_snapshot(target)
                frozen = verify_legacy_frozen(before_snapshot, restored_snapshot)
                frozen_after_restore = bool(restore["byte_identical"] and frozen["ok"])
                restored_reads = old_reader_check(target)
                reads_after_restore = (
                    restored_reads["queries"] == before_reads["queries"]
                    and restored_reads["table_counts"] == before_reads["table_counts"]
                )
        result.update(
            {
                "ok": False,
                "legacy_frozen": frozen_after_restore,
                "old_reads_match": reads_after_restore,
                "error": error_text,
                "rolled_back": bool(restore and restore["byte_identical"]),
                "restored_sha256": restore["restored_sha256"] if restore else None,
                "restore": restore,
                "finished_at": _now_iso(),
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
            }
        )
        if raise_on_error:
            raise MigrationError(f"迁移失败并回滚: {error_text}") from exc
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return result


# ---------------------------------------------------------------------------
# 场景演练：6（争锁/重启/只读看板）、10（磁盘满/崩溃/损坏/并发读）
# ---------------------------------------------------------------------------

_CHILD_SOURCE = r"""
import json, os, sqlite3, sys, time
from pathlib import Path

mode = sys.argv[1]
cfg = json.loads(sys.argv[2])
sys.path.insert(0, cfg.get("root", ""))
from runtime.isolation import lock_info, open_writer, writer_lock


def write(path, payload):
    Path(path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def wait_for(path, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if Path(path).exists():
            return True
        time.sleep(0.02)
    return False


if mode == "hold":
    try:
        with writer_lock(cfg["lock_path"], owner=cfg.get("owner", "holder")):
            db = cfg.get("db_path")
            con = None
            if db:
                con = open_writer(db)
                con.execute("BEGIN IMMEDIATE")
                con.execute(
                    "INSERT INTO v42_exercise_probe(payload) VALUES (?)", (b"pending",)
                )
            write(
                cfg["ready_path"],
                {
                    "pid": os.getpid(),
                    "lock": lock_info(cfg["lock_path"]),
                    "in_transaction": bool(con and con.in_transaction),
                },
            )
            wait_for(cfg["release_path"], float(cfg.get("hold_seconds", 60)))
            committed = False
            if con is not None:
                con.execute("COMMIT")
                con.close()
                committed = True
            write(cfg["result_path"], {"acquired": True, "committed": committed})
    except BaseException as exc:
        write(
            cfg["result_path"],
            {"acquired": False, "error_type": type(exc).__name__, "error": str(exc)},
        )
        raise SystemExit(3)
elif mode == "contend":
    result = {"pid": os.getpid(), "acquired": False}
    try:
        with writer_lock(
            cfg["lock_path"], timeout=float(cfg.get("timeout", 0.5)), owner="contender"
        ):
            result["acquired"] = True
            result["lock"] = lock_info(cfg["lock_path"])
    except BaseException as exc:
        result["error_type"] = type(exc).__name__
        result["error"] = str(exc)
        result["lock"] = lock_info(cfg["lock_path"])
    db = cfg.get("read_db_path")
    if db:
        started = time.perf_counter()
        uri = "file:" + Path(db).as_posix() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            con.execute("PRAGMA query_only=ON")
            result["read_count"] = int(
                con.execute("SELECT COUNT(*) FROM v42_exercise_probe").fetchone()[0]
            )
        finally:
            con.close()
        result["read_ms"] = round((time.perf_counter() - started) * 1000, 3)
    write(cfg["result_path"], result)
elif mode == "acquire_once":
    result = {"pid": os.getpid(), "acquired": False}
    try:
        with writer_lock(
            cfg["lock_path"], timeout=float(cfg.get("timeout", 5.0)), owner="restart"
        ):
            result["acquired"] = True
            result["lock"] = lock_info(cfg["lock_path"])
    except BaseException as exc:
        result["error_type"] = type(exc).__name__
        result["error"] = str(exc)
    write(cfg["result_path"], result)
elif mode == "crash_lock":
    with writer_lock(cfg["lock_path"], owner="crasher"):
        write(cfg["ready_path"], {"pid": os.getpid()})
        os._exit(9)
elif mode == "write_hold":
    con = open_writer(cfg["db_path"])
    con.execute("BEGIN IMMEDIATE")
    con.execute("INSERT INTO t(payload) VALUES (?)", (b"held",))
    write(cfg["ready_path"], {"pid": os.getpid(), "in_transaction": con.in_transaction})
    wait_for(cfg["release_path"], float(cfg.get("hold_seconds", 60)))
    con.execute("COMMIT")
    con.close()
    write(cfg["result_path"], {"committed": True})
elif mode == "crash_write":
    con = open_writer(cfg["db_path"])
    con.execute("BEGIN IMMEDIATE")
    con.execute("INSERT INTO t(payload) VALUES (?)", (b"x" * 4096,))
    write(cfg["ready_path"], {"pid": os.getpid(), "in_transaction": con.in_transaction})
    os._exit(9)
else:
    raise SystemExit("未知子进程模式: " + mode)
"""


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _child_config(config: dict[str, Any]) -> str:
    payload = dict(config)
    payload.setdefault("root", str(Path(__file__).resolve().parents[1]))
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _start_child(
    mode: str,
    config: dict[str, Any],
    *,
    cwd: Path | str,
) -> subprocess.Popen:
    Path(cwd).mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        [sys.executable, "-B", "-c", _CHILD_SOURCE, mode, _child_config(config)],
        cwd=str(cwd),
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _run_child(
    mode: str,
    config: dict[str, Any],
    *,
    cwd: Path | str,
    timeout: float = 30.0,
) -> dict[str, Any]:
    proc = _start_child(mode, config, cwd=cwd)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate(timeout=10)
        raise RuntimeError(f"子进程超时: mode={mode}") from None
    result = None
    target = config.get("result_path")
    if target:
        result = _read_json(target)
    return {
        "mode": mode,
        "pid": proc.pid,
        "returncode": proc.returncode,
        "stdout": (stdout or "")[-2000:],
        "stderr": (stderr or "")[-2000:],
        "result": result,
    }


def _stop_child(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.communicate(timeout=10)


def _new_workdir(tag: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"v42_iso_{tag}_"))


def _check(
    checks: list[dict[str, Any]], name: str, passed: bool, detail: Any = None
) -> None:
    checks.append({"name": name, "ok": bool(passed), "detail": detail})


def _prepare_probe_db(path: Path) -> None:
    _make_writable(path)
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            "CREATE TABLE IF NOT EXISTS v42_exercise_probe "
            "(id INTEGER PRIMARY KEY, payload BLOB)"
        )
        con.execute("DELETE FROM v42_exercise_probe")
        con.executemany(
            "INSERT INTO v42_exercise_probe(payload) VALUES (?)",
            [(b"row-1",), (b"row-2",)],
        )
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()


def _count_probe(db: Path) -> int:
    con = connect_readonly(db)
    try:
        return int(con.execute("SELECT COUNT(*) FROM v42_exercise_probe").fetchone()[0])
    finally:
        con.close()


def _exercise_six(db: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    work = _new_workdir("s6")
    checks: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {"workdir": str(work)}
    _prepare_probe_db(db)
    evidence["initial_rows"] = _count_probe(db)

    lock_path = work / "account.writer.lock"
    ready = work / "holder.ready.json"
    release = work / "holder.release"
    holder_result = work / "holder.result.json"
    holder_cwd = work / "holder-cwd"
    dashboard_cwd = work / "dashboard-cwd"
    holder: subprocess.Popen | None = None
    crasher: subprocess.Popen | None = None
    try:
        holder = _start_child(
            "hold",
            {
                "lock_path": str(lock_path),
                "db_path": str(db),
                "ready_path": str(ready),
                "release_path": str(release),
                "result_path": str(holder_result),
                "owner": "instance-a",
            },
            cwd=holder_cwd,
        )
        if not _wait_file(ready, 20):
            raise RuntimeError("第一实例未在 20 秒内取得锁")
        ready_payload = _read_json(ready) or {}
        holder_pid = ready_payload.get("pid")
        detail = {
            "holder_pid": holder_pid,
            "lock": lock_info(lock_path),
            "in_transaction": ready_payload.get("in_transaction"),
        }
        _check(
            checks,
            "first_instance_holds_lock",
            detail["lock"] is not None and detail["lock"].get("pid") == holder_pid,
            detail,
        )

        contender = _run_child(
            "contend",
            {
                "lock_path": str(lock_path),
                "result_path": str(work / "contender.result.json"),
                "timeout": 0.5,
                "read_db_path": str(db),
            },
            cwd=dashboard_cwd,
            timeout=30,
        )
        contender_payload = contender["result"] or {}
        evidence["contender"] = contender_payload
        _check(
            checks,
            "second_instance_conflict",
            contender_payload.get("acquired") is False
            and contender_payload.get("error_type") == "LockConflict",
            contender_payload,
        )
        _check(
            checks,
            "readonly_dashboard_read",
            contender_payload.get("read_count") == evidence["initial_rows"]
            and float(contender_payload.get("read_ms", 10**9)) < 3000,
            {
                "read_count": contender_payload.get("read_count"),
                "read_ms": contender_payload.get("read_ms"),
                "expected": evidence["initial_rows"],
            },
        )

        release.write_text("go", encoding="utf-8")
        holder.wait(timeout=30)
        _, holder_err = holder.communicate(timeout=10)
        holder_payload = _read_json(holder_result) or {}
        evidence["holder"] = {
            "returncode": holder.returncode,
            "result": holder_payload,
            "stderr": (holder_err or "")[-1000:],
        }
        final_rows = _count_probe(db)
        evidence["final_rows"] = final_rows
        _check(
            checks,
            "single_writer_restart",
            holder.returncode == 0
            and holder_payload.get("committed") is True
            and final_rows == evidence["initial_rows"] + 1,
            {
                "returncode": holder.returncode,
                "committed": holder_payload.get("committed"),
                "final_rows": final_rows,
            },
        )

        restart = _run_child(
            "acquire_once",
            {
                "lock_path": str(lock_path),
                "result_path": str(work / "restart.result.json"),
                "timeout": 5.0,
            },
            cwd=work / "restart-cwd",
            timeout=30,
        )
        _check(
            checks,
            "restart_acquires_after_release",
            (restart["result"] or {}).get("acquired") is True,
            restart["result"],
        )

        crash_ready = work / "crash.ready.json"
        crasher = _start_child(
            "crash_lock",
            {"lock_path": str(lock_path), "ready_path": str(crash_ready)},
            cwd=work / "crash-cwd",
        )
        if not _wait_file(crash_ready, 20):
            raise RuntimeError("崩溃实例未在 20 秒内取得锁")
        crasher.wait(timeout=20)
        evidence["crash_returncode"] = crasher.returncode
        after_crash = _run_child(
            "acquire_once",
            {
                "lock_path": str(lock_path),
                "result_path": str(work / "after-crash.result.json"),
                "timeout": 5.0,
            },
            cwd=work / "after-crash-cwd",
            timeout=30,
        )
        _check(
            checks,
            "lock_released_after_crash",
            (after_crash["result"] or {}).get("acquired") is True,
            after_crash["result"],
        )
    finally:
        _stop_child(crasher)
        _stop_child(holder)
    return checks, evidence


def _exercise_ten(db: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    del db  # 场景 10 在自有临时库上演练，避免污染上层传入的库
    work = _new_workdir("s10")
    checks: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {"workdir": str(work)}

    # 1) WAL 并发只读：写事务持有时，多个看板读不阻塞、看不到未提交行。
    wal_db = work / "wal.sqlite3"
    con = sqlite3.connect(wal_db)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, payload BLOB)")
        con.executemany("INSERT INTO t(payload) VALUES (?)", [(b"row",)] * 3)
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    wal_ready = work / "wal.ready.json"
    wal_release = work / "wal.release"
    wal_result = work / "wal.result.json"
    holder: subprocess.Popen | None = None
    try:
        holder = _start_child(
            "write_hold",
            {
                "db_path": str(wal_db),
                "ready_path": str(wal_ready),
                "release_path": str(wal_release),
                "result_path": str(wal_result),
            },
            cwd=work / "wal-writer",
        )
        if not _wait_file(wal_ready, 20):
            raise RuntimeError("WAL 写事务未在 20 秒内就绪")

        reads: list[dict[str, Any]] = []
        errors: list[str] = []

        def reader(index: int) -> None:
            try:
                started = time.perf_counter()
                count = _count_rows(wal_db, "t")
                reads.append(
                    {
                        "reader": index,
                        "count": count,
                        "ms": round((time.perf_counter() - started) * 1000, 3),
                    }
                )
            except BaseException as exc:  # pragma: no cover - 失败路径
                errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=reader, args=(i,)) for i in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        evidence["concurrent_reads"] = reads
        _check(
            checks,
            "concurrent_readonly",
            len(reads) == 5
            and not errors
            and all(item["count"] == 3 for item in reads)
            and max((item["ms"] for item in reads), default=10**9) < 3000,
            {"reads": reads, "errors": errors},
        )

        wal_release.write_text("go", encoding="utf-8")
        holder.wait(timeout=30)
        holder.communicate(timeout=10)
        after = _count_rows(wal_db, "t")
        _check(
            checks,
            "writer_commit_visible_after_release",
            holder.returncode == 0 and after == 4,
            {"returncode": holder.returncode, "rows": after},
        )
    finally:
        _stop_child(holder)

    # 2) 磁盘满：用 max_page_count 真实触发，事务回滚且无半写。
    full_db = work / "disk-full.sqlite3"
    con = sqlite3.connect(full_db)
    try:
        con.execute("PRAGMA page_size=4096")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, payload BLOB)")
        con.execute("INSERT INTO t(payload) VALUES (?)", (b"base",))
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        page_count = int(con.execute("PRAGMA page_count").fetchone()[0])
        con.execute(f"PRAGMA max_page_count={page_count + 1}")
        con.execute("BEGIN IMMEDIATE")
        before_full = int(con.execute("SELECT COUNT(*) FROM t").fetchone()[0])
        full_error = None
        try:
            con.execute("INSERT INTO t(payload) VALUES (?)", (b"x" * (1024 * 1024),))
            con.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            full_error = str(exc)
            if con.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    con.execute("ROLLBACK")
        after_full = int(con.execute("SELECT COUNT(*) FROM t").fetchone()[0])
        full_integrity = str(con.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        con.close()
    evidence["disk_full"] = {
        "error": full_error,
        "rows_before": before_full,
        "rows_after": after_full,
        "integrity": full_integrity,
    }
    _check(
        checks,
        "disk_full_rollback",
        full_error is not None
        and "full" in full_error.lower()
        and before_full == after_full == 1
        and full_integrity == "ok",
        evidence["disk_full"],
    )

    # 3) 中途写崩溃：子进程在 COMMIT 前 os._exit，重启后无半行。
    crash_db = work / "crash.sqlite3"
    con = sqlite3.connect(crash_db)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, payload BLOB)")
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    crash_ready = work / "crash.ready.json"
    crash = _run_child(
        "crash_write",
        {"db_path": str(crash_db), "ready_path": str(crash_ready)},
        cwd=work / "crash-writer",
        timeout=30,
    )
    rows_after_crash = _count_rows(crash_db, "t")
    crash_integrity = integrity_report(crash_db)
    can_write = False
    if crash_integrity["ok"]:
        con = open_writer(crash_db)
        try:
            con.execute("INSERT INTO t(payload) VALUES (?)", (b"recovered",))
            con.commit()
            can_write = True
        finally:
            con.close()
    evidence["midwrite_crash"] = {
        "returncode": crash["returncode"],
        "rows_after_crash": rows_after_crash,
        "integrity": crash_integrity["ok"],
        "rewritable": can_write,
    }
    _check(
        checks,
        "midwrite_crash_no_half_row",
        crash["returncode"] == 9
        and rows_after_crash == 0
        and crash_integrity["ok"]
        and can_write,
        evidence["midwrite_crash"],
    )

    # 4) 损坏库拒启且文件保持原样。
    corrupt_db = work / "corrupt.sqlite3"
    con = sqlite3.connect(corrupt_db)
    try:
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        con.executemany(
            "INSERT INTO t(v) VALUES (?)", [(f"row-{i}" * 40,) for i in range(200)]
        )
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    with corrupt_db.open("r+b") as handle:
        handle.seek(4096)
        handle.write(b"\xde\xad\xbe\xef" * 512)
    damaged_sha = sha256_file(corrupt_db)
    refused = False
    refusal_type = None
    try:
        refuse_if_corrupt(corrupt_db)
    except DatabaseCorrupt as exc:
        refused = True
        refusal_type = type(exc).__name__
    preserved_sha = sha256_file(corrupt_db)
    report = integrity_report(corrupt_db)
    evidence["corruption"] = {
        "refused": refused,
        "error_type": refusal_type,
        "sha_before": damaged_sha,
        "sha_after": preserved_sha,
        "integrity_ok": report["ok"],
        "errors": report["errors"][:5],
    }
    _check(
        checks,
        "corrupt_database_refused",
        refused
        and not report["ok"]
        and preserved_sha == damaged_sha
        and corrupt_db.exists(),
        evidence["corruption"],
    )
    return checks, evidence


def _count_rows(db: Path, table: str) -> int:
    con = connect_readonly(db)
    try:
        return int(
            con.execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}").fetchone()[0]
        )
    finally:
        con.close()


def _exercise_eleven(db: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sealed_db = sealed_database_path()
    sealed_hash = sha256_file(sealed_db)
    source_hash = sha256_file(db)
    work = _new_workdir("s11")
    checks: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {"workdir": str(work), "sealed_sha256": sealed_hash}

    legacy = work / "legacy.sqlite3"
    shutil.copy2(db, legacy)
    _make_writable(legacy)
    if sha256_file(legacy) != source_hash:
        raise RuntimeError("演练副本复制后哈希不一致")
    before_snapshot = legacy_snapshot(legacy)
    before_reads = old_reader_check(legacy)
    evidence["before_digest"] = before_snapshot["digest"]
    evidence["legacy_tables"] = sorted(before_snapshot["tables"])

    migrated = work / "migrated.sqlite3"
    shutil.copy2(db, migrated)
    _make_writable(migrated)
    run_id = f"run-{uuid.uuid4().hex[:8]}"

    def initialize(con: sqlite3.Connection) -> None:
        con.execute(
            "CREATE TABLE IF NOT EXISTS v42_exercise_runs ("
            "run_id TEXT PRIMARY KEY, scenario INTEGER NOT NULL, created_at TEXT NOT NULL)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS v42_exercise_steps ("
            "step_id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        con.execute(
            "INSERT INTO v42_exercise_runs(run_id, scenario, created_at) VALUES (?, ?, ?)",
            (run_id, 11, _now_iso()),
        )
        con.execute(
            "INSERT INTO v42_exercise_steps(name, created_at) VALUES (?, ?)",
            ("migrate", _now_iso()),
        )

    migration = migrate(migrated, initialize)
    evidence["migration"] = {
        key: migration.get(key)
        for key in (
            "ok",
            "created_tables",
            "legacy_frozen",
            "old_reads_match",
            "user_version",
            "journal_mode",
            "backup_sha256",
            "duration_ms",
        )
    }
    after_snapshot = legacy_snapshot(migrated)
    after_reads = old_reader_check(migrated)
    frozen = verify_legacy_frozen(before_snapshot, after_snapshot)
    evidence["after_digest"] = after_snapshot["digest"]
    evidence["old_read_verdict"] = {
        "compatible": after_reads["queries"] == before_reads["queries"]
        and after_reads["table_counts"] == before_reads["table_counts"],
        "readable_tables": sorted(after_reads["table_counts"]),
        "limitations": [
            "仅以只读 SELECT 核对旧表，旧版写路径未验证",
            "v42_ 新表不属于旧版结构，旧版不得写入或迁移",
            "迁移后库为 WAL 模式，旧版 SQLite 需能读取 -wal 旁路日志",
        ],
    }
    evidence["structure"] = {
        "legacy_tables": sorted(before_snapshot["tables"]),
        "new_tables": migration.get("created_tables", []),
        "user_version_after": migration.get("user_version"),
    }
    _check(
        checks,
        "legacy_frozen_after_migrate",
        migration["ok"] is True
        and frozen["ok"]
        and after_snapshot["digest"] == before_snapshot["digest"],
        frozen,
    )
    _check(
        checks,
        "old_version_reads_match",
        migration["ok"] is True
        and after_reads["queries"] == before_reads["queries"]
        and after_reads["table_counts"] == before_reads["table_counts"],
        {
            "before_counts": before_reads["table_counts"],
            "after_counts": after_reads["table_counts"],
        },
    )
    con = connect_readonly(migrated)
    try:
        names = {
            str(row[0])
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        v42_rows = int(
            con.execute(
                "SELECT COUNT(*) FROM v42_exercise_runs WHERE run_id=?", (run_id,)
            ).fetchone()[0]
        )
    finally:
        con.close()
    _check(
        checks,
        "v42_tables_created",
        {"v42_meta", "v42_migrations", "v42_exercise_runs"} <= names and v42_rows == 1,
        {"tables": sorted(names), "run_rows": v42_rows},
    )

    # 故障回滚：初始化先建表再抛错，必须恢复成备份的逐字节副本。
    broken = work / "broken.sqlite3"
    shutil.copy2(db, broken)
    _make_writable(broken)
    broken_before = legacy_snapshot(broken)

    def failing_initialize(con: sqlite3.Connection) -> None:
        con.execute("CREATE TABLE v42_should_vanish (x INTEGER)")
        con.execute("INSERT INTO v42_should_vanish VALUES (1)")
        raise RuntimeError("注入迁移失败")

    failure = migrate(broken, failing_initialize)
    evidence["failed_migration"] = {
        key: failure.get(key)
        for key in (
            "ok",
            "rolled_back",
            "error",
            "backup_sha256",
            "restored_sha256",
        )
    }
    broken_after = legacy_snapshot(broken)
    broken_reads = old_reader_check(broken)
    con = connect_readonly(broken)
    try:
        names_after = {
            str(row[0])
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        user_version = int(con.execute("PRAGMA user_version").fetchone()[0])
    finally:
        con.close()
    _check(
        checks,
        "rollback_hash_identical",
        failure["ok"] is False
        and failure["rolled_back"] is True
        and failure["restored_sha256"] == failure["backup_sha256"]
        and sha256_file(broken) == failure["backup_sha256"]
        and broken_after["digest"] == broken_before["digest"],
        evidence["failed_migration"],
    )
    _check(
        checks,
        "failed_migration_left_no_v42_tables",
        "v42_should_vanish" not in names_after
        and "v42_meta" not in names_after
        and user_version == 0
        and broken_reads["queries"] == before_reads["queries"],
        {
            "user_version": user_version,
            "has_v42_meta": "v42_meta" in names_after,
            "has_v42_should_vanish": "v42_should_vanish" in names_after,
        },
    )
    _check(
        checks,
        "sealed_untouched",
        sha256_file(sealed_db) == sealed_hash == evidence["sealed_sha256"]
        and sha256_file(db) == source_hash,
        {"sealed_sha256": sealed_hash, "source_sha256": source_hash},
    )
    evidence["source_sha256"] = source_hash
    evidence["backup_sha256"] = migration.get("backup_sha256")
    return checks, evidence


def exercise(db: Path | str, scenario: int) -> dict[str, Any]:
    """真实执行指定场景并返回可 JSON 化证据。

    ``db`` 由上层传入合成测试库或 sealed 只读副本；本函数额外复制后再演练，
    绝不写入 sealed。支持场景 6、10、11。
    """
    target = Path(db).expanduser()
    _sealed_guard(target)
    if scenario not in (6, 10, 11):
        raise ValueError(f"未实现的场景号: {scenario}")
    if not target.exists():
        raise FileNotFoundError(f"合成测试库不存在: {target}")
    started_at = _now_iso()
    started = time.monotonic()
    result: dict[str, Any] = {
        "scenario": scenario,
        "ok": False,
        "title": {
            6: "双实例争锁、带锁重启与只读看板",
            10: "断写、磁盘满、损坏拒启与并发只读",
            11: "副本升级、故障回滚与旧版只读兼容",
        }[scenario],
        "module": "runtime.isolation",
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "sqlite": sqlite3.sqlite_version,
        "started_at": started_at,
        "finished_at": None,
        "duration_ms": None,
        "checks": [],
        "evidence": {},
        "error": None,
    }
    try:
        if scenario == 6:
            checks, evidence = _exercise_six(target)
        elif scenario == 10:
            checks, evidence = _exercise_ten(target)
        else:
            checks, evidence = _exercise_eleven(target)
        result["checks"] = checks
        result["evidence"] = evidence
        result["ok"] = bool(checks) and all(item["ok"] for item in checks)
    except BaseException as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
    result["finished_at"] = _now_iso()
    result["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
    return result
