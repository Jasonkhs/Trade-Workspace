"""V4 研究入口只启动离线子系统，不复用交易模块的同名包。"""

from pathlib import Path

import run


def test_research_entry_uses_separate_working_directory(monkeypatch):
    observed = {}

    def fake_call(command, *, cwd):
        observed["command"] = command
        observed["cwd"] = cwd
        return 0

    monkeypatch.setattr(run.subprocess, "call", fake_call)
    assert run.main(["research"]) == 0
    assert observed["cwd"] == Path(run.__file__).resolve().parent / "factor_research"
    assert observed["command"][1:] == [
        "-B",
        "main.py",
        "--config",
        "configs/smoke.yaml",
    ]


def test_research_entry_accepts_explicit_config(monkeypatch):
    observed = {}

    def fake_call(command, *, cwd):
        observed["command"] = command
        return 0

    monkeypatch.setattr(run.subprocess, "call", fake_call)
    assert run.main(["research", "--config", "configs/real_binance_v3.yaml"]) == 0
    assert observed["command"][1:] == [
        "-B",
        "main.py",
        "--config",
        "configs/real_binance_v3.yaml",
    ]


def test_hourly_paper_entry_uses_research_directory(monkeypatch):
    observed = {}

    def fake_call(command, *, cwd):
        observed["command"] = command
        observed["cwd"] = cwd
        return 0

    monkeypatch.setattr(run.subprocess, "call", fake_call)
    assert run.main(["paper-hourly", "--once"]) == 0
    assert observed["cwd"] == Path(run.__file__).resolve().parent / "factor_research"
    assert observed["command"][1:] == ["-B", "hourly_paper.py", "--once"]
