"""V4.2 Demo 健康回归测试：runner 状态、/api/runner 路由、保护单与资金费核对。

账本全部在 pytest ``tmp_path`` 内按 ``storage/database.py`` 相关表的列合成，
时间用 ``now_ms`` 显式注入，确定性运行；全程离线，不访问行情与真实数据。
"""

import json
import socket
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Lock
from types import SimpleNamespace

import pytest

from dashboard import demo_monitor, position_checks, runner_status
from execution.demo_live_data import LiveMarketData
from storage.database import Store
from storage.trade_ledger import TradeLedger
from test_demo_live_data import FakeMarket, LAST_HOUR, NOW, _candle
from test_v42_demo_monitor import _handle

BASE_TS = "2026-12-13 12:00:00"
BASE_MS = int(datetime(2026, 12, 13, 12, tzinfo=timezone.utc).timestamp() * 1000)
NOW_MS = BASE_MS + 30_000
BAR_TS_MS = BASE_MS - 3_600_000
LATCHED = (1, "demo_loop_repeated_errors")


class _NoMarket:
    """任何行情访问（属性或调用）都直接失败。"""

    def __getattr__(self, name):
        raise AssertionError("market access is forbidden")

    def __call__(self, *args, **kwargs):
        raise AssertionError("market access is forbidden")


def _cycle_payload(mode="demo", action="hold", signal=1):
    """成功 cycle 的 payload；time_ms 与事件 ts 的 UTC 毫秒一致。"""
    btc = {"bar_ts_ms": BAR_TS_MS, "signal": signal, "new_bar": True}
    return json.dumps(
        {
            "time_ms": BASE_MS,
            "mode": mode,
            "action": action,
            "instruments": {"BTC-USDT-SWAP": btc},
        }
    )


def _runner_db(path, *, cycles=(), latch=None, intents=0):
    """合成 Demo 账本；列集与 storage/database.py 相关表一致。"""
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, "
            "payload TEXT);CREATE TABLE safety_latches (latch_id INTEGER "
            "PRIMARY KEY, active INTEGER, reason TEXT, updated_at TEXT);"
            "CREATE TABLE unknown_order_intents (client_order_id TEXT PRIMARY KEY);"
        )
        if latch is not None:
            connection.execute(
                "INSERT INTO safety_latches(latch_id,active,reason,updated_at)"
                " VALUES (1,?,?,?)",
                (int(latch[0]), latch[1], BASE_TS),
            )
        connection.executemany(
            "INSERT INTO events(ts,kind,payload) VALUES (?,?,?)",
            [(ts, "demo_loop_cycle", payload) for ts, payload in cycles],
        )
        connection.executemany(
            "INSERT INTO unknown_order_intents(client_order_id) VALUES (?)",
            [(f"intent-{i}",) for i in range(intents)],
        )
        connection.commit()
    finally:
        connection.close()
    return path


def test_missing_or_corrupt_db_is_unknown_and_never_created(tmp_path):
    missing = tmp_path / "absent.sqlite3"
    status = runner_status.read_status(missing)
    assert status["state"] == "unknown"
    assert status["stale_seconds"] == 180
    assert not missing.exists()
    garbage = tmp_path / "garbage.sqlite3"
    garbage.write_bytes(b"definitely not a sqlite database")
    assert runner_status.read_status(garbage)["state"] == "unknown"


def test_unlocked_recent_cycle_reports_all_fields(tmp_path):
    cycles = [
        ("2026-12-13 11:59:00", _cycle_payload(signal=0)),
        (BASE_TS, _cycle_payload(signal=-1)),
    ]
    db = _runner_db(tmp_path / "orders.sqlite3", cycles=cycles, latch=(0, LATCHED[1]))
    status = runner_status.read_status(db, now_ms=NOW_MS)
    assert status["state"] == "recent"
    assert status["blocked"] is False
    assert status["reason"] is None
    assert status["last_cycle_ms"] == BASE_MS
    assert status["mode"] == "demo"
    assert status["action"] == "hold"
    assert status["signal"] == -1
    assert status["bar_ts_ms"] == BAR_TS_MS
    assert status["unknown_intents"] == 0


