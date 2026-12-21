"""每个场景创建隔离新目录；只有完整、未消费的本地模拟检查点可以续跑。"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .archive import ARCHIVE_FILES, freeze_history, load_history
from .common import fingerprint, write_once
from .evidence import complete, scope, verify_trace
from .manifest import ACCOUNT_ID, ROOT, code_version, file_hash, new_run, read_json
from .session import ReplaySession, schedule
from .venue import SimulatedVenue

CHECKPOINT_FILES = (
    "manifest.json",
    "venue-checkpoint.json",
    "market.sqlite3",
    "trading.sqlite3",
    "events.jsonl",
)


def fresh_directory(output: str | Path | None, name: str) -> Path:
    if output is None:
        when = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        unique = uuid4().hex[:12]
        path = ROOT / "runs" / f"{name}-{when}-{unique}"
        # Windows 下 SQLite 除库文件外还需创建更长的回滚日志名。
        # 项目目录深时从默认名去掉时间戳，保留独立随机编号。
        if os.name == "nt" and len(str(path / "trading.sqlite3-journal")) >= 248:
            path = ROOT / "runs" / f"{name}-{unique}"
    else:
        path = Path(output)
    if path.drive.startswith("\\\\"):
        raise ValueError("输出仅支持本机路径")
    if path.exists() or path.is_symlink():
        raise FileExistsError("输出必须是尚不存在的新目录")
    directory = path.resolve()
    if directory.drive.startswith("\\\\"):
        raise ValueError("输出仅支持本机路径")
    return directory


def _pause(session: ReplaySession) -> None:
    directory = session.directory
    manifest = session.manifest
    session.venue.checkpoint(directory / "venue-checkpoint.json")
    files = CHECKPOINT_FILES + (
        ARCHIVE_FILES if "archive" in manifest["scenario"] else ()
    )
    payload = {
        **scope(manifest),
        "status": "paused",
        "checkpoint_reconciliation_id": session.check["reconciliation_id"],
        "checkpoint_reconciliation_status": session.check["status"],
        "next_step": session.next_step,
        "heartbeat_at": session.heartbeat_at,
        "heartbeat_lost": session.heartbeat_lost,
        "points": session.points,
        "rounds": session.rounds,
        "last_event_hash": session.trace.digest,
        "event_count": session.trace.count,
        "files": {name: file_hash(directory / name) for name in files},
    }
    write_once(
        directory / "pause.json", {**payload, "fingerprint": fingerprint(payload)}
    )


def _drive(
    directory: Path,
    manifest: dict,
    venue: SimulatedVenue,
    *,
    restored: dict | None = None,
    stop_after_first_fill: bool = False,
) -> Path:
    session = ReplaySession(directory, manifest, venue, restored=restored)
    try:
        result = session.run(stop_after_first_fill=stop_after_first_fill)
    finally:
        session.close()
    if result is None:
        _pause(session)
    else:
        complete(directory, manifest, result)
    return directory


def run_replay(
    scenario: str | Path | None = None,
    *,
    output: str | Path | None = None,
    mode: str = "replay",
    fault: str = "none",
    history: str | Path | None = None,
    stop_after_first_fill: bool = False,
) -> Path:
    """仅允许离线运行的本地情景，绝不复用其他账户的数据库。"""
    directory = fresh_directory(output, f"{mode}-{fault}")
    manifest, venue = new_run(scenario, mode=mode, fault=fault, history=history)
    directory.mkdir(parents=True, exist_ok=False)
    write_once(directory / "manifest.json", manifest)
    if history is not None:
        freeze_history(directory, manifest)
    return _drive(
        directory, manifest, venue, stop_after_first_fill=stop_after_first_fill
    )


def _verify_position(directory, saved, manifest, venue):
    """在消费恢复标记前交叉核对业务日程、模拟端队列以及暂停事件。"""
    steps = schedule(manifest["scenario"])
    index = saved["next_step"]
    if (
        type(index) is not int
        or not 0 < index <= len(steps)
        or steps[index - 1][:3] != (venue.now, 0, "market")
    ):
        raise ValueError("检查点位置与原始日程不符")
    count = sum(row[2] == "publish" for row in steps[:index])
    if len(saved["rounds"]) != count or not venue.wallet["fills"]:
        raise ValueError("检查点轮次与原始日程不符")
    history = []
    heartbeat = None
    with (directory / "events.jsonl").open("r", encoding="utf8") as stream:
        for row in stream:
            event = json.loads(row)
            if event["kind"] == "market_event":
                history.append(event["body"])
            if event["kind"] == "heartbeat":
                heartbeat = event["body"]
    if (
        not heartbeat
        or heartbeat["heartbeat_at"] != saved["heartbeat_at"]
        or heartbeat["heartbeat_ok"] is not (not saved["heartbeat_lost"])
        or event["kind"] != "pause"
        or event["at"] != venue.now
        or event["body"] != {"next_step": index, "venue_cursor": venue.cursor}
        or fingerprint(history) != fingerprint(venue.timeline)
    ):
        raise ValueError("检查点与留存的市场记录不符")


def _resume_inputs(directory: Path) -> tuple[dict, dict, SimulatedVenue]:
    if (
        directory.drive.startswith("\\\\")
        or any(
            p.is_symlink() or p.is_junction() for p in (directory, *directory.parents)
        )
        or not directory.is_dir()
    ):
        raise ValueError("恢复目录不存在或属于链接")
    names = {item.name for item in directory.iterdir()}
    # 进程间的投递互斥文件不含业务状态，平台释放锁后保留一个空文件。
    guard = directory / ".trading.sqlite3.dispatch.guard"
    if guard.name in names:
        if (
            guard.is_symlink()
            or not guard.is_file()
            or guard.stat().st_size
            or guard.stat().st_nlink != 1
        ):
            raise ValueError("投递互斥文件异常")
        names.remove(guard.name)
    files = CHECKPOINT_FILES + (ARCHIVE_FILES if "archive.sqlite3" in names else ())
    if names != set(files) | {"pause.json"}:
        raise ValueError("只允许从完整、未消费的中途检查点继续")
    if any(
        path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1
        for path in directory.iterdir()
    ):
        raise ValueError("恢复文件不得使用链接")
    saved = read_json(directory / "pause.json")
    digest = saved.pop("fingerprint")
    if saved["status"] != "paused" or fingerprint(saved) != digest:
        raise ValueError("暂停状态与指纹不一致")
    if saved["files"] != {name: file_hash(directory / name) for name in files}:
        raise ValueError("检查点数据库、清单或原始事件已变化")
    manifest = read_json(directory / "manifest.json")
    if (
        scope(saved) != scope(manifest)
        or manifest["environment"] != "offline"
        or manifest["account_id"] != ACCOUNT_ID
    ):
        raise ValueError("检查点身份不同")
    if any(manifest.get(key) != val for key, val in code_version().items()):
        raise ValueError("检查点代码或解释器版本不同")
    source = Path(manifest["source_file"])
    if (
        source.drive.startswith("\\\\")
        or not source.is_file()
        or source.suffix.lower() != ".json"
        or file_hash(source) != manifest["source_sha256"]
    ):
        raise ValueError("场景原文件已变化")
    archive = manifest["scenario"].get("archive")
    if bool(archive) != ("archive.sqlite3" in names):
        raise ValueError("归档回放输入和检查点文件列表不一致")
    if archive:
        load_history(directory, manifest)
    reproduced, _ = new_run(
        source,
        mode=manifest["mode"],
        fault=manifest["fault"],
        history=archive["source_file"] if archive else None,
        restoring=True,
    )
    if any(
        reproduced[key] != manifest[key]
        for key in reproduced
        if key not in ("run_id", "venue_manifest_id")
    ):
        raise ValueError("输入版本、代码、配置或账户证据与检查点不符")
    if verify_trace(directory / "events.jsonl", manifest) != (
        saved["event_count"],
        saved["last_event_hash"],
    ):
        raise ValueError("事件链位置与检查点不同")
    venue = SimulatedVenue.restore(
        directory / "venue-checkpoint.json",
        account_id=ACCOUNT_ID,
        run_id=manifest["run_id"],
        manifest_id=manifest["venue_manifest_id"],
    )
    _verify_position(directory, saved, manifest, venue)
    return saved, manifest, venue


def resume_run(output: str | Path) -> Path:
    directory = Path(output)
    saved, manifest, venue = _resume_inputs(directory)
    # 两个续跑进程只能有一个先取得本次检查点，后续失败也保留证据。
    write_once(
        directory / "resume.json",
        {
            **scope(manifest),
            "next_step": saved["next_step"],
            "checkpoint_sha256": file_hash(directory / "pause.json"),
        },
    )
    return _drive(directory, manifest, venue, restored=saved)
