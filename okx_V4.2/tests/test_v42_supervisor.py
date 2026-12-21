"""V4.2 运行管理（S1）离线自测。

覆盖草案场景 1、6（冻结继承）、8、9、12、14，以及五态、冻结审批、
心跳、重试分级、连接预算和告警去重等接口约定。全部为离线注入，不访问网络、
账户或原始运行目录。
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

BUILD_ROOT = Path(__file__).resolve().parents[1]
if str(BUILD_ROOT) not in sys.path:
    sys.path.insert(0, str(BUILD_ROOT))

from runtime.supervisor import (  # noqa: E402
    FIVE_STATES,
    Supervisor,
    exercise,
)

# 仅用于演练的伪凭据，不含任何真实密钥。
FAKE_SECRETS = {
    "api_key": "AKIAFAKE1234567890SECRET",
    "secret_key": "topsecretvalue9876543210",
    "passphrase": "hunter2SuperSecret",
    "bearer": "eyJhbGciOiJIUzI1NiJ9.fakeBearerPayload",
    "sk": "sk-live-abcdef0123456789",
}


def _connect(tmp_path: Path, name: str = "v42.db") -> sqlite3.Connection:
    """创建独立临时库，避免并行测试互相影响。"""
    conn = sqlite3.connect(tmp_path / name)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {row[0] for row in rows}


def _dump_db(conn: sqlite3.Connection) -> str:
    """把整库可读内容拼成文本，供脱敏扫描使用。"""
    chunks: list[str] = []
    for (table,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall():
        for row in conn.execute(f'SELECT * FROM "{table}"').fetchall():
            chunks.append("|".join("" if v is None else str(v) for v in row))
    return "\n".join(chunks)


def _json_roundtrip(value: object) -> object:
    return json.loads(json.dumps(value, ensure_ascii=False))


def test_constructor_creates_tables_and_status_contract(tmp_path: Path) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn)
        status = sup.status()

        # 状态必须是可 JSON 序列化的五态之一，且默认为恢复核验、禁止开仓。
        assert _json_roundtrip(status) == status
        assert status["state"] in FIVE_STATES
        assert status["state"] == status["state"].upper()
        assert status["blocked"] is True
        assert isinstance(status["reasons"], list)
        for key in ("heartbeat", "alerts", "clock", "freeze", "failures"):
            assert key in status
        assert status["heartbeat"]["fresh"] is True
        assert sup.can_open() is False

        tables = _table_names(conn)
        internal = {"safety_latches", "sqlite_sequence"}
        v42_tables = {name for name in tables if name.startswith("v42_")}
        assert len(v42_tables) >= 10
        assert all(name.startswith("v42_") for name in tables - internal)
        assert "v42_runtime_state" in tables
        assert "v42_freeze_latches" in tables
        assert "v42_reconcile_batches" in tables
        assert "v42_alerts" in tables
    finally:
        conn.close()


def test_production_default_never_opens_even_when_matched(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn)  # test_mode=False：默认无风险参数
        result = sup.reconcile({"status": "matched", "differences": []})
        status = sup.status()

        assert result["status"] == "matched"
        assert status["state"] == "RECOVERY"
        assert status["blocked"] is True
        assert any("risk_params" in reason for reason in status["reasons"])
        assert sup.can_open() is False
    finally:
        conn.close()


def test_test_mode_matched_reconcile_recovers_to_caution(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        assert sup.can_open() is False

        sup.reconcile({"status": "matched", "differences": []})
        status = sup.status()

        assert status["state"] == "CAUTION"
        assert status["blocked"] is False
        assert status["risk"]["params_approved"] is True
        assert sup.can_open() is True
        # 谨慎态不是正常态，仍需观察与降额参数。
        assert status["state"] != "NORMAL"
    finally:
        conn.close()


def test_reconcile_mismatch_freezes_and_keeps_both_values(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        sup.reconcile({"status": "matched", "differences": []})
        assert sup.can_open() is True

        differences = [
            {
                "field": "position_btc",
                "local": "0.0126",
                "exchange": "0.0100",
                "kind": "quantity",
            }
        ]
        sup.reconcile({"status": "mismatch", "differences": differences})

        status = sup.status()
        assert status["blocked"] is True
        assert status["state"] in {"RECOVERY", "HALT"}
        assert sup.can_open() is False
        assert status["freeze"]["active"] >= 1
        assert status["reconcile"]["differences"] == differences
        assert status["reconcile"]["status"] == "mismatch"

        # 同一次故障不能靠再次匹配自动解冻。
        sup.reconcile({"status": "matched", "differences": []})
        after = sup.status()
        assert after["state"] in {"RECOVERY", "HALT"}
        assert after["blocked"] is True
        assert sup.can_open() is False
        assert any("reconcile_mismatch" in r for r in after["reasons"])
    finally:
        conn.close()


def test_reconcile_pending_keeps_restriction(tmp_path: Path) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        sup.reconcile({"status": "matched", "differences": []})
        sup.reconcile({"status": "pending", "differences": []})

        status = sup.status()
        assert status["state"] == "RECOVERY"
        assert status["blocked"] is True
        assert status["reconcile"]["status"] == "pending"
        assert any("reconcile_pending" in r for r in status["reasons"])
        assert sup.can_open() is False

        with pytest.raises(ValueError):
            sup.reconcile({"status": "unknown", "differences": []})
    finally:
        conn.close()


def test_freeze_persists_across_restart_and_requires_one_shot_approval(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        first = Supervisor(conn, test_mode=True)
        first.freeze("manual_operator_hold")
        latch = first.status()["freeze"]["latches"][0]
        latch_id = latch["latch_id"]

        second = Supervisor(conn, test_mode=True)  # 模拟重启
        status = second.status()
        assert status["state"] == "RECOVERY"
        assert status["blocked"] is True
        assert any(item["latch_id"] == latch_id for item in status["freeze"]["latches"])

        second.reconcile({"status": "matched", "differences": []})
        assert second.status()["state"] == "RECOVERY"
        assert second.can_open() is False

        # 未获批准不得解除；批准一次性消费。
        with pytest.raises(ValueError):
            second.release_latch(latch_id, approval_id="not-exist")
        approval = second.grant_approval(
            "unfreeze", freeze_id=latch_id, approver="owner", ttl_s=300
        )
        assert second.consume_approval(approval) is True
        assert second.consume_approval(approval) is False

        fresh_approval = second.grant_approval(
            "unfreeze", freeze_id=latch_id, approver="owner", ttl_s=300
        )
        assert second.release_latch(latch_id, approval_id=fresh_approval) is True
        second.reconcile({"status": "matched", "differences": []})
        assert second.status()["state"] == "CAUTION"
        assert second.can_open() is True
    finally:
        conn.close()


def test_legacy_active_latch_is_inherited_and_never_auto_released(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        # 旧库 safety_latches 表，active=1 的旧锁必须继承且禁止自动解除。
        conn.execute(
            "CREATE TABLE safety_latches ("
            "id INTEGER PRIMARY KEY, reason TEXT, active INTEGER, created_at TEXT)"
        )
        conn.execute(
            "INSERT INTO safety_latches (reason, active, created_at) "
            "VALUES ('demo_daily_loss_limit', 1, '2026-12-12T20:00:00+08:00')"
        )
        conn.execute(
            "INSERT INTO safety_latches (reason, active, created_at) "
            "VALUES ('already_released', 0, '2026-12-01T00:00:00+08:00')"
        )
        conn.commit()

        sup = Supervisor(conn, test_mode=True)
        status = sup.status()
        assert status["blocked"] is True
        assert status["freeze"]["inherited_active"] == 1
        assert status["freeze"]["auto_release_forbidden"] is True
        assert any("inherited_freeze" in reason for reason in status["reasons"])
        assert status["state"] in {"RECOVERY", "HALT"}

        # 匹配对账也不会自动清旧锁。
        sup.reconcile({"status": "matched", "differences": []})
        assert sup.can_open() is False
        assert sup.status()["state"] in {"RECOVERY", "HALT"}
        active = conn.execute(
            "SELECT COUNT(*) FROM v42_freeze_latches WHERE active=1 AND inherited=1"
        ).fetchone()[0]
        assert active == 1

        # 只有显式人工批准才能解除继承锁。
        latch = sup.status()["freeze"]["latches"][0]
        approval = sup.grant_approval(
            "unfreeze", freeze_id=latch["latch_id"], approver="owner", ttl_s=600
        )
        assert (
            sup.release_latch(
                latch["latch_id"], approval_id=approval, note="人工复核旧锁"
            )
            is True
        )
        sup.reconcile({"status": "matched", "differences": []})
        assert sup.status()["state"] == "CAUTION"
        assert sup.can_open() is True
    finally:
        conn.close()


def test_dependency_failures_retry_without_logic_count_or_freeze(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        for index in range(3):
            sup.failure("account_snapshot", ConnectionError(f"network down {index}"))

        status = sup.status()
        assert status["state"] == "RECOVERY"
        assert status["blocked"] is True
        assert sup.can_open() is False
        assert status["failures"]["by_class"]["dependency"] == 3
        assert status["failures"]["by_class"].get("logic", 0) == 0
        assert status["freeze"]["active"] == 0
        retry = status["failures"]["retry"]["account_snapshot"]
        assert retry["attempts"] == 3
        assert retry["next_delay_s"] > 0

        sup.reconcile({"status": "matched", "differences": []})
        assert sup.status()["state"] == "CAUTION"
        assert sup.can_open() is True
    finally:
        conn.close()


def test_three_consecutive_logic_failures_freeze_hard(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        sup.failure("order_state", RuntimeError("unexpected state"))
        sup.failure("order_state", RuntimeError("unexpected state"))
        assert sup.status()["freeze"]["active"] == 0

        sup.failure("order_state", RuntimeError("unexpected state"))
        status = sup.status()
        assert status["state"] == "HALT"
        assert status["blocked"] is True
        assert status["freeze"]["active"] == 1
        assert status["failures"]["by_class"]["logic"] == 3
        assert sup.can_open() is False

        restarted = Supervisor(conn, test_mode=True)
        assert restarted.can_open() is False
        assert restarted.status()["freeze"]["active"] == 1
    finally:
        conn.close()


def test_error_records_are_sanitized(tmp_path: Path) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        error = RuntimeError(
            'headers={"OK-ACCESS-KEY": "%s", "OK-ACCESS-PASSPHRASE": "%s"} '
            "response={api_key: %s, secret: %s}"
            % (
                FAKE_SECRETS["api_key"],
                FAKE_SECRETS["passphrase"],
                FAKE_SECRETS["api_key"],
                FAKE_SECRETS["secret_key"],
            )
        )
        error.__cause__ = ValueError("Bearer %s" % FAKE_SECRETS["bearer"])
        sup.failure("account_snapshot", error)
        sup.alert(
            "auth_failure",
            "account_snapshot",
            "dashboard",
            message="token=%s cookie=%s" % (FAKE_SECRETS["sk"], FAKE_SECRETS["bearer"]),
        )

        text = json.dumps(sup.status(), ensure_ascii=False) + _dump_db(conn)
        for secret in FAKE_SECRETS.values():
            assert secret not in text
        assert "***" in text
    finally:
        conn.close()


def test_clock_offset_rollback_hibernation_and_late_response(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        clean = sup.sample_clock(
            1000.0, local_wall_s=1000.0, monotonic_s=10.0, rtt_s=0.1
        )
        assert clean["trusted"] is True
        sup.reconcile({"status": "matched", "differences": []})
        assert sup.can_open() is True

        # 偏移超阈值：禁止新增，回到恢复核验。
        bad = sup.sample_clock(1030.0, local_wall_s=1000.0, monotonic_s=11.0, rtt_s=0.1)
        assert bad["trusted"] is False
        assert sup.status()["state"] == "RECOVERY"
        assert sup.can_open() is False
        assert any("clock_untrusted" in r for r in sup.status()["reasons"])

        # 偏差修正后允许重新对账恢复。
        clean_again = sup.sample_clock(
            1002.0, local_wall_s=1002.0, monotonic_s=13.0, rtt_s=0.1
        )
        assert clean_again["trusted"] is True
        sup.reconcile({"status": "matched", "differences": []})
        assert sup.can_open() is True

        # 单调时钟回拨必须立即失信。
        rollback = sup.sample_clock(
            1003.0, local_wall_s=1003.0, monotonic_s=10.0, rtt_s=0.1
        )
        assert rollback["rollback"] is True
        assert rollback["trusted"] is False
        assert sup.can_open() is False

        # 休眠唤醒（本地墙钟大幅跳跃）同样进入恢复。
        hibernation = sup.sample_clock(
            9005.0, local_wall_s=9005.0, monotonic_s=7613.0, rtt_s=0.1
        )
        assert hibernation["hibernation_suspected"] is True
        assert hibernation["trusted"] is False

        # 合法迟到响应（12 秒，超过旧 10 秒判断窗）不得误判为未来。
        late = sup.check_response_freshness(1020.0, received_wall_s=1032.0, rtt_s=12.0)
        assert late["future"] is False
        assert late["late"] is True
        assert late["acceptable"] is True

        future = sup.check_response_freshness(1100.0, received_wall_s=1000.0, rtt_s=0.2)
        assert future["future"] is True
        assert future["acceptable"] is False
    finally:
        conn.close()


def test_connection_budget_reuses_and_stays_bounded(tmp_path: Path) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        host = "api.demo.invalid"

        # 端口分配失败不增加连接存量，只累计依赖故障。
        for _ in range(20):
            sup.connection_attempt(host, error=OSError(10048, "port allocation failed"))
        status = sup.status()
        assert status["connections"]["failed_acquire"] == 20
        assert status["connections"]["created_total"] == 0
        assert status["connections"]["pool_size"] == 0
        assert status["failures"]["by_class"]["dependency"] == 20

        # 同主机成功请求复用连接，不随周期无界增长。
        for _ in range(20):
            result = sup.connection_attempt(host)
            assert result["ok"] is True
            sup.connection_release(host)
        status = sup.status()
        assert status["connections"]["created_total"] == 1
        assert status["connections"]["reused_total"] == 19
        assert status["connections"]["pool_size"] == 1
        assert status["connections"]["peak"] <= status["connections"]["max_pool"]
        assert (
            status["connections"]["created_total"] <= status["connections"]["max_pool"]
        )
    finally:
        conn.close()


def test_alert_dedupe_channel_failure_and_single_resend(
    tmp_path: Path,
) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        sup.reconcile({"status": "matched", "differences": []})
        sup.mark_channel_failed("notify", ConnectionError("webhook down"))

        first = sup.alert("network_port_exhausted", "connect", "notify")
        second = sup.alert("network_port_exhausted", "connect", "notify")
        assert first["alert_id"] == second["alert_id"]
        assert first["status"] == "queued"

        # 通道失败不阻塞对账。
        batch = sup.reconcile({"status": "matched", "differences": []})
        assert batch["status"] == "matched"

        status = sup.status()
        assert status["alerts"]["queued"] == 1
        assert status["alerts"]["channels"]["notify"]["healthy"] is False
        assert status["alerts"]["channel_incidents"] == 1

        sup.mark_channel_healthy("notify")
        assert sup.deliver_pending("notify") == 1
        assert sup.deliver_pending("notify") == 0

        delivered = sup.status()["alerts"]["items"]
        target = [item for item in delivered if item["stage"] == "connect"]
        assert len(target) == 1
        assert target[0]["status"] == "delivered"
        assert target[0]["resends"] == 1
        # 通道失效本身只记录为事故，不递归发送。
        incident = [item for item in delivered if item["status"] == "channel_incident"]
        assert len(incident) == 1
        assert incident[0]["attempts"] == 0
    finally:
        conn.close()


def test_heartbeat_stale_blocks_open_until_fresh(tmp_path: Path) -> None:
    conn = _connect(tmp_path)
    try:
        sup = Supervisor(conn, test_mode=True)
        sup.reconcile({"status": "matched", "differences": []})
        assert sup.can_open() is True

        sup.heartbeat(at=time.time() - 300)
        status = sup.status()
        assert status["heartbeat"]["fresh"] is False
        assert status["blocked"] is True
        assert any("heartbeat_stale" in reason for reason in status["reasons"])
        assert sup.can_open() is False

        sup.heartbeat()
        assert sup.status()["heartbeat"]["fresh"] is True
        assert sup.can_open() is True
    finally:
        conn.close()


@pytest.mark.parametrize("scenario", [1, 8, 9, 12, 14])
def test_exercise_scenarios_offline(tmp_path: Path, scenario: int) -> None:
    conn = _connect(tmp_path, f"scenario_{scenario}.db")
    try:
        result = exercise(conn, scenario)
        assert _json_roundtrip(result) == result
        assert result["scenario"] == scenario
        assert result["passed"] is True, result["assertions"]
        assert result["assertions"]
        assert all(item["passed"] for item in result["assertions"])
        assert result["evidence"]
    finally:
        conn.close()


def test_exercise_rejects_unknown_scenario(tmp_path: Path) -> None:
    conn = _connect(tmp_path, "unknown.db")
    try:
        with pytest.raises(ValueError):
            exercise(conn, 99)
    finally:
        conn.close()
