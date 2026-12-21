"""V4.2 离线小时运行循环（集成层）自测。

覆盖：完整演练 ``exercise_cycle``（旧锁阻断、逐锁人工批准、获准开仓一次、
三次掉线、只读重连、同小时去重）、看板契约 ``v42_monitor(id=1)``、注入式
账户适配器、对账差异投影、接口失配时快速失败、跨重启同小时去重，以及
异常文本的脱敏。

全部为离线合成夹具与临时 SQLite，不访问网络、账户、密钥或原始运行目录。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import engine  # noqa: E402
from runtime.reconcile import sample_snapshots  # noqa: E402

REQUIRED_ASSERTIONS = {
    "fixed_intra_hour_clock",
    "legacy_lock_blocks",
    "legacy_lock_requires_manual_approval",
    "approved_open_sent_once",
    "three_offline_drops",
    "offline_rounds_do_not_send",
    "read_only_reconnect",
    "reconnect_full_reconcile_matched",
    "journal_only_after_verification",
    "same_hour_dedupe",
    "audit_trail_recorded",
    "monitor_contract_projected",
}


def _current_bar() -> int:
    return engine.hour_start(int(time.time() * 1000))


def _dump_db(conn: sqlite3.Connection) -> str:
    chunks: list[str] = []
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    ]
    for table in tables:
        for row in conn.execute(f'SELECT * FROM "{table}"').fetchall():
            chunks.append(
                "|".join("" if value is None else str(value) for value in row)
            )
    return "\n".join(chunks)


@pytest.fixture()
def workdir():
    """测试自建临时目录。

    不依赖 pytest 的 ``tmp_path``：在受限 Windows 沙箱里，pytest 自己创建的
    basetemp 可能无法再次枚举。这里用默认权限的 ``mkdir``（而不是带 0o700
    的 ``mkdtemp``），保证同进程内的 SQLite 能正常创建数据库文件。
    """
    directory = Path(tempfile.gettempdir()) / f"v42_engine_{uuid.uuid4().hex[:8]}"
    directory.mkdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture()
def db(workdir: Path):
    conn = sqlite3.connect(workdir / "v42_engine.db")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


class RecordingAdapter:
    """记录每次抓取及其 read_only 标记的可注入适配器。"""

    name = "recording"

    def __init__(self, plan: list[str] | None = None) -> None:
        self._plan = list(plan or [])
        self.calls: list[bool] = []

    def snapshot(self, now_ms: int, *, read_only: bool = False) -> dict:
        self.calls.append(bool(read_only))
        marker = self._plan.pop(0) if self._plan else "ok"
        if marker != "ok":
            raise ConnectionError(marker)
        local, remote = sample_snapshots()
        return {"local": local, "remote": remote, "events": []}


class FakeReconciler:
    """固定返回某个对账结果的替身，用于验证投影与接口失配。"""

    def __init__(self, result: dict) -> None:
        self.result = result
        self.calls: list[str] = []

    def reconcile(self, local, remote, events, *, batch_id, now_ms):
        self.calls.append(batch_id)
        return dict(self.result)


# ---------------------------------------------------------------------------
# 完整演练
# ---------------------------------------------------------------------------


def test_exercise_cycle_passes_with_evidence(db: sqlite3.Connection) -> None:
    result = engine.exercise_cycle(db)

    assert result["passed"] is True, json.dumps(
        [item for item in result["assertions"] if not item["passed"]],
        ensure_ascii=False,
        indent=2,
    )
    assert result["scenario"] == "cycle"
    assert result["kind"] == "exercise_cycle"
    assert result["mode"] == "offline"
    assert json.loads(json.dumps(result, ensure_ascii=False)) == result

    names = {item["name"] for item in result["assertions"]}
    assert REQUIRED_ASSERTIONS <= names
    assert all(item["passed"] for item in result["assertions"])

    evidence = result["evidence"]
    clock = evidence["clock"]
    assert clock["observed_ms"] == clock["round_ms"]
    assert clock["round_ms"] == [
        clock["bar_ms"] + offset for offset in engine.DRILL_ROUND_OFFSETS_MS
    ]
    assert all(
        0 <= moment - clock["bar_ms"] < 300_000 for moment in clock["observed_ms"]
    )
    assert clock["journal_decision_ms"] < clock["decision_valid_until_ms"]
    assert evidence["legacy_lock"]["created"] is True
    assert evidence["legacy_lock"]["released"]
    assert evidence["legacy_lock"]["journal_called"] is False
    assert evidence["legacy_lock"]["decision_id"] is None
    assert evidence["open"]["sent"] == 1
    assert [item["status"] for item in evidence["drops"]] == ["offline"] * 3
    assert evidence["failures"]["dependency"] == 3
    assert evidence["failures"]["logic"] == 0
    assert evidence["probes"]["read_only_calls"] == 3
    assert evidence["probes"]["succeeded"] == 1
    assert evidence["dedupe"]["decision_rows"] == 1
    assert evidence["dedupe"]["intent_rows"] == 1
    assert evidence["dedupe"]["fill_rows"] == 1
    assert evidence["dedupe"]["sent_total"] == 1
    assert evidence["dedupe"]["journal_calls"] == 2
    assert evidence["dedupe"]["replay_sent"] == 0


def test_exercise_monitor_contract_single_row(db: sqlite3.Connection) -> None:
    engine.exercise_cycle(db)

    rows = db.execute("SELECT id, payload FROM v42_monitor").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == 1
    payload = json.loads(rows[0][1])

    assert tuple(payload) == engine.MONITOR_KEYS
    assert payload["mode"] == "offline"
    assert isinstance(payload["updated_ms"], int)
    assert isinstance(payload["heartbeat_ms"], int)
    assert payload["market_ms"] == engine.hour_start(payload["market_ms"])
    assert payload["state"] == "CAUTION"
    assert payload["blocked"] is False
    assert isinstance(payload["reasons"], list)
    assert payload["reconciliation"] == "matched"
    assert payload["differences"] == []
    assert payload["protection"].startswith("algos=")
    assert isinstance(payload["alerts"], list)
    assert payload["decision_id"]
    assert isinstance(payload["cycle_id"], str)
    # scenario_results 只暴露断言摘要，不把大段证据塞进看板。
    assert payload["scenario_results"]
    for item in payload["scenario_results"]:
        assert set(item) == {"name", "passed"}
    assert engine.read_monitor(db) == payload

    stored = db.execute(
        "SELECT payload FROM v42_engine_evidence WHERE kind = 'exercise_cycle'"
    ).fetchone()
    assert stored is not None
    assert json.loads(stored[0])["passed"] is True


def test_exercise_rerun_on_same_driver_reinherits_new_legacy_lock(
    db: sqlite3.Connection,
) -> None:
    """同一演练库重跑时应追加新的旧锁，而不是复用已解除的锁。"""
    first = engine.exercise_cycle(db)
    second = engine.exercise_cycle(db)

    assert first["passed"] is True
    assert second["passed"] is True
    assert second["evidence"]["legacy_lock"]["created"] is True
    assert second["evidence"]["dedupe"]["journal_calls"] == 2
    # 同一库重跑时必须换一个空小时，不能复用上一轮已消费的决策。
    assert (
        second["evidence"]["clock"]["bar_ms"]
        == first["evidence"]["clock"]["bar_ms"] - engine.HOUR_MS
    )


def test_exercise_refuses_real_run_database(workdir: Path) -> None:
    conn = sqlite3.connect(workdir / "legacy_copy.db")
    try:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT)")
        conn.execute("INSERT INTO events (kind) VALUES ('demo_loop')")
        conn.commit()

        with pytest.raises(engine.DrillDatabaseError):
            engine.exercise_cycle(conn)

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert tables == {"events"}
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    finally:
        conn.close()


def test_exercise_refuses_sealed_path(workdir: Path) -> None:
    sealed = workdir / "sealed"
    sealed.mkdir()
    conn = sqlite3.connect(sealed / "orders.sqlite3")
    try:
        with pytest.raises(engine.DrillDatabaseError):
            engine.exercise_cycle(conn)
    finally:
        conn.close()


def test_exercise_refuses_real_latch_schema(workdir: Path) -> None:
    conn = sqlite3.connect(workdir / "drill.db")
    try:
        conn.execute(
            "CREATE TABLE safety_latches ("
            "latch_id INTEGER PRIMARY KEY CHECK(latch_id=1), active INTEGER NOT NULL, "
            "reason TEXT NOT NULL, details TEXT NOT NULL, "
            "updated_at TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO safety_latches (latch_id, active, reason, details) "
            "VALUES (1, 1, 'demo_daily_loss_limit', '{}')"
        )
        conn.commit()

        with pytest.raises(engine.DrillDatabaseError):
            engine.exercise_cycle(conn)
        assert conn.execute("SELECT COUNT(*) FROM safety_latches").fetchone()[0] == 1
        assert conn.execute("SELECT active FROM safety_latches").fetchone()[0] == 1
    finally:
        conn.close()


def test_exercise_refuses_foreign_freeze_latch(workdir: Path) -> None:
    conn = sqlite3.connect(workdir / "drill.db")
    try:
        subject = engine.OfflineEngine(conn, RecordingAdapter())
        subject.supervisor.freeze("manual_operator_hold")

        with pytest.raises(engine.DrillDatabaseError):
            engine.exercise_cycle(conn)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM v42_freeze_latches WHERE active = 1"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 注入式适配器与断网
# ---------------------------------------------------------------------------


def test_offline_rounds_block_and_reconnect_reads_only(db: sqlite3.Connection) -> None:
    bar = _current_bar()
    adapter = RecordingAdapter(["drop-a", "drop-b"])
    subject = engine.OfflineEngine(db, adapter, test_mode=True)

    first = subject.run_round(now_ms=bar + 1_000, bar_ms=bar)
    assert first["status"] == "offline"
    assert first["read_only"] is False
    assert first["can_open"] is False
    assert first["sent"] == 0
    assert first["monitor"]["blocked"] is True
    assert "engine:offline" in first["monitor"]["reasons"]
    assert subject.journal_calls == 0

    second = subject.run_round(now_ms=bar + 2_000, bar_ms=bar)
    assert second["status"] == "offline"
    assert second["read_only"] is True
    assert subject.journal_calls == 0
    assert adapter.calls == [False, True]

    third = subject.run_round(now_ms=bar + 3_000, bar_ms=bar)
    assert third["read_only"] is True
    assert third["status"] == "matched"
    assert third["reconciliation"] == "matched"
    assert third["sent"] == 1
    assert subject.journal_calls == 1
    assert adapter.calls == [False, True, True]

    monitor = engine.read_monitor(db)
    assert monitor["state"] == "CAUTION"
    assert monitor["blocked"] is False
    assert monitor["reconciliation"] == "matched"
    assert monitor["decision_id"] == third["decision_id"]
    assert monitor["differences"] == []


def test_mismatch_projects_differences_and_blocks(db: sqlite3.Connection) -> None:
    bar = _current_bar()
    fake = FakeReconciler(
        {
            "status": "mismatch",
            "differences": [
                {
                    "code": "POSITION_QTY",
                    "key": "BTC-USDT-SWAP",
                    "local": "1.26",
                    "remote": "1.00",
                    "blocking": True,
                }
            ],
        }
    )
    subject = engine.OfflineEngine(db, RecordingAdapter(), reconciler=fake)
    result = subject.run_round(now_ms=bar + 1_000, bar_ms=bar)

    assert result["status"] == "mismatch"
    assert result["sent"] == 0
    assert result["journal_called"] is False
    assert result["journal_status"] is None
    assert subject.journal_calls == 0
    assert result["blocked"] is True
    monitor = result["monitor"]
    assert monitor["reconciliation"] == "mismatch"
    assert monitor["blocked"] is True
    assert monitor["state"] in {"RECOVERY", "HALT"}
    assert len(monitor["differences"]) == 1
    line = monitor["differences"][0]
    assert isinstance(line, str)
    assert "POSITION_QTY" in line
    assert "local=1.26" in line
    assert "remote=1.00" in line

    status = subject.supervisor.status()
    assert status["freeze"]["active"] >= 1
    assert any("reconcile_mismatch" in reason for reason in status["reasons"])
    # 差异原值保留在 Supervisor 的对账视图里，未被替换。
    assert status["reconcile"]["differences"][0]["local"] == "1.26"


def test_unknown_reconcile_status_fails_fast(db: sqlite3.Connection) -> None:
    bar = _current_bar()
    fake = FakeReconciler({"status": "weird", "differences": []})
    subject = engine.OfflineEngine(db, RecordingAdapter(), reconciler=fake)

    with pytest.raises(engine.EngineInterfaceError):
        subject.run_round(now_ms=bar + 1_000, bar_ms=bar)
    assert subject.journal_calls == 0
    assert subject.sent_total == 0


def test_bad_adapter_payload_fails_fast(db: sqlite3.Connection) -> None:
    class BadAdapter:
        name = "bad-payload"

        def snapshot(self, now_ms: int, *, read_only: bool = False) -> dict:
            return {"positions": []}

    bar = _current_bar()
    subject = engine.OfflineEngine(db, BadAdapter())
    with pytest.raises(engine.EngineInterfaceError):
        subject.run_round(now_ms=bar + 1_000, bar_ms=bar)
    assert subject.journal_calls == 0


def test_adapter_without_read_only_keyword_is_supported(
    db: sqlite3.Connection,
) -> None:
    class LegacyAdapter:
        name = "legacy-signature"

        def __init__(self) -> None:
            self.calls = 0

        def snapshot(self, now_ms: int) -> tuple:
            self.calls += 1
            return sample_snapshots()

    bar = _current_bar()
    adapter = LegacyAdapter()
    subject = engine.OfflineEngine(db, adapter)
    result = subject.run_round(now_ms=bar + 1_000, bar_ms=bar)

    assert result["status"] == "matched"
    assert result["sent"] == 1
    assert adapter.calls == 1


# ---------------------------------------------------------------------------
# 同小时去重与旧锁
# ---------------------------------------------------------------------------


def test_same_hour_dedupe_across_restart(db: sqlite3.Connection) -> None:
    bar = _current_bar()
    first = engine.OfflineEngine(db, RecordingAdapter()).run_round(
        now_ms=bar + 1_000, bar_ms=bar
    )
    second = engine.OfflineEngine(db, RecordingAdapter()).run_round(
        now_ms=bar + 2_000, bar_ms=bar
    )

    assert first["sent"] == 1
    assert second["sent"] == 0
    assert second["decision_id"] == first["decision_id"]
    assert second["journal_status"] == "ALREADY_FILLED"
    assert db.execute("SELECT COUNT(*) FROM v42_decision").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM v42_fill").fetchone()[0] == 1

    monitor = engine.read_monitor(db)
    assert monitor["decision_id"] == first["decision_id"]
    assert monitor["blocked"] is False


def test_legacy_lock_blocks_until_manual_approval(db: sqlite3.Connection) -> None:
    bar = _current_bar()
    db.execute(
        "CREATE TABLE safety_latches ("
        "id INTEGER PRIMARY KEY, reason TEXT, active INTEGER, created_at TEXT)"
    )
    db.execute(
        "INSERT INTO safety_latches (reason, active, created_at) "
        "VALUES ('demo_daily_loss_limit', 1, '2026-12-12T20:00:00+08:00')"
    )
    db.commit()

    subject = engine.OfflineEngine(db, RecordingAdapter())
    blocked = subject.run_round(now_ms=bar + 1_000, bar_ms=bar)
    status = subject.supervisor.status()

    assert status["freeze"]["inherited_active"] == 1
    assert status["freeze"]["auto_release_forbidden"] is True
    assert status["blocked"] is True
    assert subject.supervisor.can_open() is False
    assert blocked["sent"] == 0
    assert blocked["journal_called"] is False
    assert blocked["journal_status"] is None
    assert blocked["decision_id"] is None
    assert subject.journal_calls == 0
    assert any("inherited_freeze" in reason for reason in blocked["monitor"]["reasons"])

    latch_id = status["freeze"]["latches"][0]["latch_id"]
    with pytest.raises(ValueError):
        subject.supervisor.release_latch(latch_id, approval_id="not-exist")
    approval = subject.supervisor.grant_approval(
        "unfreeze", freeze_id=latch_id, approver="owner", ttl_s=300
    )
    assert subject.supervisor.release_latch(latch_id, approval_id=approval) is True

    opened = subject.run_round(now_ms=bar + 2_000, bar_ms=bar)
    assert opened["sent"] == 1
    assert opened["journal_called"] is True
    assert subject.journal_calls == 1
    assert opened["state"] == "CAUTION"
    assert engine.read_monitor(db)["blocked"] is False


def test_hourly_loop_uses_one_decision_per_hour(db: sqlite3.Connection) -> None:
    start = _current_bar() - engine.HOUR_MS
    results = engine.run_hourly_loop(db, cycles=2, start_ms=start)

    assert [item["bar_ms"] for item in results] == [
        start,
        start + engine.HOUR_MS,
    ]
    assert [item["sent"] for item in results] == [1, 1]
    assert results[0]["decision_id"] != results[1]["decision_id"]
    assert db.execute("SELECT COUNT(*) FROM v42_decision").fetchone()[0] == 2
    monitor = engine.read_monitor(db)
    assert monitor["market_ms"] == start + engine.HOUR_MS


# ---------------------------------------------------------------------------
# 脱敏与看板读取
# ---------------------------------------------------------------------------


def test_adapter_error_text_is_sanitized(db: sqlite3.Connection) -> None:
    secret = "AKIAFAKE1234567890SECRET"

    class SecretAdapter:
        name = "secret-adapter"

        def snapshot(self, now_ms: int, *, read_only: bool = False) -> dict:
            raise ConnectionError(
                'headers={"OK-ACCESS-KEY": "%s"} api_key=%s' % (secret, secret)
            )

    bar = _current_bar()
    subject = engine.OfflineEngine(db, SecretAdapter())
    result = subject.run_round(now_ms=bar + 1_000, bar_ms=bar)

    assert result["status"] == "offline"
    dump = _dump_db(db) + json.dumps(engine.read_monitor(db), ensure_ascii=False)
    assert secret not in dump
    assert "***" in dump


def test_read_monitor_before_any_projection_returns_none(
    workdir: Path,
) -> None:
    conn = sqlite3.connect(workdir / "empty.db")
    try:
        assert engine.read_monitor(conn) is None
    finally:
        conn.close()


def test_protection_summary_recognises_algos() -> None:
    _local, remote = sample_snapshots()
    text = engine.protection_summary(remote)
    assert text == "algos=1;live=1;reduce_only=1;triggers=46599"
    assert engine.protection_summary({}) == "protection=unverified"
    assert engine.protection_summary(None) == "protection=unverified"
