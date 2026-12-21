"""V4.2 离线只读看板的离线合成测试。

测试只使用临时 SQLite 文件与短生命周期本地服务器，不连接交易所，
不写入任何现有数据库，也不保留常驻服务。
"""

import http.client
import json
import sqlite3
import threading
from contextlib import closing

import pytest

from dashboard import offline

NOW = 1_800_000_000_000
EXPECTED_FIELDS = {
    "mode",
    "updated_ms",
    "heartbeat_ms",
    "market_ms",
    "state",
    "blocked",
    "reasons",
    "reconciliation",
    "differences",
    "protection",
    "alerts",
    "scenario_results",
    "cycle_id",
    "decision_id",
}


def make_db(tmp_path, payload=None, *, table=True, row=True):
    db = tmp_path / "v42_monitor.sqlite3"
    with closing(sqlite3.connect(db)) as database:
        if table:
            database.execute(
                "CREATE TABLE v42_monitor (id INTEGER PRIMARY KEY, payload TEXT)"
            )
            if row:
                database.execute(
                    "INSERT INTO v42_monitor (id, payload) VALUES (1, ?)",
                    (json.dumps(payload, ensure_ascii=False),),
                )
        database.commit()
    return db


def make_raw_db(tmp_path, raw, name="raw.sqlite3"):
    db = tmp_path / name
    with closing(sqlite3.connect(db)) as database:
        database.execute(
            "CREATE TABLE v42_monitor (id INTEGER PRIMARY KEY, payload TEXT)"
        )
        database.execute(
            "INSERT INTO v42_monitor (id, payload) VALUES (1, ?)",
            (raw,),
        )
        database.commit()
    return db


def sample_payload():
    return {
        "mode": "offline",
        "updated_ms": NOW - 12_000,
        "heartbeat_ms": NOW - 8_000,
        "market_ms": NOW - 240_000,
        "state": "RECOVERY",
        "blocked": True,
        "reasons": ["对账尚未完成", "保护单覆盖待核"],
        "reconciliation": "pending",
        "differences": ["仓位 1 张 对 0 张"],
        "protection": "止损 46,599 USDT / 覆盖 1.26 张",
        "alerts": ["心跳延迟 8 秒"],
        "scenario_results": [
            {"id": 1, "passed": True, "title": "断网三次后恢复"},
            {"id": 2, "passed": False, "title": "部分成交"},
        ],
        "cycle_id": "cycle-0001",
        "decision_id": None,
        "secret": "must-not-leak",
        "nested": {"token": "must-not-leak"},
    }