def test_out_of_bounds_bar_ts_ms_is_unknown(tmp_path):
    """bar_ts_ms 越界（过早）时，即使未锁且新鲜也降级为 unknown。"""
    payload = json.loads(_cycle_payload())
    payload["instruments"]["BTC-USDT-SWAP"]["bar_ts_ms"] = 987_654
    db = _runner_db(
        tmp_path / "bounds.sqlite3",
        cycles=[(BASE_TS, json.dumps(payload))],
        latch=(0, LATCHED[1]),
    )
    assert runner_status.read_status(db, now_ms=NOW_MS)["state"] == "unknown"


@pytest.mark.parametrize(("age_seconds", "expected"), [(179, "recent"), (180, "stale")])
def test_age_boundary_at_179_and_180_seconds(tmp_path, age_seconds, expected):
    db = _runner_db(tmp_path / "age.sqlite3", cycles=[(BASE_TS, _cycle_payload())])
    status = runner_status.read_status(db, now_ms=BASE_MS + age_seconds * 1000)
    assert status["state"] == expected
    assert status["age_seconds"] == age_seconds


@pytest.mark.parametrize(
    ("latch", "cycles", "now_ms", "expected"),
    [
        (None, None, BASE_MS - 1_000, "unknown"),
        (None, [(BASE_TS, _cycle_payload(mode="observe"))], NOW_MS, "observe"),
        (None, [(BASE_TS, "{broken json")], NOW_MS, "unknown"),
        (None, [("not-a-timestamp", _cycle_payload())], NOW_MS, "unknown"),
        (LATCHED, None, NOW_MS, "frozen"),
        (LATCHED, [(BASE_TS, "[]")], NOW_MS, "frozen"),
    ],
)
def test_read_status_degrades_or_freezes(tmp_path, latch, cycles, now_ms, expected):
    if cycles is None:
        cycles = [(BASE_TS, _cycle_payload())]
    db = _runner_db(tmp_path / "case.sqlite3", cycles=cycles, latch=latch)
    assert runner_status.read_status(db, now_ms=now_ms)["state"] == expected


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("demo_loop_repeated_errors", "demo_loop_repeated_errors"),
        ("demo_loop_exploded", "other"),
    ],
)
def test_active_latch_reason_known_or_masked(tmp_path, reason, expected):
    db = _runner_db(tmp_path / "latched.sqlite3", latch=(1, reason))
    status = runner_status.read_status(db, now_ms=NOW_MS)
    assert status["state"] == "frozen"
    assert status["blocked"] is True
    assert status["reason"] == expected
    assert status["frozen_at_ms"] == BASE_MS


def test_unknown_order_intents_are_counted(tmp_path):
    db = _runner_db(
        tmp_path / "intents.sqlite3", cycles=[(BASE_TS, _cycle_payload())], intents=2
    )
    status = runner_status.read_status(db, now_ms=NOW_MS)
    assert status["unknown_intents"] == 2
    assert status["state"] == "unknown"


def test_api_runner_reads_local_db_without_market(monkeypatch, tmp_path):
    db = _runner_db(tmp_path / "frozen.sqlite3", latch=LATCHED)
    server = SimpleNamespace(server_port=8767, client=_NoMarket(), db=db)
    seen = {}
    real_read_status = runner_status.read_status

    def spy(db_path, *, now_ms=None):
        seen["db"] = db_path
        return real_read_status(db_path, now_ms=NOW_MS)

    monkeypatch.setattr(demo_monitor.runner_status, "read_status", spy)
    monkeypatch.setattr(demo_monitor, "snapshot", _NoMarket())
    status, _, body = _handle(server, "/api/runner")
    assert status == 200
    assert seen["db"] == db
    payload = json.loads(body)
    assert payload["state"] == "frozen"
    assert payload["blocked"] is True
    assert payload["reason"] == "demo_loop_repeated_errors"


