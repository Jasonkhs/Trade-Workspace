"""时点、规则、统计量和跨模块读写的边界。"""

from datetime import UTC, datetime, timedelta
import sqlite3

import pytest

from v5.data import (
    PERP,
    SPOT,
    DataEngine,
    check_covariance,
    validate_risk,
    validate_forecast,
)
from v5.data.contracts import CLOCK, HOUR, stamp
from v5.strategy import scenario_events, scenario_round

T = datetime(2026, 1, 1, 10, tzinfo=UTC)


def at(seconds):
    return T + timedelta(seconds=seconds)


def new_bar(when, ident, price):
    return scenario_events(when, instrument_id=ident, price=str(price))[2]


def test_m02_a1_t01_visible_revisions_and_pinned_manifest(tmp_path):
    """M02-A1 T01 10:00:05 无值，10:01 初值，10:05 才见修订。"""
    engine = DataEngine(tmp_path / "pit.db")
    one = {**new_bar(T, PERP, 100), "available_at": stamp(at(7))}
    two = {
        **new_bar(T, PERP, 200),
        "event_id": "corrected",
        "available_at": stamp(at(240)),
        "revision_seq": 2,
    }
    engine.ingest([one])

    def query(t):
        return engine.get_bars([PERP], "1h", T - HOUR, T, at(t))

    assert query(5) == []
    first = engine.get_features([PERP], "close", at(60))
    before = query(60)[0]
    assert before["close"] == "100"
    engine.ingest([two])
    assert query(60) == [before] and query(300)[0]["close"] == "200"
    assert first == engine.get_features([PERP], "close", at(60))
    old_id = first["snapshot_ids"][PERP]
    assert engine.affected_snapshots(before["version_id"]) == [old_id]
    assert engine.get_snapshot(old_id, at(59)) is None
    assert engine.get_snapshot(old_id, at(60))["body"]["values"]["close"] == "100"
    assert [
        x["event"]["revision_seq"] for x in engine.iter_market_events(T, at(241))
    ] == [1, 2]


def test_m02_a2_t03_rule_effective_and_known_intervals(tmp_path):
    """M02-A2 T03 T05 两条时钟和退市区间可重放。"""
    engine = DataEngine(tmp_path / "rules.db")
    noon = T + 2 * HOUR
    known = noon - timedelta(minutes=5)
    arrival = noon + timedelta(minutes=5)
    before = noon - timedelta(minutes=1)
    for template in scenario_events(T)[:2]:
        field = (
            "spec_version"
            if template["kind"] == "instrument_spec"
            else "schedule_version"
        )
        first = {**template, "effective_to": stamp(noon), field: "v1"}
        second = {
            **template,
            "effective_from": stamp(noon),
            "effective_to": stamp(noon + HOUR),
            "event_id": field + "-v2",
            field: "v2",
            **{
                k: stamp(noon - timedelta(minutes=8) + timedelta(seconds=i))
                for i, k in enumerate(CLOCK, -3)
            },
        }

        def get(valid_at, known_at):
            if field == "spec_version":
                return engine.get_instrument_specs([PERP], valid_at, known_at)
            return engine.get_fee_schedules(
                [PERP], valid_at, known_at, account_tier="synthetic"
            )

        engine.ingest([first])
        assert get(arrival, known)["reasons"] == [f"{PERP}:RULE_UNKNOWN"]
        engine.ingest([second])
        assert get(before, known)["items"][PERP][field] == "v1"
        assert get(arrival, known)["items"][PERP][field] == "v2"
        assert get(arrival, noon - timedelta(minutes=10))["items"] == {}
        assert get(noon + HOUR, known)["status"] == "NO_NEW_DECISION"
        if field == "spec_version":
            removed = {
                **second,
                field: "v3",
                "event_id": "delisted",
                "status": "delisted",
                "effective_from": stamp(noon + HOUR),
                "effective_to": None,
            }
            engine.ingest([removed])
            assert engine.universe([PERP], before, known) == [PERP]
            assert engine.universe([PERP], noon + HOUR, known) == []


def test_m02_a3_t04_t28_missing_leg_quote_and_delayed_risk(tmp_path):
    """M02-A3 T04 T28 缺失报价或连续盘口不能用成交量替代。"""
    engine = DataEngine(tmp_path / "prices.db")
    engine.ingest(scenario_events(T, instrument_id=SPOT))
    engine.ingest(scenario_events(T, include_quote=False))
    snapshot = engine.get_market_snapshot([SPOT, PERP], at(4))
    assert snapshot["status"] == "NO_NEW_DECISION"
    assert snapshot["items"][SPOT]["quality_status"] == "valid"
    assert snapshot["items"][PERP]["ask_price"] is None
    assert f"{PERP}:ask_price:MISSING" in snapshot["reasons"]
    assert engine.get_market_snapshot([SPOT], at(60))["status"] == "NO_NEW_DECISION"
    features = engine.get_features([SPOT, PERP], ["return_1h", "book_imbalance"], at(5))
    assert all(
        x["values"] == {"return_1h": None, "book_imbalance": None}
        for x in features["items"].values()
    )
    for index, price in [(3, 90), (2, 95), (1, 100)]:
        engine.ingest([new_bar(T - index * HOUR, SPOT, price)])
    assert (
        engine.get_risk_snapshot([SPOT, PERP], 3, at(5))["risk"]["covariance"] is None
    )
    risk = engine.get_risk_snapshot([SPOT], 3, at(5), published_at=at(8))
    assert risk["status"] == "READY"
    assert engine.get_snapshot(risk["snapshot_id"], at(7)) is None
    with pytest.raises(ValueError, match="available_at"):
        validate_risk(risk["risk"], [SPOT], "1h", at(7))
    validate_risk(risk["risk"], [SPOT], "1h", at(8))