def request(server, path, method="GET", headers=None, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


@pytest.fixture
def live_server(tmp_path):
    db = make_db(tmp_path, sample_payload())
    server = offline.make_server(db, 0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield server, db
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_build_status_whitelists_fields(tmp_path):
    db = make_db(tmp_path, sample_payload())
    status = offline.build_status(db, now_ms=NOW)

    assert status["ok"] is True
    assert status["offline"] is True
    assert status["readonly"] is True
    assert status["source"] == "v42_monitor"
    assert status["generated_ms"] == NOW
    assert set(status["data"]) == EXPECTED_FIELDS
    assert status["data"]["state"] == "RECOVERY"
    assert status["data"]["decision_id"] is None
    assert status["ages"] == {
        "data": 12_000,
        "heartbeat": 8_000,
        "market": 240_000,
    }
    assert status["freshness"] == {
        "data": "fresh",
        "heartbeat": "fresh",
        "market": "warm",
    }
    assert status["clock_skew"] is False

    encoded = json.dumps(status, ensure_ascii=False)
    assert "secret" not in encoded
    assert "must-not-leak" not in encoded
    assert "nested" not in encoded
    assert str(tmp_path) not in encoded


def test_missing_fields_are_tolerated(tmp_path):
    db = make_db(tmp_path, {})
    status = offline.build_status(db, now_ms=NOW)

    assert status["ok"] is True
    data = status["data"]
    assert data["updated_ms"] is None
    assert data["heartbeat_ms"] is None
    assert data["market_ms"] is None
    assert data["state"] is None
    assert data["blocked"] is None
    assert data["reasons"] == []
    assert data["differences"] == []
    assert data["alerts"] == []
    assert data["scenario_results"] == []
    assert status["ages"] == {"data": None, "heartbeat": None, "market": None}
    assert status["clock_skew"] is False


def test_malformed_fields_are_normalized(tmp_path):
    db = make_db(
        tmp_path,
        {
            "state": "paused",
            "blocked": "yes",
            "reasons": ["", 7, "x" * (offline.MAX_ITEM_TEXT + 40)],
            "reconciliation": "done",
            "alerts": "单条告警",
            "scenario_results": [
                {"id": "1", "passed": True, "title": "编号类型错误"},
                {"id": 3, "passed": 1, "title": "结果类型错误"},
                {"id": 4, "passed": False, "title": None},
                {"id": 5, "passed": True, "title": " 合法场景 "},
            ],
            "updated_ms": True,
            "heartbeat_ms": -1,
            "market_ms": 4.5,
            "cycle_id": 123,
        },
    )
    data = offline.build_status(db, now_ms=NOW)["data"]

    assert data["state"] == "UNKNOWN"
    assert data["blocked"] is None
    assert data["reconciliation"] == "unknown"
    assert data["alerts"] == ["单条告警"]
    assert data["updated_ms"] is None
    assert data["heartbeat_ms"] is None
    assert data["market_ms"] is None
    assert data["cycle_id"] is None
    assert len(data["reasons"]) == 1
    assert len(data["reasons"][0]) == offline.MAX_ITEM_TEXT
    assert data["scenario_results"] == [{"id": 5, "passed": True, "title": "合法场景"}]


def test_text_lists_are_capped(tmp_path):
    payload = {
        "reasons": [f"原因 {index}" for index in range(offline.MAX_LIST_ITEMS + 5)],
    }
    db = make_db(tmp_path, payload)
    data = offline.build_status(db, now_ms=NOW)["data"]

    assert len(data["reasons"]) == offline.MAX_LIST_ITEMS


def test_state_is_uppercased():
    assert offline.sanitize_payload({"state": "caution"})["state"] == "CAUTION"
    assert offline.sanitize_payload({"state": "RECOVERY"})["state"] == "RECOVERY"
    assert offline.sanitize_payload({"state": "PAUSED"})["state"] == "UNKNOWN"


def test_future_timestamp_flags_clock_skew(tmp_path):
    db = make_db(tmp_path, {"updated_ms": NOW + 10_000})
    status = offline.build_status(db, now_ms=NOW)

    assert status["ages"]["data"] == -10_000
    assert status["freshness"]["data"] == "skew"
    assert status["clock_skew"] is True


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ("not json", "bad_json"),
        ("[]", "bad_payload"),
        ("null", "bad_payload"),
        ('"text"', "bad_payload"),
        ("", "bad_payload"),
    ],
)
def test_bad_payload_reports_code(tmp_path, payload, code):
    db = make_raw_db(tmp_path, payload)
    status = offline.build_status(db, now_ms=NOW)

    assert status["ok"] is False
    assert status["error"]["code"] == code
    assert str(tmp_path) not in json.dumps(status)


def test_oversized_payload_is_rejected(tmp_path):
    db = make_db(tmp_path, {"blob": "x" * (offline.MAX_PAYLOAD_BYTES + 10)})
    status = offline.build_status(db, now_ms=NOW)

    assert status["ok"] is False
    assert status["error"]["code"] == "payload_too_large"


def test_missing_database_reports_code(tmp_path):
    status = offline.build_status(tmp_path / "missing.sqlite3", now_ms=NOW)

    assert status["ok"] is False
    assert status["error"]["code"] == "db_missing"
    assert set(status) == {
        "ok",
        "offline",
        "readonly",
        "source",
        "generated_ms",
        "error",
    }


def test_missing_table_reports_code(tmp_path):
    db = make_db(tmp_path, table=False)
    status = offline.build_status(db, now_ms=NOW)

    assert status["ok"] is False
    assert status["error"]["code"] == "table_missing"


def test_missing_row_reports_code(tmp_path):
    db = make_db(tmp_path, row=False)
    status = offline.build_status(db, now_ms=NOW)

    assert status["ok"] is False
    assert status["error"]["code"] == "row_missing"


def test_corrupt_database_reports_code(tmp_path):
    db = tmp_path / "corrupt.sqlite3"
    db.write_bytes(b"this is not sqlite")
    status = offline.build_status(db, now_ms=NOW)

    assert status["ok"] is False
    assert status["error"]["code"] == "db_unreadable"


def test_locked_database_reports_locked(tmp_path):
    db = make_db(tmp_path, sample_payload())
    writer = sqlite3.connect(db, timeout=5)
    try:
        writer.execute("BEGIN EXCLUSIVE")
        status = offline.build_status(db, now_ms=NOW)
    finally:
        writer.rollback()
        writer.close()

    assert status["ok"] is False
    assert status["error"]["code"] == "locked"


def test_database_is_not_modified(tmp_path):
    db = make_db(tmp_path, sample_payload())
    before = db.read_bytes()

    status = offline.build_status(db, now_ms=NOW)

    assert status["ok"] is True
    assert db.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == [db.name]


