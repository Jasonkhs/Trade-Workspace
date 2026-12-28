"""Runtime audit-hook fence enforcing exact inner whitelist, read-only source, and zero network."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import url2pathname

from .contract import FROZEN_SOURCE_WHITELIST

FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    "outer",
    "buffer",
    "forward",
    "sealed",
    "okx_v5.0",
    "okx-v5-multifactor",
    "morning_audit_outer",
    "morning_audit_buffer",
    "morning_hour_outer",
    "morning_hour_buffer",
    "morning_volume_outer",
    "morning_volume_buffer",
    "execution.sqlite3",
)

NETWORK_AUDIT_EVENTS: frozenset[str] = frozenset(
    {
        "socket.connect",
        "socket.bind",
        "socket.sendto",
        "socket.sendmsg",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.getnameinfo",
        "socket.create_connection",
        "urllib.Request",
        "http.client.connect",
    }
)

DIR_ENUM_EVENTS: frozenset[str] = frozenset({"os.listdir", "os.scandir"})

WRITE_MODES: frozenset[str] = frozenset({"w", "a", "x", "+"})


@dataclass(frozen=True)
class FencePolicy:
    source_root: Path
    source_root_abs: Path
    output_root: Path | None
    output_root_abs: Path | None
    allow_writes: bool
    allowed_source_files: frozenset[str] = FROZEN_SOURCE_WHITELIST


_POLICY: FencePolicy | None = None
_HOOK_INSTALLED = False


def _norm_abs(path: str | os.PathLike[str]) -> Path:
    s = os.path.abspath(os.fspath(path))
    if len(s) >= 2 and s[1] == ":":
        s = s[0].upper() + s[1:]
    return Path(s)


def _norm_real(path: str | os.PathLike[str]) -> Path:
    s = os.path.realpath(os.fspath(path))
    if len(s) >= 2 and s[1] == ":":
        s = s[0].upper() + s[1:]
    return Path(s)


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _is_write_open(mode: object, flags: object) -> bool:
    if isinstance(mode, str) and any(ch in mode for ch in WRITE_MODES):
        return True
    if isinstance(flags, int):
        write_mask = (
            getattr(os, "O_WRONLY", 0)
            | getattr(os, "O_RDWR", 0)
            | getattr(os, "O_CREAT", 0)
            | getattr(os, "O_TRUNC", 0)
            | getattr(os, "O_APPEND", 0)
        )
        if flags & write_mask:
            return True
    return False


def _check_forbidden_tokens(raw_str: str) -> None:
    lowered = raw_str.replace("\\", "/").lower()
    for token in FORBIDDEN_PATH_TOKENS:
        if token in lowered:
            raise PermissionError(
                f"fence blocked forbidden zone/repo token '{token}': {raw_str}"
            )


def _decode_sqlite_target(target: str) -> tuple[str, bool]:
    """Return (filesystem_path, is_write) for a sqlite3.connect target string."""
    if not target.startswith("file:"):
        return target, True
    parsed = urlparse(target)
    if parsed.scheme.lower() != "file":
        raise PermissionError(f"fence blocked non-file sqlite URI: {target}")
    qs = parse_qs(parsed.query, keep_blank_values=True)
    modes = qs.get("mode", [])
    is_readonly = len(modes) == 1 and modes[0] == "ro"
    # Reconstruct local path cleanly (handles %23/#, %25/%, drive letters on Windows)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        raise PermissionError(f"fence blocked remote sqlite URI host: {target}")
    if parsed.path.startswith("/"):
        fs_path = url2pathname(parsed.path)
    else:
        fs_path = unquote(parsed.path)
    return fs_path, not is_readonly


def _check_source_read(abs_path: Path, real_path: Path, policy: FencePolicy) -> None:
    if not (
        _is_under(abs_path, policy.source_root_abs)
        and _is_under(real_path, policy.source_root)
    ):
        raise PermissionError(
            "fence blocked reparse/symlink escape across source_root: "
            f"{abs_path} -> {real_path}"
        )
    abs_rel = abs_path.relative_to(policy.source_root_abs).as_posix()
    real_rel = real_path.relative_to(policy.source_root).as_posix()
    if (
        abs_rel in policy.allowed_source_files
        and real_rel in policy.allowed_source_files
    ):
        return
    raise PermissionError(
        f"fence blocked non-whitelisted source path: logical={abs_rel}, real={real_rel}"
    )


def _check_path(raw: object, *, write: bool, is_dir_enum: bool = False) -> None:
    policy = _POLICY
    if policy is None or not isinstance(raw, (str, bytes, os.PathLike)):
        return
    if isinstance(raw, bytes):
        raw_str = raw.decode("utf-8", errors="ignore")
    else:
        raw_str = os.fspath(raw)
    if not raw_str or raw_str.startswith(":memory:"):
        return

    _check_forbidden_tokens(raw_str)

    abs_path = _norm_abs(raw_str)
    real_path = _norm_real(raw_str)
    _check_forbidden_tokens(str(abs_path))
    _check_forbidden_tokens(str(real_path))

    in_source = _is_under(abs_path, policy.source_root_abs) or _is_under(
        real_path, policy.source_root
    )
    if in_source:
        if write:
            raise PermissionError(
                f"fence blocked write inside source_root: {real_path}"
            )
        if is_dir_enum:
            raise PermissionError(
                f"fence blocked directory enumeration inside source_root: {real_path}"
            )
        _check_source_read(abs_path, real_path, policy)
        return

    if write:
        if (
            not policy.allow_writes
            or policy.output_root is None
            or policy.output_root_abs is None
        ):
            raise PermissionError(f"fence blocked write in read-only mode: {real_path}")
        if not (
            _is_under(abs_path, policy.output_root_abs)
            and _is_under(real_path, policy.output_root)
        ):
            raise PermissionError(
                f"fence blocked write outside output_root: {abs_path} -> {real_path}"
            )


def inspect_audit_event(event: str, args: tuple[object, ...]) -> None:
    """Evaluate a Python audit event against the active C-P0 fence policy."""
    if _POLICY is None:
        return
    if event in NETWORK_AUDIT_EVENTS:
        raise PermissionError(f"fence blocked network event: {event}")
    if event in DIR_ENUM_EVENTS and args:
        _check_path(args[0], write=False, is_dir_enum=True)
    elif event == "open" and args:
        path = args[0]
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else None
        _check_path(path, write=_is_write_open(mode, flags))
    elif event == "sqlite3.connect" and args:
        target = args[0]
        if isinstance(target, str):
            fs_path, is_write = _decode_sqlite_target(target)
            _check_path(fs_path, write=is_write)
        else:
            _check_path(target, write=True)
    elif event in {"os.remove", "os.unlink", "os.rmdir", "os.mkdir"} and args:
        _check_path(args[0], write=True)
    elif event in {"os.rename", "os.replace"} and len(args) >= 2:
        _check_path(args[0], write=True)
        _check_path(args[1], write=True)


def activate_fence(
    *,
    source_root: Path,
    output_root: Path | None = None,
    allow_writes: bool = False,
    allowed_source_files: frozenset[str] = FROZEN_SOURCE_WHITELIST,
) -> FencePolicy:
    """Install (once) and activate the strict C-P0 audit fence."""
    global _POLICY, _HOOK_INSTALLED
    if not _HOOK_INSTALLED:
        sys.addaudithook(inspect_audit_event)
        _HOOK_INSTALLED = True
    _POLICY = FencePolicy(
        source_root=_norm_real(source_root),
        source_root_abs=_norm_abs(source_root),
        output_root=_norm_real(output_root) if output_root is not None else None,
        output_root_abs=_norm_abs(output_root) if output_root is not None else None,
        allow_writes=allow_writes,
        allowed_source_files=allowed_source_files,
    )
    return _POLICY


def deactivate_fence_for_tests() -> None:
    """Clear active policy between isolated unit tests."""
    global _POLICY
    _POLICY = None