def test_m02_a4_t30_matrix_shape_psd_order_and_horizon(tmp_path):
    """M02-A4 T30 反例矩阵最小特征值为 −1，顺序和期限独立核实。"""
    with pytest.raises(ValueError, match="半正定"):
        check_covariance([[1, 2], [2, 1]], [SPOT, PERP])
    with pytest.raises(ValueError, match="不对称"):
        check_covariance([[1, 1], [0, 1]], [SPOT, PERP])
    with pytest.raises(ValueError, match="有限数"):
        check_covariance([[float("inf")]], [SPOT])
    check_covariance([[1, 1], [1, 1]], [SPOT, PERP])
    for small, large in ((1e-15, 1.0), (1.0, 1e-15)):
        check_covariance([[small, 1e-8], [1e-8, large]], [SPOT, PERP])
        with pytest.raises(ValueError, match="半正定"):
            check_covariance([[small, -1e-7], [-1e-7, large]], [SPOT, PERP])
    with pytest.raises(ValueError, match="半正定"):
        check_covariance([[1e-22, 2e-22], [2e-22, 1e-22]], [SPOT, PERP])
    engine = DataEngine(tmp_path / "risk.db")
    for index, price in enumerate([121, 110, 100, 100]):
        engine.ingest(
            [
                new_bar(T - index * HOUR, SPOT, price),
                new_bar(T - index * HOUR, PERP, price * 2),
            ]
        )
    actual = engine.get_risk_snapshot([SPOT, PERP], 3, at(5))["risk"]
    # 同步收益 0、0.1、0.1，样本协方差与两个方差相等。
    assert actual["effective_sample_size"] == 3
    assert actual["covariance"][1][0] == pytest.approx(1 / 300)
    validate_risk(actual, [SPOT, PERP], "1h", at(6))
    with pytest.raises(ValueError, match="顺序"):
        validate_risk(actual, [PERP, SPOT], "1h", at(6))
    with pytest.raises(ValueError, match="期限"):
        validate_risk(actual, [SPOT, PERP], "1d", at(6))
    view = scenario_round(tmp_path / "m03.db", T)
    with pytest.raises(ValueError, match="horizon"):
        validate_forecast({**view["forecast"], "horizon": "1d"}, [PERP], "1h", at(9))


def test_m02_a5_t16_t22_interrupted_transaction(tmp_path):
    """M02-A5 T16 T22 用 SQLite 事务触发器制造真实发布中断，重启后恢复。"""
    path = tmp_path / "fault.db"
    engine = DataEngine(path)
    engine.ingest([new_bar(T, SPOT, 100)])
    original = engine.get_features([SPOT], "close", at(7))
    revision = {
        **new_bar(T, SPOT, 200),
        "available_at": stamp(at(30)),
        "event_id": "fix",
        "revision_seq": 2,
    }
    batch = engine.stage([revision, new_bar(T, PERP, 120)])
    with engine.transaction(write=True) as conn:
        conn.execute("""CREATE TRIGGER fail_second AFTER INSERT ON m02_publications
          WHEN NEW.seq=3 BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        engine.publish(batch)
    with engine.transaction(write=True) as conn:
        assert conn.execute("SELECT count(*) FROM m02_versions").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM m02_publications").fetchone()[0] == 1
        conn.execute("DROP TRIGGER fail_second")
    recovered = DataEngine(path)
    assert recovered.publish(batch)["counts"] == {"published": 2}
    assert recovered.publish(batch)["replayed"] is True
    assert recovered.get_features([SPOT], "close", at(7)) == original
    assert (
        recovered.get_features([SPOT], "close", at(35))["items"][SPOT]["values"][
            "close"
        ]
        == "200"
    )
    assert len(list(recovered.iter_market_events(T, at(60)))) == 3


def test_t16_t34_multi_day_scenario_and_real_conflict(tmp_path):
    """T16 T34 午夜前后使用同一合成规则。真实同键改价仍隔离。"""
    db = tmp_path / "multi_day.db"
    base = datetime(2026, 1, 1, 23, tzinfo=UTC)
    for i in range(3):
        for ident in (SPOT, PERP):
            result = scenario_round(
                db, base + i * HOUR, instrument_id=ident, price=str(50000 + i * 10)
            )
            assert result["status"] == "TARGET"
            assert result["market"]["last_price"] == str(50000 + i * 10)
            assert result["spec"]["spec_version"] == "synthetic-btc-v1"
    assert not DataEngine(db).issues()
    with pytest.raises(ValueError, match="冲突"):
        scenario_round(db, base + HOUR, price="52000")
    assert DataEngine(db).issues()[0]["reason"].startswith("RAW_CONFLICT")
