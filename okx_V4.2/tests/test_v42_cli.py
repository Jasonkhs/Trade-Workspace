"""V4.2 入口与命令行测试：全部离线，不启动真实看板、验收或网络连接。"""

import importlib.util
import json
from pathlib import Path
import re
import socket
import sqlite3
from unittest.mock import Mock

import pytest

import run
from runtime import cli as runtime_cli


def _write_monitor(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE v42_monitor (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO v42_monitor (id, payload) VALUES (1, ?)",
            (json.dumps(payload, ensure_ascii=False),),
        )
        connection.execute(
            "INSERT INTO v42_monitor (id, payload) VALUES (2, ?)",
            ('{"other": true}',),
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _record_serve(calls: list) -> object:
    def serve(path: Path, port: int, open_browser: bool) -> None:
        calls.append((path, port, open_browser))

    return serve


def test_default_command_uses_launcher_open_dashboard(monkeypatch):
    from dashboard import launcher

    opened = Mock(return_value="http://127.0.0.1:8766/")
    monkeypatch.setattr(launcher, "open_dashboard", opened)

    assert run.main([]) == 0

    opened.assert_called_once_with()


def test_launcher_default_maps_offline_dashboard_result(monkeypatch):
    from dashboard import launcher

    calls: list = []
    monkeypatch.setattr(
        runtime_cli, "dashboard_main", lambda argv: calls.append(argv) or 3
    )

    assert launcher.open_dashboard() == 3

    assert calls == [[]]


def test_dashboard_serves_latest_completed_evidence(monkeypatch, tmp_path):
    root = tmp_path / "v42-offline"
    _write_monitor(
        root / "20260101T000000000000Z" / "monitor.sqlite3", {"run": "older"}
    )
    newer = _write_monitor(
        root / "20260102T000000000000Z" / "monitor.sqlite3", {"run": "newer"}
    )
    empty = root / "20260103T000000000000Z" / "monitor.sqlite3"
    empty.parent.mkdir(parents=True)
    empty.write_bytes(b"")
    monkeypatch.setattr(runtime_cli, "EVIDENCE_ROOT", root)
    calls: list = []
    monkeypatch.setattr(runtime_cli, "_serve_offline", _record_serve(calls))

    assert runtime_cli.dashboard_main([]) == 0

    assert calls == [(newer.resolve(), 8766, True)]


def test_dashboard_accepts_db_port_and_no_browser(monkeypatch, tmp_path):
    db = _write_monitor(tmp_path / "monitor.sqlite3", {"state": "done"})
    calls: list = []
    monkeypatch.setattr(runtime_cli, "_serve_offline", _record_serve(calls))

    assert (
        run.main(["dashboard", "--db", str(db), "--port", "9010", "--no-browser"]) == 0
    )

    assert calls == [(db.resolve(), 9010, False)]


def test_dashboard_without_evidence_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_cli, "EVIDENCE_ROOT", tmp_path / "missing")
    calls: list = []
    monkeypatch.setattr(runtime_cli, "_serve_offline", _record_serve(calls))

    assert runtime_cli.dashboard_main([]) == 1

    assert calls == []


def test_dashboard_missing_explicit_db_fails(monkeypatch, tmp_path):
    calls: list = []
    monkeypatch.setattr(runtime_cli, "_serve_offline", _record_serve(calls))

    assert run.main(["dashboard", "--db", str(tmp_path / "absent.sqlite3")]) == 1

    assert calls == []


def test_dashboard_rejects_invalid_port(monkeypatch, tmp_path):
    db = _write_monitor(tmp_path / "monitor.sqlite3", {"state": "done"})

    with pytest.raises(SystemExit) as excinfo:
        run.main(["dashboard", "--db", str(db), "--port", "0"])

    assert excinfo.value.code == 2


def test_dashboard_reports_serve_failure(monkeypatch, tmp_path):
    db = _write_monitor(tmp_path / "monitor.sqlite3", {"state": "done"})

    def fail(path: Path, port: int, open_browser: bool) -> None:
        raise RuntimeError("port is busy")

    monkeypatch.setattr(runtime_cli, "_serve_offline", fail)

    assert run.main(["dashboard", "--db", str(db)]) == 1


def test_v42_output_runs_acceptance_and_maps_passed(monkeypatch, tmp_path):
    seen: list = []

    def accept(output: Path) -> dict:
        seen.append(output)
        assert output.is_dir()
        assert not any(output.iterdir())
        return {"passed": True}

    monkeypatch.setattr(runtime_cli, "_run_acceptance", accept)
    output = tmp_path / "evidence" / "run-1"

    assert run.main(["v42", "--output", str(output)]) == 0

    assert seen == [output]


def test_v42_failure_returns_one(monkeypatch, tmp_path):
    monkeypatch.setattr(
        runtime_cli, "_run_acceptance", lambda output: {"passed": False}
    )

    assert run.main(["v42", "--output", str(tmp_path / "evidence")]) == 1


def test_v42_requires_passed_key(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(runtime_cli, "_run_acceptance", lambda output: {})

    assert run.main(["v42", "--output", str(tmp_path / "evidence")]) == 1

    assert "passed" in capsys.readouterr().err


def test_v42_acceptance_error_is_reported(monkeypatch, tmp_path, capsys):
    def fail(output: Path) -> dict:
        raise RuntimeError("offline drill aborted")

    monkeypatch.setattr(runtime_cli, "_run_acceptance", fail)

    assert run.main(["v42", "--output", str(tmp_path / "evidence")]) == 1

    assert "offline drill aborted" in capsys.readouterr().err


def test_v42_output_must_be_a_new_directory(monkeypatch, tmp_path):
    called: list = []
    monkeypatch.setattr(
        runtime_cli,
        "_run_acceptance",
        lambda output: called.append(output) or {"passed": True},
    )
    existing = tmp_path / "evidence"
    existing.mkdir()

    with pytest.raises(SystemExit) as excinfo:
        run.main(["v42", "--output", str(existing)])

    assert excinfo.value.code == 2
    assert called == []


def test_v42_default_output_uses_new_timestamp_dirs(monkeypatch, tmp_path):
    root = tmp_path / "v42-offline"
    monkeypatch.setattr(runtime_cli, "EVIDENCE_ROOT", root)
    seen: list = []

    def accept(output: Path) -> dict:
        assert output.is_dir()
        assert output.parent == root
        assert not any(output.iterdir())
        seen.append(output)
        return {"passed": True}

    monkeypatch.setattr(runtime_cli, "_run_acceptance", accept)

    assert run.main(["v42"]) == 0
    assert run.main(["v42"]) == 0

    assert len(seen) == 2
    assert len(set(seen)) == 2
    assert all(re.fullmatch(r"\d{8}T\d{12}Z", path.name) for path in seen)


def test_v42_status_prints_payload_read_only(tmp_path, capsys):
    payload = {"state": "ok", "items": [1, 2], "note": "离线"}
    db = _write_monitor(tmp_path / "monitor.sqlite3", payload)
    before = db.read_bytes()

    assert run.main(["v42", "--status", str(db)]) == 0

    assert json.loads(capsys.readouterr().out) == payload
    assert db.read_bytes() == before


def test_v42_status_missing_id_one_fails(tmp_path, capsys):
    db = tmp_path / "monitor.sqlite3"
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "CREATE TABLE v42_monitor (id INTEGER PRIMARY KEY, payload TEXT)"
        )
        connection.execute("INSERT INTO v42_monitor (id, payload) VALUES (2, '{}')")
        connection.commit()
    finally:
        connection.close()

    assert run.main(["v42", "--status", str(db)]) == 1

    assert "id=1" in capsys.readouterr().err


def test_v42_status_missing_table_fails(tmp_path, capsys):
    db = tmp_path / "monitor.sqlite3"
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()

    assert run.main(["v42", "--status", str(db)]) == 1

    assert "v42_monitor" in capsys.readouterr().err


def test_v42_status_missing_file_does_not_create_it(tmp_path):
    db = tmp_path / "absent.sqlite3"

    assert run.main(["v42", "--status", str(db)]) == 1

    assert not db.exists()


def test_v42_status_and_output_are_mutually_exclusive(tmp_path):
    with pytest.raises(SystemExit) as excinfo:
        run.main(
            [
                "v42",
                "--output",
                str(tmp_path / "evidence"),
                "--status",
                str(tmp_path / "monitor.sqlite3"),
            ]
        )

    assert excinfo.value.code == 2


@pytest.mark.parametrize("command", ["demo", "observe", "download", "paper"])
def test_legacy_outbound_commands_are_disabled(command):
    with pytest.raises(SystemExit) as excinfo:
        run.main([command])

    assert excinfo.value.code == 2


def test_paper_hourly_dispatches_to_offline_research(monkeypatch):
    observed = {}

    def fake_call(command, *, cwd):
        observed["command"] = command
        observed["cwd"] = cwd
        return 0

    monkeypatch.setattr(run.subprocess, "call", fake_call)

    assert run.main(["paper-hourly", "--once"]) == 0

    assert observed["cwd"] == Path(run.__file__).resolve().parent / "factor_research"
    assert observed["command"][1:] == ["-B", "hourly_paper.py", "--once"]


def test_replay_v41_delegates_to_v41_cli(monkeypatch):
    received: list = []
    monkeypatch.setattr("v41.cli.main", lambda argv: received.append(list(argv)) or 0)

    assert run.main(["replay-v41", "--fixture", "accepted", "--check-expected"]) == 0

    assert received == [["--fixture", "accepted", "--check-expected"]]


def test_replay_v41_strips_separator(monkeypatch):
    received: list = []
    monkeypatch.setattr("v41.cli.main", lambda argv: received.append(list(argv)) or 0)

    assert run.main(["replay-v41", "--", "--fixture", "rejected"]) == 0

    assert received == [["--fixture", "rejected"]]


def test_okx_client_blocks_real_network(monkeypatch):
    monkeypatch.setattr(
        "execution.okx_client.load_dotenv", lambda *args, **kwargs: None
    )
    from execution.okx_client import NetworkAccessBlocked, OKXClient

    client = OKXClient(
        api_key="offline-key",
        api_secret="offline-secret",
        passphrase="offline-passphrase",
        demo=True,
    )

    with pytest.raises(NetworkAccessBlocked):
        client.candles("BTC-USDT-SWAP")


class _FakeResponse:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"code": "0", "data": [{"ok": True}]}


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        return _FakeResponse()