def test_runner_available_after_quote_timeout(monkeypatch, tmp_path, capsys):
    db = _runner_db(tmp_path / "orders.sqlite3", latch=LATCHED)
    server = SimpleNamespace(
        server_port=8767, client=_NoMarket(), db=db, cache={}, lock=Lock()
    )

    def timeout(*args):
        raise TimeoutError("private-response-placeholder")

    monkeypatch.setattr(demo_monitor, "snapshot", timeout)
    assert _handle(server, "/api/15m")[0] == 503
    output = capsys.readouterr().out
    assert "cycle=15m" in output and "class=timeout" in output
    assert "private-response-placeholder" not in output
    status, headers, body = _handle(server, "/api/runner")
    assert status == 200 and headers["cache-control"] == "no-store"
    assert json.loads(body)["state"] == "frozen"


def test_runner_endpoint_missing_db_does_not_create_it(tmp_path):
    path = tmp_path / "absent.sqlite3"
    server = SimpleNamespace(server_port=8767, client=_NoMarket(), db=path)
    status, _, body = _handle(server, "/api/runner")
    assert status == 200 and json.loads(body)["state"] == "unknown"
    assert not path.exists()


def test_market_dns_error_is_identified_without_leaking_the_exception(monkeypatch, capsys):
    def dns_error(*args):
        try:
            raise socket.gaierror(11004, "private-host-placeholder")
        except socket.gaierror as error:
            raise demo_monitor.requests.ConnectionError("private-http-placeholder") from error

    monkeypatch.setattr(demo_monitor, "snapshot", dns_error)
    server = SimpleNamespace(server_port=8767, client=_NoMarket(), db=None, cache={}, lock=Lock())
    status, headers, body = _handle(server, "/api/15m")
    assert status == 503 and headers["cache-control"] == "no-store"
    assert json.loads(body) == {"error": "dns"}
    output = capsys.readouterr().out
    assert "class=dns" in output and "private-" not in output


def test_local_history_is_read_only_and_separate_from_live_quotes(tmp_path, monkeypatch):
    class TestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(demo_monitor, "datetime", TestClock)
    orders = tmp_path / "orders.sqlite3"
    market = tmp_path / "market.sqlite3"
    Store(orders)
    ledger = TradeLedger(orders)
    ledger.record_order("local", "BTC-USDT-SWAP", "buy", "1", 1, "1")
    ledger.record_fill("f", "local", "buy", "1", "102", "0.01", 2, "0.01")
    feed = LiveMarketData(market, clock=lambda: NOW)
    bars = [_candle(LAST_HOUR - timedelta(hours=i)) for i in (0, 1, 3)]
    feed.candles(FakeMarket(bars), "BTC-USDT-SWAP")
    corrected = _candle(LAST_HOUR, close="106")
    feed.candles(FakeMarket([corrected]), "BTC-USDT-SWAP")
    feed.candles(FakeMarket([_candle(LAST_HOUR, close="107")]), "BTC-USDT")
    feed.clock = lambda: NOW + timedelta(seconds=1)
    feed.candles(FakeMarket([_candle(LAST_HOUR, close="109")]), "BTC-USDT-SWAP")
    server = SimpleNamespace(server_port=8767, client=_NoMarket(), db=orders)
    before = (orders.read_bytes(), market.read_bytes())
    status, headers, body = _handle(server, "/api/history")
    assert status == 200 and headers["cache-control"] == "no-store"
    result = json.loads(body)
    assert set(result) == {"source", "bar", "duration", "until", "candles", "fills"}
    assert result["source"] == "local_history" and result["bar"] == "1H"
    assert result["until"] == int(corrected[0]) + 3_600_000
    assert [row[4] for row in result["candles"]] == [102, 106]
    assert result["candles"][-1][5] == 500
    assert len(result["fills"]) == 1 and result["fills"][0][1] == "buy"
    assert (orders.read_bytes(), market.read_bytes()) == before
    with pytest.raises(ValueError):
        demo_monitor._history_bytes(orders, NOW - timedelta(microseconds=1))


