"""V4.2 S1–S2 日志内核测试（先于实现编写）。

覆盖：唯一小时决策号、审批摘要、发送日志连续性、幂等客户号、崩溃恢复
D1/D2/D3、过期规则、验收场景 2/15 证据，以及 demo_cycle 禁发与单次发送。

只使用标准库与 pytest；不访问网络、账户、密钥或原始运行目录。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

BUILD = Path(__file__).resolve().parents[1]
if str(BUILD) not in sys.path:
    sys.path.insert(0, str(BUILD))

_SPEC = importlib.util.spec_from_file_location(
    "v42_journal_t", BUILD / "runtime" / "journal.py"
)
jm = importlib.util.module_from_spec(_SPEC)
sys.modules["v42_journal_t"] = jm
_SPEC.loader.exec_module(jm)

HOUR = jm.HOUR_MS
T0 = (1_780_000_000_000 // HOUR) * HOUR


@pytest.fixture()
def jdb(tmp_path):
    path = tmp_path / "journal.sqlite"
    db = jm.connect(path)
    journal = jm.Journal(db)
    try:
        yield db, journal, path
    finally:
        db.close()


def _decision(j, *, bar=T0, now=None, inputs=None):
    return j.ensure_decision(
        bar_ms=bar,
        decision_at_ms=bar if now is None else now,
        valid_until_ms=bar + jm.DECISION_VALID_MS,
        inputs=jm.demo_inputs(bar) if inputs is None else inputs,
    )


def _prepare(j, decision, *, now=T0 + 1000, expires=None, action="OPEN"):
    if expires is None:
        expires = T0 + jm.INTENT_VALID_MS
    return j.prepare_intent(
        decision["decision_id"],
        action=action,
        side=jm.APPROVED_SAMPLE["side"],
        size=jm.APPROVED_SAMPLE["size"],
        price=jm.APPROVED_SAMPLE["price"],
        reduce_only=jm.APPROVED_SAMPLE["reduce_only"],
        now_ms=now,
        expires_at_ms=expires,
    )


def _approve(j, intent, *, now=T0 + 1000, expires=None):
    if expires is None:
        expires = T0 + jm.DECISION_VALID_MS
    return j.approve(
        intent["intent_id"],
        max_size=jm.APPROVED_SAMPLE["max_size"],
        rule_version=jm.APPROVED_SAMPLE["rule_version"],
        approver=jm.APPROVED_SAMPLE["approver"],
        approved_at_ms=now,
        expires_at_ms=expires,
    )


def test_tables_created(jdb):
    db, _journal, _path = jdb
    names = {
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    expected = {
        "v42_schema_meta",
        "v42_decision",
        "v42_decision_attempt",
        "v42_approval",
        "v42_intent",
        "v42_send_log",
        "v42_order",
        "v42_fill",
        "v42_ledger",
        "v42_checkpoint",
        "v42_freeze",
        "v42_conflict",
        "v42_evidence",
    }
    assert expected <= names
    assert all(name.startswith("v42_") for name in expected)


def test_same_hour_one_decision(jdb):
    db, j, _path = jdb
    first = _decision(j)
    repeat = _decision(j, now=T0 + 1000)
    assert repeat["decision_id"] == first["decision_id"]
    assert first["created"] is True
    assert repeat["created"] is False

    changed = _decision(j, inputs={"bar_ms": T0, "signal": "short"})
    assert changed["decision_id"] == first["decision_id"]
    assert changed["inputs_conflict"] is True

    count = db.execute("SELECT COUNT(*) FROM v42_decision").fetchone()[0]
    attempts = db.execute("SELECT COUNT(*) FROM v42_decision_attempt").fetchone()[0]
    assert count == 1
    assert attempts == 3


def test_prepare_intent_idempotent(jdb):
    db, j, _path = jdb
    decision = _decision(j)
    one = _prepare(j, decision)
    two = _prepare(j, decision, now=T0 + 2000)
    assert two["intent_id"] == one["intent_id"]
    assert two["cl_ord_id"] == one["cl_ord_id"]
    assert one["created"] is True and two["created"] is False
    assert len(one["cl_ord_id"]) <= 32
    assert one["cl_ord_id"].isalnum()
    assert db.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 1


def test_approval_digest_tamper_blocks(jdb):
    db, j, _path = jdb
    decision = _decision(j)
    intent = _prepare(j, decision)
    approval = _approve(j, intent)
    assert len(approval["approval_digest"]) == 64
    assert approval["approval_summary"]["short"] == approval["approval_digest"][:16]

    db.execute(
        "UPDATE v42_approval SET approval_digest=? WHERE approval_id=?",
        ("0" * 64, approval["approval_id"]),
    )
    db.commit()
    exchange = jm.MemoryExchange()
    with pytest.raises(jm.ApprovalError):
        jm.execute_intent(j, exchange, intent["intent_id"], now_ms=T0 + 2000)
    assert exchange.submissions() == []
    assert j.get_intent(intent["intent_id"])["status"] == "PREPARED"


def test_approval_expiry_blocks(jdb):
    _db, j, _path = jdb
    decision = _decision(j)
    intent = _prepare(j, decision)
    _approve(j, intent, expires=T0 + 5000)
    exchange = jm.MemoryExchange()
    with pytest.raises(jm.ApprovalError):
        jm.execute_intent(j, exchange, intent["intent_id"], now_ms=T0 + 10_000)
    assert exchange.submissions() == []


def test_send_log_chain_and_double_send(jdb):
    _db, j, _path = jdb
    decision = _decision(j)
    intent = _prepare(j, decision)
    with pytest.raises(jm.ApprovalError):
        j.mark_sending(intent["intent_id"], now_ms=T0 + 1500)  # 未审批不可发送
    _approve(j, intent)
    j.mark_sending(intent["intent_id"], now_ms=T0 + 1600)
    with pytest.raises(jm.StateConflict):
        j.mark_sending(intent["intent_id"], now_ms=T0 + 1700)
    events = [item["event"] for item in j.send_log(intent["intent_id"])]
    assert events == ["PREPARED", "SENDING"]


def test_recover_prepared_archives_without_send(jdb):
    _db, j, _path = jdb
    decision = _decision(j)
    intent = _prepare(j, decision)
    _approve(j, intent)
    exchange = jm.MemoryExchange()
    result = j.recover(now_ms=T0 + 2000)
    assert [item["cl_ord_id"] for item in result["not_sent"]] == [intent["cl_ord_id"]]
    assert j.get_intent(intent["intent_id"])["status"] == "UNSENT_ARCHIVED"
    assert exchange.submissions() == []
    # 归档后同小时不得补发
    again = jm.execute_intent(j, exchange, intent["intent_id"], now_ms=T0 + 3000)
    assert again["sent"] == 0
    assert exchange.submissions() == []


def test_unknown_never_resent(jdb):
    _db, j, _path = jdb
    decision = _decision(j)
    intent = _prepare(j, decision)
    _approve(j, intent)
    j.mark_sending(intent["intent_id"], now_ms=T0 + 1500)
    j.record_unknown(intent["intent_id"], now_ms=T0 + 1600, reason="回执丢失")
    exchange = jm.MemoryExchange()
    result = j.recover(now_ms=T0 + 2000)
    assert [item["cl_ord_id"] for item in result["unknown"]] == [intent["cl_ord_id"]]
    assert result["unknown"][0]["action"] == "QUERY_ORIGINAL_NO_RESEND"
    again = jm.execute_intent(j, exchange, intent["intent_id"], now_ms=T0 + 3000)
    assert again["sent"] == 0
    assert exchange.submissions() == []
    # 过期仍未知：保持未知并升级人工
    expired = j.expire_due(now_ms=T0 + jm.INTENT_VALID_MS + 1000)
    assert j.get_intent(intent["intent_id"])["status"] == "UNKNOWN"
    assert expired["escalated"]
    reasons = {item["reason_code"] for item in j.active_freezes()}
    assert "UNKNOWN_ORDER_PAST_EXPIRY" in reasons


def test_prepared_expiry_archives(jdb):
    _db, j, _path = jdb
    decision = _decision(j)
    intent = _prepare(j, decision, expires=T0 + 10_000)
    _approve(j, intent)
    result = j.expire_due(now_ms=T0 + 20_000)
    assert [item["intent_id"] for item in result["expired"]] == [intent["intent_id"]]
    assert j.get_intent(intent["intent_id"])["status"] == "EXPIRED"
    assert not result["escalated"]


def test_query_rejects_field_mismatch(jdb):
    db, j, _path = jdb
    decision = _decision(j)
    intent = _prepare(j, decision)
    _approve(j, intent)
    j.mark_sending(intent["intent_id"], now_ms=T0 + 1500)
    exchange = jm.MemoryExchange()
    exchange.submit(
        cl_ord_id=intent["cl_ord_id"],
        side="buy",
        size="0.02",
        price=intent["price"],
        ts_ms=T0 + 1600,
        fill=True,
    )
    result = j.query_and_verify(intent["cl_ord_id"], exchange, now_ms=T0 + 1700)
    assert result["verified"] is False
    assert result["status"] == "CONFLICT"
    assert db.execute("SELECT COUNT(*) FROM v42_fill").fetchone()[0] == 0
    assert any(
        item["reason_code"] == "ORDER_FIELD_MISMATCH" for item in j.active_freezes()
    )


def test_scenario_2_evidence(jdb):
    db, _journal, path = jdb
    result = jm.exercise(db, 2)
    assert result["passed"] is True
    assert [item["stage"] for item in result["stages"]] == ["D1", "D2", "D3"]
    assert all(item["killed"] for item in result["stages"])
    assert all(item["ok"] for item in result["assertions"])
    evidence_file = path.parent / "evidence_scenario_2.json"
    evidence_file.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert evidence_file.stat().st_size > 0
    assert json.loads(evidence_file.read_text(encoding="utf-8"))["scenario"] == 2
    stored = db.execute(
        "SELECT payload_json FROM v42_evidence WHERE scenario=2"
    ).fetchone()
    assert json.loads(stored[0])["scenario"] == 2


def test_scenario_15_evidence(jdb):
    db, _journal, path = jdb
    result = jm.exercise(db, 15)
    assert result["passed"] is True
    assert result["decision_rows"] == 1
    assert result["sent_total"] == 1
    assert all(item["ok"] for item in result["assertions"])
    evidence_file = path.parent / "evidence_scenario_15.json"
    evidence_file.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    stored = db.execute(
        "SELECT payload_json FROM v42_evidence WHERE scenario=15"
    ).fetchone()
    assert json.loads(stored[0])["scenario"] == 15


def test_demo_cycle_blocked_forbids_send(jdb):
    db, _journal, _path = jdb
    result = jm.demo_cycle(db, can_open=False, bar_ms=T0, now_ms=T0 + 1000)
    assert result["sent"] == 0
    assert result["status"] == "BLOCKED"
    assert result["exchange_submissions"] == 0
    assert result["decision_id"]
    assert db.execute("SELECT COUNT(*) FROM v42_send_log").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 0


def test_demo_cycle_sends_once_per_hour(jdb):
    db, _journal, _path = jdb
    first = jm.demo_cycle(db, can_open=True, bar_ms=T0, now_ms=T0 + 1000)
    assert first["sent"] == 1
    assert first["status"] == "FILLED"
    assert first["exchange_submissions"] == 1
    second = jm.demo_cycle(db, can_open=True, bar_ms=T0, now_ms=T0 + 2000)
    assert second["decision_id"] == first["decision_id"]
    assert second["cl_ord_id"] == first["cl_ord_id"]
    assert second["sent"] == 0
    assert second["exchange_submissions"] == 1
    assert db.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM v42_fill").fetchone()[0] == 1


def test_demo_cycle_expired_replay_only(jdb):
    db, _journal, _path = jdb
    late = T0 + jm.DECISION_VALID_MS + 1000
    result = jm.demo_cycle(db, can_open=True, bar_ms=T0, now_ms=late)
    assert result["sent"] == 0
    assert result["status"] == "EXPIRED"
    assert result["exchange_submissions"] == 0
    assert db.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM v42_send_log").fetchone()[0] == 0
