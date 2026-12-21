"""归档方向和独立合成执行跨模块验收。输入仅由临时目录现场构造。"""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from v5.replay import archive
from v5.replay.common import SPOT
from v5.replay.manifest import ROOT, file_hash, read_json
from v5.replay.runner import run_replay, resume_run
from v5.strategy.registry import ResearchRegistry
from v5.strategy.scenario import scenario_events

START = datetime(2026, 8, 19, tzinfo=UTC)
HOUR = timedelta(hours=1)
EXAMPLE = ROOT / "examples" / "ema_spot.json"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = ResearchRegistry(tmp_path / "audit.sqlite3")
    monkeypatch.setattr(
        archive, "ResearchRegistry", lambda **kw: ResearchRegistry(reg.path, **kw)
    )
    return reg


def price(index):
    # 前 48 根严格递增；第 49 根骤降，快线落到慢线下方。
    return str(41000 + 3 * index if index < 48 else 39000)


def write_csv(path: Path, *, missing=None):
    lines = ["ts,open,high,low,close,volume,confirm"]
    for index in range(51):
        if index == missing:
            continue
        ts = int((START + index * HOUR).timestamp() * 1000)
        value = price(index)
        lines.append(f"{ts},{value},{value},{value},{value},2,1")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_published(path: Path):
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute("""CREATE TABLE published_versions(kind TEXT,instrument_id TEXT,
               revision_seq INTEGER,event_time TEXT,available_at TEXT,
               availability_basis TEXT,eligible INTEGER,payload TEXT)""")
            for index in range(51):
                close = START + (index + 1) * HOUR
                body = scenario_events(close, instrument_id=SPOT, price=price(index))[2]
                body.update(
                    exchange="OKX", instrument_id=f"OKX:{body['market_type']}:{SPOT}"
                )
                for field in ("open_time", "close_time", "available_at"):
                    body[field] = body[field].replace("Z", "+00:00")
                db.execute(
                    "INSERT INTO published_versions VALUES(?,?,?,?,?,?,?,?)",
                    (
                        "bar",
                        body["instrument_id"],
                        1,
                        body["open_time"],
                        body["available_at"],
                        body["availability_basis"],
                        1,
                        json.dumps(body),
                    ),
                )
    finally:
        db.close()
    return path


def rounds(directory):
    return json.loads((directory / "rounds.json").read_text(encoding="utf8"))


@pytest.mark.parametrize("source", ["published", "csv"])
def test_t01_t16_t35_frozen_ema_then_real_modules(tmp_path, registry, source):
    """T01 T16 T35 T38 EMA 严格按当时可见窗口冻结，盘口不借用归档收盘价。"""
    path = (
        write_published(tmp_path / "小时 切片.sqlite3")
        if source == "published"
        else write_csv(tmp_path / "小时 切片.csv")
    )
    original = file_hash(path)
    output = run_replay(EXAMPLE, history=path, output=tmp_path / "result")
    assert original == file_hash(path)
    load = read_json(output / "archive-source.json")
    assert load["source_kind"] == source
    assert load["records"] == 51 and load["source_sha256"] == original
    rows = rounds(output)
    assert [row["history"]["direction"] for row in rows] == [1, 0, 0, 0]
    assert [row["demand"] for row in rows] == ["0.004", "0", "0", "0"]
    assert [row["outcome"] for row in rows][:2] == ["SENT", "SENT"]
    for row in rows:
        view = row["history"]
        assert len(view["inputs"]) == 48 and not view["missing"]
        assert (
            row["inputs"]["manifest"]["ema_history"]["content_hash"]
            == view["content_hash"]
        )
        assert (
            row["inputs"]["signal"]["source_versions"]["ema_history"]
            == view["content_hash"]
        )
        assert row["inputs"]["market"]["ask_price"] == "50000"
    summary = read_json(output / "summary.json")
    assert summary["fill_count"] == summary["send_calls"] == 2 and summary["btc"] == "0"
    # 仅执行价格 50000 参与现金簿。两笔单边费用 50000 × 0.004 × 0.001。
    assert summary["cash"] == "999.6" and summary["reconciliation_status"] == "matched"
    assert registry.history()["access"][0]["phase"] == "development"
    frozen = registry.export_frozen_signals(summary["run_id"])
    assert frozen == read_json(output / "archive-signals.json")


def test_t01_t32_gap_after_entry_never_implies_exit(tmp_path, registry):
    """T01 T32 缺第 49 根不能抹去上轮已发生的持仓和保护。"""
    source = write_csv(tmp_path / "gap.csv", missing=48)
    output = run_replay(EXAMPLE, history=source, output=tmp_path / "result")
    rows = rounds(output)
    assert [row["outcome"] for row in rows] == ["SENT"] + ["NO_NEW_DECISION"] * 3
    assert rows[1]["history"]["direction"] is None
    assert "HISTORY_GAP_OR_WARMUP" in rows[1]["inputs"]["reasons"]
    summary = read_json(output / "summary.json")
    assert summary["send_calls"] == 1 and summary["btc"] == "0.004"
    assert summary["protection"][0]["quantity"] == "0.004"


def test_t24_t38_archive_resume_checks_all_sources(tmp_path, registry):
    """T24 T38 中途替换原始行情或本地归档库都不能恢复。"""
    path = write_csv(tmp_path / "prices.csv")
    output = run_replay(
        EXAMPLE, history=path, output=tmp_path / "paused", stop_after_first_fill=True
    )
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="输入版本"):
        resume_run(output)
    write_csv(path)
    db = output / "archive.sqlite3"
    original = db.read_bytes()
    db.write_bytes(original + b"tampered")
    with pytest.raises(ValueError, match="数据库"):
        resume_run(output)
    db.write_bytes(original)
    assert not (output / "resume.json").exists()
    resume_run(output)
    assert read_json(output / "summary.json")["cash"] == "999.6"


def test_t32_archive_missing_quarantine(tmp_path, registry):
    """T32 不允许估计可得时刻时，CSV 收盘价不能转为已见报价。"""
    source = write_csv(tmp_path / "plain.csv")
    with pytest.raises(ValueError, match="同时指定"):
        run_replay(EXAMPLE, output=tmp_path / "invalid")
    spec = read_json(EXAMPLE)
    spec["ema"]["allow_estimated"] = False
    path = tmp_path / "strict.json"
    path.write_text(json.dumps(spec), encoding="utf8")
    output = run_replay(path, history=source, output=tmp_path / "strict")
    assert all(row["outcome"] == "NO_NEW_DECISION" for row in rounds(output))
    assert read_json(output / "summary.json")["send_calls"] == 0
