"""M01 归档、去重、可恢复接收和只读边界。"""

from datetime import UTC, datetime, timedelta
import hashlib
import json
import sqlite3

import pytest

from v5.data import PERP, SPOT, DataEngine
from v5.data.adapters import (
    ReadOnlyAdapter,
    read_archive,
    read_jsonl,
    read_published,
    source_manifest,
    funding_source,
)
from v5.data.contracts import CLOCK, HOUR, canonical, stamp
from v5.strategy import scenario_events

T = datetime(2026, 1, 1, 7, tzinfo=UTC)


def at(seconds=0):
    return T + timedelta(seconds=seconds)


def bar(ident=PERP):
    return scenario_events(T, instrument_id=ident)[2]


def read(engine, at_time, price_type="trade"):
    return engine.get_bars([PERP], "1h", T - HOUR, T, at_time, price_type=price_type)


def book(when, seq, previous, action="update", **changes):
    row = next(x for x in scenario_events(T) if x.get("field") == "last_price")
    row.pop("field")
    row.pop("value")
    return {
        **row,
        "kind": "book",
        "channel": "depth",
        "event_time": stamp(at(when)),
        "event_id": f"book-{when}",
        "sequence": seq,
        "previous": previous,
        "action": action,
        "bid_size": "5",
        "ask_size": "3",
        **{field: stamp(at(when + i)) for i, field in enumerate(CLOCK, 1)},
        **changes,
    }


def test_m01_a1_t02_separate_prices_assets_and_conflicts(tmp_path):
    """M01-A1 T02 现货、永续和标记价独立，重复事件只保留一次。"""
    engine = DataEngine(tmp_path / "events.db")
    record = bar()
    receipt = engine.ingest(
        [record, {**record, "price_type": "mark"}, record, bar(SPOT)]
    )
    assert receipt["counts"] == {"published": 3, "duplicate": 1}
    trade, mark = read(engine, at(4))[0], read(engine, at(4), "mark")[0]
    assert trade["raw_id"] != mark["raw_id"]
    assert engine.raw(trade["raw_id"]) == record
    assert len(engine.get_bars([SPOT, PERP], "1h", T - HOUR, T, at(4))) == 2
    assert engine.ingest([{**record, "low": "49000"}])["counts"] == {"quarantined": 1}
    issue = engine.issues()[0]
    assert issue["original_id"] == trade["raw_id"]
    assert engine.raw(issue["original_id"])["low"] == "50000"
    assert engine.raw(issue["raw_id"])["low"] == "49000"
    assert engine.get_features([PERP], "close", at(5))["status"] == "NO_NEW_DECISION"


def test_m01_a2_t01_final_never_replaced_by_partial(tmp_path):
    """M01-A2 T01 未收盘、收盘和迟到部分线各留原始证据。"""
    engine = DataEngine(tmp_path / "events.db")
    partial = {
        **bar(),
        "is_final": False,
        "event_id": "partial",
        "source_row": {"confirm": "0"},
    }
    engine.ingest([partial])
    assert read(engine, at(5)) == []
    engine.ingest([bar()])
    late = {
        **partial,
        "event_id": "late",
        "revision_seq": 2,
        "available_at": stamp(at(20)),
    }
    engine.ingest([late])
    assert [x["revision_seq"] for x in read(engine, at(30))] == [1]
    with engine.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM m01_raw").fetchone()[0] == 3
    wrong = {**partial, "is_final": True, "event_id": "contradiction"}
    assert engine.ingest([wrong])["counts"] == {"quarantined": 1}
    assert "confirm" in engine.issues()[0]["reason"]


def test_m01_a3_gap_reset_and_snapshot(tmp_path):
    """M01-A3 T28 前序引用允许跨号，不把小时成交量当成连续盘口。"""
    engine = DataEngine(tmp_path / "book.db")

    def feature(t):
        return engine.get_features([PERP], "book_imbalance", at(t))["items"][PERP]

    assert engine.ingest([book(0, 10, -1, "snapshot"), book(1, 15, 10)])["counts"] == {
        "published": 2
    }
    assert feature(5)["values"]["book_imbalance"] == 0.25
    engine.ingest([book(2, 16, 12), book(3, 17, 15)])
    assert feature(7)["field_status"]["book_imbalance"] == "BOOK_GAP"
    assert len(engine.issues()) == 2
    engine.ingest(
        [
            book(4, 20, -1, "snapshot"),
            book(5, 20, 20, "heartbeat"),
            book(6, 1, 20, "reset", reset_confirmed=True),
            book(7, 8, 1, ask_size="5"),
        ]
    )
    assert feature(11)["values"]["book_imbalance"] == 0.0
    assert feature(5)["values"]["book_imbalance"] == 0.25
    assert feature(70)["field_status"]["book_imbalance"] == "BOOK_STALE"
    engine.ingest([book(80, 8, 8, "heartbeat", ask_size="99")])
    assert feature(85)["field_status"]["book_imbalance"] == "BOOK_GAP"


