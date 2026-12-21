"""M01-A2、M02-A1 与 T01 的作废语义。单次以可得时点确定有效修订。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from v5.data import DataEngine, SPOT
from v5.data.contracts import HOUR, stamp
from v5.strategy import history_view, scenario_events

T = datetime(2026, 1, 1, 10, tzinfo=UTC)


def at(seconds):
    return stamp(T + timedelta(seconds=seconds))


def test_m02_a1_t01_authoritative_retraction_recovery_and_frozen_history(tmp_path):
    db = DataEngine(tmp_path / "revocation.db")
    base = scenario_events(T, instrument_id=SPOT)[2]
    prior = scenario_events(T - HOUR, instrument_id=SPOT)[2]
    db.ingest([base, prior])

    def bars(seconds):
        return db.get_bars([SPOT], "1h", T - HOUR, T, at(seconds))

    before = bars(5)
    original = db.get_features([SPOT], ["close", "return_1h"], at(5))
    assert original["status"] == "READY"
    partial = {
        **base,
        "revision_seq": 5,
        "is_final": False,
        "event_id": "unfinished",
        "available_at": at(10),
    }
    assert db.ingest([partial])["counts"] == {"retained": 1}
    assert bars(11) == before
    # 非明确作废、时间不明与未完结信息均不会撤回一条已完结的历史。
    missing = {
        **base,
        "revision_seq": 8,
        "quality_status": "missing",
        "event_id": "missing",
        "available_at": at(13),
    }
    unknown = {
        **base,
        "revision_seq": 9,
        "quality_status": "invalid",
        "event_id": "unknown",
        "available_at": None,
        "availability_basis": "unknown",
    }
    assert db.ingest([missing, unknown])["counts"] == {"retained": 2}
    assert bars(15) == before
    deleted = {
        **base,
        "revision_seq": 2,
        "quality_status": "invalid",
        "event_id": "withdrawn",
        "available_at": at(20),
    }
    for name in ("open", "high", "low", "close"):
        deleted.pop(name)
    assert db.ingest([deleted])["counts"] == {"revoked": 1}
    assert bars(19) == before and bars(20) == []
    assert db.audit_bars([SPOT], T - HOUR, T, at(25))["counts"] == {"REVOKED": 1}
    after = db.get_features([SPOT], ["close", "return_1h"], at(25))
    assert after["status"] == "NO_NEW_DECISION"
    assert after["items"][SPOT]["values"] == {"close": None, "return_1h": None}
    assert set(after["items"][SPOT]["field_status"].values()) == {"REVOKED"}
    assert db.get_features([SPOT], ["close", "return_1h"], at(5)) == original
    old = db.get_snapshot(original["snapshot_ids"][SPOT], at(25))
    assert old["body"]["values"]["close"] == base["close"]
    all_events = [x["event"] for x in db.iter_market_events(T - HOUR, at(30))]
    assert [x["quality_status"] for x in all_events] == ["valid", "valid", "invalid"]
    view = history_view(all_events, at(25), fast=1, slow=2)
    assert view["direction"] is None and "HISTORY_REVOKED" in view["reasons"]
    assert db.affected_snapshots(all_events[-1]["version_id"]) == [
        after["snapshot_ids"][SPOT]
    ]
    restored = {
        **base,
        "revision_seq": 3,
        "event_id": "recovered",
        "available_at": at(30),
    }
    db.ingest([restored])
    assert bars(29) == [] and bars(30)[0]["revision_seq"] == 3
    assert bars(19) == before


def test_m02_a1_t01_invalid_latest_field_must_not_restore_older_quote(tmp_path):
    db = DataEngine(tmp_path / "quotes.db")
    source = scenario_events(T, instrument_id=SPOT)
    ask = next(item for item in source if item.get("field") == "ask_price")
    db.ingest(
        [
            *source,
            {**ask, "event_id": "old", "event_time": stamp(T - timedelta(seconds=4))},
        ]
    )
    revoked = {
        **ask,
        "event_id": "retracted",
        "revision_seq": 2,
        "quality_status": "invalid",
        "available_at": at(10),
        "value": None,
    }
    db.ingest([revoked])
    assert db.get_market_snapshot([SPOT], at(6))["status"] == "READY"
    latest = db.get_market_snapshot([SPOT], at(10))
    assert latest["status"] == "NO_NEW_DECISION"
    assert latest["items"][SPOT]["ask_price"] is None
    assert f"{SPOT}:ask_price:REVOKED" in latest["reasons"]


def test_t01_t04_estimated_retraction_changes_only_explicit_research(tmp_path):
    """R3 §1.2、G1 严格历史时点不可用估计记录，包括控制事件。"""
    path = tmp_path / "two-views.db"
    strict = DataEngine(path)
    research = DataEngine(path, allow_estimated=True)
    first = scenario_events(T, instrument_id=SPOT)[2]
    strict.ingest([first])

    def query(engine, second):
        return engine.get_bars([SPOT], "1h", T - HOUR, T, at(second))

    observed = query(strict, 5)
    original = strict.get_features([SPOT], "close", at(40))
    amended = {
        **first,
        "event_id": "withdraw-archive",
        "revision_seq": 2,
        "quality_status": "invalid",
        "availability_basis": "estimated",
        "availability_model_version": "estimated-close-plus-30s",
        "received_at": None,
        "ingested_at": None,
        "validated_at": None,
        "available_at": at(30),
    }
    assert strict.ingest([amended])["counts"] == {"revoked": 1}
    assert query(strict, 40) == query(research, 29) == observed
    assert strict.get_features([SPOT], "close", at(40)) == original
    assert query(research, 30) == []
    after = research.get_features([SPOT], "close", at(40))
    assert after["status"] == "NO_NEW_DECISION"
    assert after["items"][SPOT]["field_status"]["close"] == "REVOKED"
    assert [
        event["event"]["revision_seq"] for event in strict.iter_market_events(T, at(50))
    ] == [1]
    assert [
        event["event"]["revision_seq"]
        for event in research.iter_market_events(T, at(50))
    ] == [1, 2]
    # 作废另有可核实的接收、校验及发布记录后，两种读取方式均在其实际发布时刻阻断。
    confirmed = {
        **first,
        "event_id": "withdraw-observed",
        "revision_seq": 3,
        "quality_status": "invalid",
        "received_at": at(51),
        "ingested_at": at(52),
        "validated_at": at(53),
        "available_at": at(54),
    }
    assert strict.ingest([confirmed])["counts"] == {"revoked": 1}
    assert (
        query(strict, 53) == observed and query(strict, 54) == query(research, 54) == []
    )
    assert strict.get_features([SPOT], "close", at(40)) == original
