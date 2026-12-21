"""V4.2 离线命令行实现：验收、状态查询与只读看板。

`run.py` 只做命令分发，本模块负责参数校验和路径约定。真正的验收逻辑
（``runtime.acceptance``）与看板服务（``dashboard.offline``）都在调用时
延迟导入，确保入口在导入阶段不接触账户、网络或旧数据库。
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE_ROOT = ROOT / "storage" / "v42-offline"
MONITOR_FILE = "monitor.sqlite3"
DEFAULT_PORT = 8766


def new_output_dir(root: Path | None = None) -> Path:
    """在证据根目录下新建一个唯一的时间戳目录并返回。"""
    base = Path(root) if root is not None else EVIDENCE_ROOT
    base.mkdir(parents=True, exist_ok=True)
    for _ in range(1000):
        candidate = base / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate
    raise RuntimeError(f"无法在 {base} 下生成唯一的时间戳目录")


def latest_monitor(root: Path | None = None) -> Path | None:
    """返回最新一次完成生成的 ``monitor.sqlite3``；没有则返回 ``None``。

    完成生成以证据目录内存在非空的 ``monitor.sqlite3`` 为准；时间戳目录名
    可直接按字符串排序。
    """
    base = Path(root) if root is not None else EVIDENCE_ROOT
    if not base.is_dir():
        return None
    candidates: list[Path] = []
    for child in base.iterdir():
        if not child.is_dir():
            continue
        monitor = child / MONITOR_FILE
        try:
            if monitor.is_file() and monitor.stat().st_size > 0:
                candidates.append(monitor)
        except OSError:
            continue
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.parent.name)


def _read_monitor_payload(db: Path) -> object:
    """以 SQLite 只读模式读取 ``v42_monitor`` 中 id=1 的 payload。"""
    uri = db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        row = connection.execute(
            "SELECT payload FROM v42_monitor WHERE id = 1"
        ).fetchone()
    if row is None:
        raise ValueError("v42_monitor 中没有 id=1 的记录")
    payload = row[0]
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        return json.loads(payload)
    return payload


def status_main(db: Path) -> int:
    """只读打印状态库中 id=1 的 JSON payload。"""
    path = Path(db).expanduser()
    if not path.is_file():
        print(f"V4.2 状态库不存在：{path}", file=sys.stderr)
        return 1
    try:
        payload = _read_monitor_payload(path)
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        print(f"读取 V4.2 状态失败：{exc}", file=sys.stderr)
        return 1
    print(text)
    return 0


def _run_acceptance(output: Path) -> dict:
    """延迟导入验收实现，避免离线入口在导入阶段拉起其他模块。"""
    from runtime.acceptance import run

    return run(output)


def _serve_offline(path: Path, port: int, open_browser: bool) -> None:
    """延迟导入离线看板；默认不连接账户或交易所。"""
    from dashboard.offline import serve

    serve(path, port, open_browser)


def v42_main(argv: list[str] | None = None) -> int:
    """``run.py v42``：新建证据目录并运行离线验收，按 passed 返回退出码。"""
    parser = argparse.ArgumentParser(
        prog="run.py v42",
        description="V4.2 离线验收：默认在 storage/v42-offline 下新建时间戳证据目录。",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--output",
        type=Path,
        metavar="DIR",
        help="全新的证据输出目录，不得已经存在",
    )
    mode.add_argument(
        "--status",
        type=Path,
        metavar="DB",
        help="只读打印 v42_monitor 中 id=1 的 JSON payload",
    )
    args = parser.parse_args(argv)

    if args.status is not None:
        return status_main(args.status)

    if args.output is not None:
        output = args.output.expanduser()
        try:
            output.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            parser.error(f"--output 必须是尚未存在的全新目录：{output}")
    else:
        output = new_output_dir()

    try:
        result = _run_acceptance(output)
    except ImportError as exc:
        print(f"V4.2 验收模块不可用：{exc}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        print(f"V4.2 离线验收失败：{exc}", file=sys.stderr)
        return 1

    if not isinstance(result, dict) or "passed" not in result:
        print("V4.2 验收结果缺少 passed 字段", file=sys.stderr)
        return 1
    passed = bool(result["passed"])
    print(f"V4.2 离线验收{'通过' if passed else '未通过'}：{output}")
    return 0 if passed else 1


def dashboard_main(argv: list[str] | None = None) -> int:
    """``run.py`` / ``run.py dashboard``：本机只读看板，阻塞直到服务退出。"""
    parser = argparse.ArgumentParser(
        prog="run.py dashboard",
        description="本机只读看板：默认读取最新完成的 V4.2 证据库。",
    )
    parser.add_argument(
        "--db",
        type=Path,
        help="monitor.sqlite3 路径；默认自动查找最新完成生成的一份",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args(argv)

    db = args.db if args.db is not None else latest_monitor()
    if db is None:
        print(
            f"未找到已完成的 V4.2 证据库（{EVIDENCE_ROOT}/*/{MONITOR_FILE}），"
            "请先运行 run.py v42",
            file=sys.stderr,
        )
        return 1
    db = db.expanduser()
    if not db.is_file():
        print(f"V4.2 证据库不存在：{db}", file=sys.stderr)
        return 1
    if not 0 < args.port < 65536:
        parser.error("--port 必须在 1..65535 之间")

    try:
        _serve_offline(db.resolve(), args.port, not args.no_browser)
    except ImportError as exc:
        print(f"V4.2 看板模块不可用：{exc}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError) as exc:
        print(f"看板启动失败：{exc}", file=sys.stderr)
        return 1
    return 0
