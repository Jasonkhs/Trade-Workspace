"""仅对已见 BTC 现货小时数据冻结可得的 EMA 方向。执行截面始终来自独立场景。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from v5.data import DataEngine
from v5.data.adapters import read_archive, read_published, source_manifest
from v5.strategy import history_view
from v5.strategy.registry import ResearchRegistry

from .common import SPOT, fingerprint, instant, stamp, write_once
from .manifest import file_hash, read_json

FAST, SLOW = 12, 48
HOUR = timedelta(hours=1)
ARCHIVE_FILES = ("archive.sqlite3", "archive-source.json", "archive-signals.json")
DATASET = "archive:BTC-USDT"


def _bounds(rounds):
    first = instant(rounds[0]["close_time"]) - (SLOW + 1) * HOUR
    end = instant(rounds[-1]["close_time"]) - HOUR
    return first.isoformat().replace("+00:00", "Z"), end.isoformat().replace(
        "+00:00", "Z"
    )


def archive_spec(source, scenario, *, run_id, restoring):
    """先锁定开发区间，再核对原文件。重启只比对原输入与已冻结的版本。"""
    path = Path(source)
    if path.drive.startswith("\\\\") or path.suffix.lower() not in (
        ".csv",
        ".sqlite",
        ".sqlite3",
        ".db",
    ):
        raise ValueError("仅支持本地 BTC 现货小时 CSV 或已发布的 SQLite 文件")
    path = path.resolve(strict=True)
    if path.drive.startswith("\\\\") or not path.is_file():
        raise ValueError("仅支持本地行情文件")
    start, end = _bounds(scenario["rounds"])
    protocol = {
        "hypothesis": "仅验证已经可得的 12/48 现货均线能否逐时驱动合成交易链。",
        "failure_condition": "任何迟到、缺口、缺报价导致错误下单，或持仓账本不一致。",
        "frequency": "1h",
        "costs": "合成手续费、逐档深度及延迟，均非真实成交记录",
        "benchmark": "无持仓现金账户",
        "source_scope": DATASET,
        "stop_rule": "固定 EMA(12,48)，单次工程回放，不筛选策略，不做终审。",
        "budget": 1,
        "version": "v5.0-replay-ema-v1",
        "start": start,
        "end": end,
        "phase": "development",
        "final_allowed": False,
        "options": scenario["ema"],
    }
    if not restoring:
        registry = ResearchRegistry()
        registry.register_protocol(run_id, protocol)
        registry.reserve_sample(
            run_id,
            dataset=DATASET,
            product=SPOT,
            start=start,
            end=end,
            phase="development",
        )
    return {
        "source_file": str(path),
        "source_sha256": file_hash(path),
        "protocol": protocol,
        "as_of": stamp(scenario["rounds"][-1]["close_time"], milliseconds=-1),
    }


def _read(spec: dict) -> tuple[list, dict]:
    path = Path(spec["source_file"])
    protocol = spec["protocol"]
    options = protocol["options"]
    span = {"start": protocol["start"], "end": protocol["end"]}
    csv = path.suffix.lower() == ".csv"
    if csv:
        records = list(
            read_archive(
                path,
                instrument_id=SPOT,
                **span,
                delay_seconds=options["delay_seconds"]
                if options["allow_estimated"]
                else None,
                confirmed_only=options["confirmed_only"],
            )
        )
    else:
        records = list(
            read_published(
                path,
                ids=[SPOT],
                **span,
                as_of=spec["as_of"],
                allow_estimated=options["allow_estimated"],
                kinds=("bar",),
            )
        )
    if file_hash(path) != spec["source_sha256"]:
        raise ValueError("读取开发切片时原文件内容发生变化")
    # 缺证意味着没有观点。不能将空切片当成空仓信号。
    info = (
        source_manifest(records)
        if records
        else {
            "records": 0,
            "slice_hash": fingerprint([]),
            "status": "no_visible_history",
        }
    )
    info.update(
        source_sha256=spec["source_sha256"],
        source_kind="csv" if csv else "published",
        start=span["start"],
        end=span["end"],
        as_of=spec["as_of"],
        options=options,
    )
    return records, info


def freeze_history(directory: Path, manifest: dict):
    scenario = manifest["scenario"]
    run_id = manifest["run_id"]
    records, source = _read(scenario["archive"])
    engine = DataEngine(
        directory / "archive.sqlite3",
        allow_estimated=scenario["ema"]["allow_estimated"],
    )
    if records:
        receipt = engine.ingest(records)
        source.update(batch_id=receipt["batch_id"], counts=receipt["counts"])
        if receipt["counts"].get("quarantined"):
            raise ValueError("归档输入存在隔离记录，不能选取交易窗口")
    write_once(directory / "archive-source.json", source)

    sequence = []
    for item in scenario["rounds"]:
        # 单独向后移一小时。即使 CSV 本身估计收盘后 60 秒可见，也不能提前到 T+6。
        cutoff = stamp(item["close_time"], milliseconds=-1)
        end = instant(item["close_time"]) - HOUR
        bars = engine.get_bars([SPOT], "1h", end - SLOW * HOUR, end, cutoff)
        history = history_view(bars, cutoff, fast=FAST, slow=SLOW)
        sequence.append(
            {
                "instrument_ids": [SPOT],
                "close_time": item["close_time"],
                "available_at": stamp(item["close_time"], milliseconds=7000),
                "direction": history["direction"],
                "input_hash": history["content_hash"],
                "history": history,
            }
        )
    registry = ResearchRegistry()
    versions = {
        "code": manifest["code_commit"],
        "config": manifest["config_hash"],
        "inputs": manifest["input_fingerprint"],
        "slice": source["slice_hash"],
    }
    registry.record_trial(
        run_id,
        candidate="ema-12-48",
        version="window-12-48-v1",
        formula="EMA(close,12) > EMA(close,48)",
        direction=1,
        evidence={
            "frozen_views": len(sequence),
            "missing": sum(r["direction"] is None for r in sequence),
        },
        reviews={},
        simulation=True,
    )
    digest = registry.freeze_signals(run_id, [SPOT], sequence, versions)
    write_once(
        directory / "archive-signals.json",
        {
            "run_id": run_id,
            "instrument_ids": [SPOT],
            "sequence": sequence,
            "versions": versions,
            "fingerprint": digest,
        },
    )


def load_history(directory: Path, manifest: dict) -> list:
    saved = read_json(directory / "archive-signals.json")
    record = ResearchRegistry(read_only=True).export_frozen_signals(
        manifest["run_id"], ids=[SPOT], expected_hash=saved["fingerprint"]
    )
    if (
        record != saved
        or record["versions"]["inputs"] != manifest["input_fingerprint"]
        or len(record["sequence"]) != len(manifest["scenario"]["rounds"])
    ):
        raise ValueError("开发区间的冻结信号或输入版本不一致")
    return saved["sequence"]