def test_m01_a4_t22_batch_restart_ack_and_conflict(tmp_path):
    """M01-A4 T22 落盘后重启，未确认位置可重读，未发布时不能确认。"""
    db = tmp_path / "store.db"
    engine = DataEngine(db)
    batch = engine.stage([bar()], stream="BTC", cursor=0)
    assert read(engine, at(10)) == []
    with pytest.raises(ValueError, match="未持久"):
        engine.acknowledge(batch)
    assert engine.publish(batch)["counts"] == {"published": 1}
    recovered = DataEngine(db)
    assert recovered.cursor("BTC") == 0
    assert recovered.read_batch(batch)["records"] == [bar()]
    assert recovered.ingest([bar()], stream="BTC", cursor=0)["replayed"] is True
    assert recovered.cursor("BTC") == 1
    with pytest.raises(ValueError, match="游标"):
        recovered.ingest([bar()], stream="BTC", cursor=2)
    recovered.ingest([{**bar(), "high": "55000"}], stream="BTC", cursor=1)
    assert recovered.issues()[0]["reason"].startswith("RAW_CONFLICT")
    assert recovered.cursor("BTC") == 2
    assert read(recovered, at(10))[0]["high"] == "50000"


def test_m01_a5_t24_read_only_boundary_and_missing_pages():
    """M01-A5 T24 模拟发送后失联由 M06/M08 检查，此处仅验证真实出口恒关闭。"""
    adapter = ReadOnlyAdapter(
        [{"cursor": 0, "as_of": stamp(T), "positions": [], "last": False}]
    )
    assert adapter.read_account(T)["last"] is False
    assert adapter.read_account(T, 1)["status"] == "pending"
    assert adapter.read_account(at(1))["status"] == "pending"
    for call in (adapter.send_order, adapter.cancel_order, adapter.query_order):
        with pytest.raises(PermissionError):
            call({"client_order_id": "ORIGINAL"})


def test_t04_archive_clock_evidence_csv_and_json(tmp_path):
    """T04 未声明最终确认、未知时点和未开启估计的记录不得进入决策。"""
    csv_path = tmp_path / "btc.csv"
    csv_path.write_text(
        "ts,open,high,low,close,volume\n1767247200000,5,6,4,5,2\n", encoding="utf8"
    )
    options = {"start": T - HOUR, "end": T, "instrument_id": SPOT}
    with pytest.raises(ValueError, match="confirmed_only"):
        list(read_archive(csv_path, **options))
    unknown = list(read_archive(csv_path, **options, confirmed_only=True))
    assert source_manifest(unknown)["timestamp_units"] == ["ms"]
    engine = DataEngine(tmp_path / "archive.db")
    assert engine.ingest(unknown)["counts"] == {"retained": 1}
    assert engine.audit_bars([SPOT], T - HOUR, T, at(60))["counts"] == {
        "UNKNOWN_TIME": 1
    }
    estimated = list(
        read_archive(csv_path, **options, delay_seconds=60, confirmed_only=True)
    )
    source = tmp_path / "records.jsonl"
    source.write_text(canonical(estimated[0]) + "\n", encoding="utf8")
    other = DataEngine(tmp_path / "est.db")
    other.ingest(read_jsonl(source))
    assert other.get_bars([SPOT], "1h", T - HOUR, T, at(70)) == []
    enabled = DataEngine(other.path, allow_estimated=True)
    assert not enabled.get_bars([SPOT], "1h", T - HOUR, T, at(59))
    actual = enabled.get_bars([SPOT], "1h", T - HOUR, T, at(60))[0]
    assert actual["close"] == "5" and actual["received_at"] is None
    assert source_manifest(estimated, archive_path=csv_path)["file_hashes"] == [
        hashlib.sha256(csv_path.read_bytes()).hexdigest()
    ]
    with csv_path.open("a", encoding="utf8") as stream:
        stream.write("1767250800000,100,100,100,100,8\n")
    extended = list(
        read_archive(csv_path, **options, delay_seconds=60, confirmed_only=True)
    )
    assert extended == estimated
    estimated_id = enabled.get_features([SPOT], "close", at(60))["snapshot_ids"][SPOT]
    assert other.get_snapshot(estimated_id, at(60)) is None
    with enabled.transaction(write=True) as conn:
        conn.execute("UPDATE m02_versions SET available_at=?", (stamp(at(1)),))
    with pytest.raises(ValueError, match="索引不符"):
        enabled.get_bars([SPOT], "1h", T - HOUR, T, at(2))