def test_server_only_binds_loopback(tmp_path):
    db = make_db(tmp_path, sample_payload())
    server = offline.make_server(db, 0)
    try:
        assert server.server_address[0] == "127.0.0.1"
        assert offline.HOST == "127.0.0.1"
    finally:
        server.server_close()


def test_index_page_served(live_server):
    server, _ = live_server
    status, headers, body = request(server, "/")

    assert status == 200
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    text = body.decode("utf-8")
    assert "V4.2" in text
    assert "离线" in text
    assert "不代表实时持仓" in text
    assert "历史离线试验" in text
    assert "<script src" not in text
    assert "<link" not in text
    assert "http://" not in text
    assert "https://" not in text


def test_status_api_returns_whitelisted_snapshot(live_server):
    server, _ = live_server
    status, headers, body = request(server, "/api/status")

    assert status == 200
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    payload = json.loads(body)
    assert payload["ok"] is True
    assert payload["offline"] is True
    assert payload["readonly"] is True
    assert set(payload["data"]) == EXPECTED_FIELDS
    assert payload["data"]["state"] == "RECOVERY"
    assert payload["data"]["blocked"] is True
    assert payload["data"]["scenario_results"][0]["title"] == "断网三次后恢复"
    assert "secret" not in body.decode("utf-8")


def test_status_api_accepts_query_string(live_server):
    server, _ = live_server
    status, _, body = request(server, "/api/status?probe=1")

    assert status == 200
    assert json.loads(body)["ok"] is True


def test_security_headers(live_server):
    server, _ = live_server
    _, headers, _ = request(server, "/api/status")

    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["Referrer-Policy"] == "no-referrer"


def test_host_header_is_restricted(live_server):
    server, _ = live_server
    status, _, _ = request(server, "/", headers={"Host": "evil.example"})

    assert status == 403


def test_localhost_host_header_is_allowed(live_server):
    server, _ = live_server
    headers = {"Host": f"localhost:{server.server_port}"}
    status, _, _ = request(server, "/", headers=headers)

    assert status == 200


def test_cross_site_fetch_is_rejected(live_server):
    server, _ = live_server
    status, _, _ = request(
        server, "/api/status", headers={"Sec-Fetch-Site": "cross-site"}
    )

    assert status == 403


def test_unknown_path_is_404(live_server):
    server, _ = live_server
    status, _, _ = request(server, "/api/other")

    assert status == 404


def test_post_is_rejected(live_server):
    server, _ = live_server
    status, headers, _ = request(server, "/api/status", method="POST", body=b"x")

    assert status == 405
    assert headers["Allow"] == "GET, HEAD"


def test_head_has_length_but_no_body(live_server):
    server, _ = live_server
    status, headers, body = request(server, "/", method="HEAD")

    assert status == 200
    assert int(headers["Content-Length"]) > 0
    assert body == b""


def test_http_reads_do_not_modify_database(live_server):
    server, db = live_server
    before = db.read_bytes()

    for path in ("/", "/api/status", "/api/status", "/"):
        status, _, _ = request(server, path)
        assert status == 200

    assert db.read_bytes() == before
    assert not (db.parent / (db.name + "-journal")).exists()
    assert not (db.parent / (db.name + "-wal")).exists()
    assert not (db.parent / (db.name + "-shm")).exists()


def test_error_snapshot_still_serves_page(tmp_path):
    server = offline.make_server(tmp_path / "missing.sqlite3", 0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        page_status, _, _ = request(server, "/")
        api_status, _, body = request(server, "/api/status")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert page_status == 200
    assert api_status == 200
    payload = json.loads(body)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "db_missing"
    assert str(tmp_path) not in body.decode("utf-8")


def test_serve_opens_browser_only_when_requested(tmp_path, monkeypatch, capsys):
    db = make_db(tmp_path, sample_payload())

    class FakeServer:
        server_port = 8799

        def serve_forever(self, poll_interval=0.5):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(offline, "make_server", lambda path, port: FakeServer())
    opened = []
    monkeypatch.setattr(
        offline.webbrowser, "open", lambda url: opened.append(url) or True
    )

    url = offline.serve(db, port=8799, open_browser=True)
    assert url == "http://127.0.0.1:8799/"
    assert opened == [url]

    offline.serve(db, port=8799, open_browser=False)
    assert opened == [url]
    capsys.readouterr()


def test_open_browser_fallback_message(monkeypatch, capsys):
    monkeypatch.setattr(offline.webbrowser, "open", lambda url: False)
    offline._open_browser("http://127.0.0.1:8766/")

    assert "手动访问" in capsys.readouterr().out