def test_offline_guard_leaves_fake_sessions_untouched(monkeypatch):
    monkeypatch.setattr(
        "execution.okx_client.load_dotenv", lambda *args, **kwargs: None
    )
    from execution import okx_client

    session = _FakeSession()
    monkeypatch.setattr(okx_client.requests, "Session", lambda: session)
    client = okx_client.OKXClient(
        api_key="offline-key",
        api_secret="offline-secret",
        passphrase="offline-passphrase",
        demo=True,
    )

    assert client.session is session
    assert client.candles("BTC-USDT-SWAP") == [{"ok": True}]
    assert len(session.calls) == 1


def test_research_network_guard_blocks_outbound_connections():
    guard_path = (
        Path(run.__file__).resolve().parent / "factor_research" / "offline_guard.py"
    )
    spec = importlib.util.spec_from_file_location(
        "v42_research_offline_guard", guard_path
    )
    assert spec is not None and spec.loader is not None
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    names = (
        "socket",
        "create_connection",
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
    )
    originals = {name: getattr(socket, name) for name in names}
    try:
        guard.install()

        with pytest.raises(guard.NetworkDisabled):
            socket.create_connection(("example.com", 443))
        with pytest.raises(guard.NetworkDisabled):
            socket.getaddrinfo("example.com", 443)
        blocked = socket.socket()
        try:
            with pytest.raises(guard.NetworkDisabled):
                blocked.connect(("127.0.0.1", 9))
        finally:
            blocked.close()
    finally:
        for name, value in originals.items():
            setattr(socket, name, value)