def test_local_history_missing_data_never_creates_databases(tmp_path):
    server = SimpleNamespace(server_port=8767, client=_NoMarket(), db=tmp_path / "orders.sqlite3")
    assert _handle(server, "/api/history")[0] == 503
    assert not list(tmp_path.iterdir())


def test_relaunch_opens_only_the_running_dashboard_for_this_profile(tmp_path, monkeypatch):
    db = tmp_path / "orders.sqlite3"
    Store(db)
    monkeypatch.setattr(demo_monitor, "DEMO_DB", db)
    monkeypatch.setattr(demo_monitor, "load_client", _NoMarket())
    opened = []
    monkeypatch.setattr(demo_monitor, "_open_browser", opened.append)

    def matching_dashboard(port, profile):
        assert port == 8767
        assert profile == demo_monitor.profile_id(db, demo_monitor.DEMO_ENV)
        return True

    monkeypatch.setattr(demo_monitor, "ready", matching_dashboard)
    assert demo_monitor.main([]) == 0
    assert opened == ["http://127.0.0.1:8767/"]

    def unrelated_service(port, profile):
        raise RuntimeError("different account")

    monkeypatch.setattr(demo_monitor, "ready", unrelated_service)
    assert demo_monitor.main([]) == 1
    assert len(opened) == 1


def _row(**over):
    row = {
        "instId": "BTC-USDT-SWAP",
        "pos": "2",
        "posSide": "net",
        "mgnMode": "isolated",
        "markPx": "50000",
    }
    row.update(over)
    return row


def _stop(**over):
    order = {
        "instId": "BTC-USDT-SWAP",
        "sz": "2",
        "side": "sell",
        "posSide": "net",
        "tdMode": "isolated",
        "state": "live",
        "reduceOnly": True,
        "slTriggerPx": "49000",
        "slTriggerPxType": "mark",
        "slOrdPx": "-1",
    }
    order.update(over)
    return order


@pytest.mark.parametrize(
    ("row_over", "orders", "expected"),
    [
        ({}, [_stop()], "matched"),
        ({"pos": "-3"}, [_stop(side="buy", sz="3", slTriggerPx="51000")], "matched"),
        ({}, [_stop(side="buy")], "mismatch"),
        ({}, [_stop(reduceOnly=False)], "mismatch"),
        ({}, [_stop(slOrdPx="0")], "mismatch"),
        ({}, [_stop(state="canceled")], "mismatch"),
        ({}, [_stop(slTriggerPxType="last")], "mismatch"),
        ({}, [_stop(tdMode="cross")], "mismatch"),
        ({}, [_stop(slTriggerPx="51000")], "mismatch"),
        ({}, [_stop(sz="1")], "mismatch"),
        ({}, [_stop(), _stop(sz="1")], "mismatch"),
        ({"instId": "ETH-USDT-SWAP"}, [_stop()], "unknown"),
        ({"posSide": "long"}, [_stop()], "unknown"),
        ({"markPx": "abc"}, [_stop()], "unknown"),
        ({}, [_stop(sz="abc")], "unknown"),
        ({}, [_stop(posSide="short")], "mismatch"),
        ({}, [_stop(sz="0")], "unknown"),
        ({}, [_stop(slTriggerPx="NaN")], "unknown"),
        ({"pos": "0"}, [_stop()], "flat"),
        (None, [_stop()], "flat"),
        ({}, [], "missing"),
        ({}, [{"instId": "BTC-USDT-SWAP", "slTriggerPx": None}], "missing"),
    ],
)
def test_check_protection_states(row_over, orders, expected):
    row = None if row_over is None else _row(**row_over)
    result = position_checks.check_protection(row, orders)
    assert result["state"] == expected
    assert set(result) == {"state", "contracts"}
    if expected == "matched":
        assert result["contracts"] == pytest.approx(abs(float(row["pos"])))


