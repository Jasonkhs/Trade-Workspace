"""Windows 入口及错误时不展示旧结果。所有测试均禁止真正打开 GUI。"""

import os
import shutil
import subprocess

import pytest

from v5 import cli
from v5.replay.manifest import ROOT, read_json
from v5.replay.runner import run_replay


def test_t24_desktop_opens_only_current_result(tmp_path, monkeypatch):
    """T24 使用替身拦截系统打开操作，错误或旧路径都不能触发。"""
    folder = run_replay(output=tmp_path / "当前 结果")
    current = folder / "dashboard.html"
    stale = tmp_path / "旧结果.html"
    stale.write_text("旧结果", encoding="utf8")
    seen = []
    monkeypatch.setattr(os, "startfile", seen.append, raising=False)
    monkeypatch.setattr(cli, "run_replay", lambda: folder)
    for target in (stale, current):
        monkeypatch.setattr(cli, "dashboard", lambda path: target)
        assert cli.main(["desktop"]) == 2
    assert not seen
    current.write_text("<!doctype html><title>本轮演练</title>", encoding="utf8")
    assert cli.main(["desktop", "--no-open"]) == 0 and not seen
    assert cli.main(["desktop"]) == 0 and seen == [str(current)]

    def failed():
        raise ValueError("运行失败")

    monkeypatch.setattr(cli, "run_replay", failed)
    assert cli.main(["desktop"]) == 2 and seen == [str(current)]


@pytest.mark.skipif(os.name != "nt", reason="仅 Windows 双击入口")
def test_t24_t35_windows_noninteractive_same_path(tmp_path):
    """T24 T35 Windows 含空格与中文的项目路径通过同一全链路，错误不回退旧目录。"""
    root = tmp_path / "我的 文档" / "OKX 离线 演练"
    root.mkdir(parents=True)
    for name in ("run.py", "OKX-V5.cmd"):
        shutil.copyfile(ROOT / name, root / name)
    for folder in ("examples", "v5"):
        shutil.copytree(
            ROOT / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__")
        )
    (root / "runs" / "旧结果").mkdir(parents=True)
    old = root / "runs" / "旧结果" / "dashboard.html"
    old.write_text("保留旧结果", encoding="utf8")

    def invoke():
        return subprocess.run(
            ["cmd.exe", "/d", "/c", "call", str(root / "OKX-V5.cmd"), "--no-open"],
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=90,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    launched = invoke()
    assert launched.returncode == 0, (
        launched.stdout.decode("utf8", errors="replace"),
        launched.stderr.decode("utf8", errors="replace"),
    )
    folders = list((root / "runs").glob("replay-none-*"))
    assert len(folders) == 1
    output = folders[0]
    assert (output / "dashboard.html").stat().st_size > 1000
    assert str(output / "dashboard.html") in launched.stdout.decode("utf8")
    summary = read_json(output / "summary.json")
    assert (
        summary["mode"] == "replay"
        and summary["send_calls"] == 1
        and summary["fill_count"] == 2
    )
    (root / "examples" / "chapter08.json").write_text("{}", encoding="utf8")
    failed = invoke()
    assert failed.returncode != 0 and failed.stderr
    assert old.read_text(encoding="utf8") == "保留旧结果"
    assert b"dashboard.html" not in failed.stdout
    assert list((root / "runs").glob("replay-none-*")) == folders