def test_t27_json_contract_currency_and_secret_rejection(tmp_path):
    """T27 T24 旧版本冲突、缺字段及错误单位被隔离，凭据类字段不得落盘。"""
    engine = DataEngine(tmp_path / "q.db")
    valid = {**bar(), "close": "50000.00000000000000001", "high": "50001"}
    bad = [
        {**valid, "event_id": "old", "schema_version": "2.0"},
        {**valid, "event_id": "unit", "price_unit": "BTC/USDT"},
        {k: v for k, v in {**valid, "event_id": "missing"}.items() if k != "close"},
        {**valid, "event_id": "float", "close": 50000.0},
    ]
    assert engine.ingest([valid, *bad])["counts"] == {"published": 1, "quarantined": 4}
    assert read(engine, at(4))[0]["close"] == valid["close"]
    reasons = [r["reason"] for r in engine.issues()]
    assert all(
        any(name in r for r in reasons)
        for name in ("schema_version", "price_unit", "close")
    )
    with pytest.raises(ValueError, match="敏感"):
        engine.ingest(
            [{**valid, "unrelated": {"api_key": "sample-sensitive-sentinel"}}]
        )
    assert b"sample-sensitive-sentinel" not in engine.path.read_bytes()


def old_style_db(path, records):
    # 独立生成兼容已发布层的临时文件，避免把读取适配器产物作为预期。
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE published_versions(kind TEXT,instrument_id TEXT,revision_seq INTEGER,
                    event_time TEXT,available_at TEXT,availability_basis TEXT,eligible INTEGER,payload TEXT)""")
        for row in records:
            body = {
                **row,
                "exchange": "OKX",
                "instrument_id": f"OKX:{row['market_type']}:{row['instrument_id']}",
            }
            for key in ("open_time", "close_time", "funding_time", *CLOCK):
                if key in body:
                    body[key] = body[key].replace("Z", "+00:00")
            db.execute(
                "INSERT INTO published_versions VALUES(?,?,?,?,?,?,?,?)",
                (
                    body["kind"],
                    body["instrument_id"],
                    body["revision_seq"],
                    body.get("open_time", body.get("funding_time")),
                    body["available_at"],
                    body["availability_basis"],
                    1,
                    json.dumps(body),
                ),
            )
    db.close()


def test_t01_t04_read_only_published_final_invalidation_without_prices(tmp_path):
    """旧发布表中的不可用终值作废仅作控制事件输入，不能被当作报价使用。"""
    original = bar()
    withdrawn = {
        **original,
        "quality_status": "invalid",
        "revision_seq": 2,
        "event_id": "revoked",
        "available_at": stamp(at(30)),
    }
    for name in ("open", "high", "low", "close"):
        withdrawn.pop(name)
    old = tmp_path / "published.sqlite"
    old_style_db(old, [original, withdrawn])
    with sqlite3.connect(old) as conn:
        conn.execute("UPDATE published_versions SET eligible=0 WHERE revision_seq=2")
    conn.close()
    before = old.read_bytes()
    kwargs = {"ids": [PERP], "start": T - HOUR, "end": T}
    assert len(list(read_published(old, as_of=at(29), **kwargs))) == 1
    items = list(read_published(old, as_of=at(30), **kwargs))
    assert [row["quality_status"] for row in items] == ["valid", "invalid"]
    local = DataEngine(tmp_path / "local.sqlite")
    assert local.ingest(items)["counts"] == {"published": 1, "revoked": 1}
    assert (
        read(local, at(29))[0]["close"] == original["close"]
        and read(local, at(30)) == []
    )
    assert old.read_bytes() == before


def test_t29_read_only_published_bridge_and_exclusive_funding(tmp_path):
    """T29 数据库与场景结算双源在 M07 之前拦截，原始文件不改变。"""
    funding = {
        **bar(),
        "kind": "funding_settlement",
        "funding_time": stamp(T),
        "settlement_id": "U-BILL",
        "event_id": "U",
        "funding_interval_hours": 8,
        "funding_rate": "0.0001",
        "mark_price_at_settlement": "50000",
    }
    funding.pop("open_time")
    funding.pop("close_time")
    db = tmp_path / "upstream.db"
    old_style_db(db, [bar(), funding])
    before = hashlib.sha256(db.read_bytes()).digest()
    db_rows = list(
        read_published(
            db,
            ids=[PERP],
            start=T - HOUR,
            end=at(1),
            as_of=at(4),
            kinds=["bar", "funding_settlement"],
        )
    )
    engine = DataEngine(tmp_path / "e.db")
    assert engine.ingest(db_rows)["counts"] == {"published": 2}
    events = engine.get_funding_history([PERP], T, at(1), at(5))
    assert events[0]["event"]["funding_rate"] == "0.0001"
    assert events[0]["settlement_id"] == "U-BILL"
    assert funding_source(published=events + events)["settlements"] == events
    with pytest.raises(ValueError, match="FUNDING_SOURCE_CONFLICT"):
        funding_source(published=events, scenario=events)
    assert read(engine, at(6))[0]["close"] == "50000"
    assert before == hashlib.sha256(db.read_bytes()).digest()
    assert engine.get_funding_history([PERP], T, at(1), at(3)) == []
