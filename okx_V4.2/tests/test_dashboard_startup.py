from contextlib import nullcontext
from unittest.mock import Mock

import pytest

import run
from dashboard import launcher
from execution import demo_runner


def test_default_command_opens_only_dashboard(monkeypatch):
    open_page = Mock(return_value="http://127.0.0.1:8765/")
    monkeypatch.setattr(launcher, "open_dashboard", open_page)
    assert run.main([]) == 0
    open_page.assert_called_once_with()


@pytest.mark.parametrize("flags", [[], ["--once"], ["--no-dashboard"]])
def test_demo_dashboard_follows_session(monkeypatch, tmp_path, flags):
    db = tmp_path / "orders.db"
    env = tmp_path / "demo-config"
    open_page = Mock()
    monkeypatch.setattr(launcher, "open_dashboard", open_page)
    monkeypatch.setattr(demo_runner.OKXClient, "from_demo_env", Mock(return_value=Mock(demo=True)))
    monkeypatch.setattr(demo_runner, "_single_process_lock", lambda _: nullcontext())
    monkeypatch.setattr(demo_runner, "run_forever", Mock(return_value="once"))
    args = ["--mode", "demo", "--auto-pme", "--demo-env", str(env), "--db", str(db),
            "--market-db", str(tmp_path / "market.db"), "--stop-file", str(tmp_path / "STOP")]
    assert demo_runner.main(args + flags) == 0
    if flags:
        open_page.assert_not_called()
    else:
        open_page.assert_called_once_with(db, env)