def _funding_db(path, rows=()):
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE ledger_funding (instrument TEXT, applied_at_ms "
            "INTEGER, amount_usdt TEXT)"
        )
        connection.executemany(
            "INSERT INTO ledger_funding(instrument,applied_at_ms,amount_usdt) "
            "VALUES (?,?,?)",
            rows,
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _funding_row(**over):
    row = {"instId": "BTC-USDT-SWAP", "fundingFee": "-0.0125", "cTime": "1000"}
    row.update(over)
    return row


_LEDGER_A = [("BTC-USDT-SWAP", 1500, "0.01")]
_LEDGER_B = [("BTC-USDT-SWAP", 1500, "0.02")]


@pytest.mark.parametrize("cost, cash_flow", [("0.06", "-0.06"), ("-0.02", "0.02")])
def test_funding_matches_trade_ledger_net_pnl(tmp_path, cost, cash_flow):
    path = tmp_path / "orders.sqlite3"
    ledger = TradeLedger(path)
    ledger.record_funding("BTC-USDT-SWAP", cost, 1500)
    assert ledger.snapshot()["totals"]["net_pnl"] == Decimal(cash_flow)
    result = position_checks.check_funding(path, _funding_row(fundingFee=cash_flow), now_ms=5000)
    assert result == {"state": "consistent", "local": float(cash_flow), "delta": 0.0}


@pytest.mark.parametrize(
    ("rows", "row_over", "expected"),
    [
        (_LEDGER_A, {"fundingFee": "-0.01"}, ("consistent", -0.01, 0.0)),
        (
            [
                ("BTC-USDT-SWAP", 500, "-9"),
                ("BTC-USDT-SWAP", 1001, "0.01"),
                ("ETH-USDT-SWAP", 2000, "-5"),
                ("BTC-USDT-SWAP", 4500, "0.02"),
                ("BTC-USDT-SWAP", 9000, "-7"),
            ],
            {},
            ("difference", -0.03, 0.0175),
        ),
        (_LEDGER_B, {"fundingFee": "-0.01"}, ("difference", -0.02, 0.01)),
        (_LEDGER_A, {"fundingFee": "-0.02"}, ("difference", -0.01, -0.01)),
        ([], {"fundingFee": "-0.00000001"}, ("consistent", 0.0, -1e-8)),
        ([], {"fundingFee": "-0.000000011"}, ("difference", 0.0, -1.1e-8)),
        (_LEDGER_A, {"instId": ""}, ("unknown", None, None)),
        (_LEDGER_A, {"fundingFee": "abc"}, ("unknown", None, None)),
        (_LEDGER_A, {"cTime": "6000"}, ("unknown", None, None)),
        ([], None, ("flat", None, None)),
    ],
)
def test_check_funding_states(tmp_path, rows, row_over, expected):
    row = None if row_over is None else _funding_row(**row_over)
    db = _funding_db(tmp_path / "ledger.sqlite3", rows)
    result = position_checks.check_funding(db, row, now_ms=5000)
    state, local, delta = expected
    assert result["state"] == state
    if local is None:
        assert result["local"] is None and result["delta"] is None
    else:
        assert result["local"] == pytest.approx(local)
        assert result["delta"] == pytest.approx(delta)


def test_funding_missing_db_table_or_bad_amount_are_unknown(tmp_path):
    expected = {"state": "unknown", "local": None, "delta": None}
    check = position_checks.check_funding
    missing = tmp_path / "absent.sqlite3"
    assert check(missing, _funding_row(), now_ms=5000) == expected
    assert not missing.exists()
    partial = _runner_db(tmp_path / "partial.sqlite3")  # 无 ledger_funding 表
    assert check(partial, _funding_row(), now_ms=5000) == expected
    bad = _funding_db(tmp_path / "bad.sqlite3", [("BTC-USDT-SWAP", 1500, "abc")])
    assert check(bad, _funding_row(), now_ms=5000) == expected
