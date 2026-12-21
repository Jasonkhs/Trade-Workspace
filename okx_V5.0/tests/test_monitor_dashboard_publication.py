"""T23/T24/T37/T38 从真实演练目录到单文件只读看板的发布验证。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from v5.monitor import build_dashboard
from v5.monitor.audit import MonitorError, load_monitor
from v5.monitor.dashboard_overview import chart_data
from v5.replay.runner import resume_run, run_replay


def before_after(directory):
    return {
        item.name: hashlib.sha256(item.read_bytes()).hexdigest()
        for item in directory.iterdir()
        if item.is_file() and item.name != "dashboard.html"
    }


def test_m09_a1_t37_same_run_republication_and_disconnection(tmp_path, monkeypatch):
    """历史静态数值来自该运行，检查点、账本、表单不会因断线或重绘修改。"""
    directory = run_replay(output=tmp_path / "study")
    model = load_monitor(directory)
    initial = before_after(directory)
    monkeypatch.chdir(tmp_path)
    relative = Path(directory.name)
    page = build_dashboard(relative)
    assert page == relative / "dashboard.html"
    first = page.read_text(encoding="utf8")
    forms = directory / "monitor" / "forms.json"
    saved = forms.read_bytes()
    assert (
        model["summary"]["run_id"] in first
        and model["evidence"]["economic_fingerprint"] in first
    )
    assert "历史已核验" in first and "账面与模拟端核对" in first
    assert "999.67" in first and "共 2 笔" in first
    assert json.loads(saved)["F06"]["run_id"] == model["summary"]["run_id"]
    assert before_after(directory) == initial
    assert page == build_dashboard(
        relative, connected=False, as_of="2026-01-01T08:01:00Z"
    )
    disconnected = page.read_text(encoding="utf8")
    assert "仅显示历史值" in disconnected and "心跳已过期" in disconnected
    assert "未接入" in disconnected and "提议核实已批准的备用通道" in disconnected
    assert (
        "2026-01-01 08:00:14 UTC" in disconnected
        and "2026-01-01 08:01:00" in disconnected
    )
    assert "999.67" in disconnected and "通知仅在模拟收件箱中记录" in disconnected
    assert forms.read_bytes() == saved and before_after(directory) == initial


def test_m09_a1_t37_cross_run_removes_stale_dashboard(tmp_path):
    """混入相同品种的另一份事实后必须撤下旧数字，原文件保留以供复核。"""
    directory = run_replay(output=tmp_path / "primary")
    other = run_replay(output=tmp_path / "other", mode="shadow")
    page = build_dashboard(directory)
    assert "999.67" in page.read_text(encoding="utf8")
    injected = (other / "events.jsonl").read_bytes()
    (directory / "events.jsonl").write_bytes(injected)
    with pytest.raises(MonitorError):
        build_dashboard(directory)
    contents = page.read_text(encoding="utf8")
    assert "证据未通过核验" in contents
    assert (
        "999.67" not in contents
        and "plot-data" not in contents
        and "sim-A" not in contents
    )
    assert (directory / "events.jsonl").read_bytes() == injected


def test_m09_a2_t23_t24_channel_loss_and_form_audit_conflict(tmp_path):
    target = run_replay(output=tmp_path / "lost", fault="heartbeat-loss")
    page = build_dashboard(target)
    contents = page.read_text(encoding="utf8")
    assert "心跳失效" in contents and "需当次人工核验" in contents
    assert "提议核实已批准的备用通道" in contents and "模拟发送" in contents
    forms = target / "monitor" / "forms.json"
    injected = b'{"api_key":"SIMULATED-ONLY-DO-NOT-REPEAT"}'
    forms.write_bytes(injected)
    with pytest.raises(MonitorError) as cause:
        build_dashboard(target)
    contents = page.read_text(encoding="utf8")
    assert "证据未通过核验" in contents
    assert "SIMULATED-ONLY" not in contents + str(cause.value)
    assert forms.read_bytes() == injected


def test_m09_a3_t25_unsafe_target_does_not_modify_user_file(tmp_path, monkeypatch):
    directory = run_replay(output=tmp_path / "user-target")
    output = directory / "dashboard.html"
    body = "已有个人说明"
    output.write_text(body, encoding="utf8")
    with pytest.raises(MonitorError, match="未覆盖"):
        build_dashboard(directory)
    assert output.read_text(encoding="utf8") == body
    assert not (directory / "monitor").exists()
    output.unlink()
    owned = build_dashboard(directory)
    before = owned.read_bytes()
    # 沙箱可能不允许建立硬链接。只模拟该看板的链接计数，路径与文件均为真实产物。
    stat = Path.stat

    def linked_metadata(path, *args, **kwargs):
        info = stat(path, *args, **kwargs)
        if path == owned:
            return SimpleNamespace(st_mode=info.st_mode, st_nlink=2)
        return info

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "stat", linked_metadata)
        with pytest.raises(MonitorError, match="未覆盖"):
            build_dashboard(directory)
    assert before == owned.read_bytes()


def test_m09_a1_single_spot_position_units_and_cash_chart(tmp_path):
    """现货持仓、两档不同成交价和保护量使用 BTC，不能套用永续张数或结算。"""
    source = Path(__file__).resolve().parents[1] / "examples" / "multi_hour.json"
    data = json.loads(source.read_bytes())
    data["label"] = "现金现货"
    data["rounds"] = data["rounds"][:1]
    data["events"] = data["events"][:3]
    data["initial"]["collateral"] = "0"
    config = tmp_path / "cash.json"
    config.write_text(json.dumps(data), encoding="utf8")
    directory = run_replay(config, output=tmp_path / "spot")
    model = load_monitor(directory)
    html = build_dashboard(directory).read_text(encoding="utf8")
    assert model["summary"]["btc"] == "0.004" and model["summary"]["contracts"] == "0"
    assert "已覆盖 0.004 BTC" in html and "现货不适用" in html
    assert "49,998" in html and "50,000" in html
    assert '"name":"现货现金"' in html and '"name":"永续抵押品"' not in html


def test_m09_a3_t25_local_funding_mismatch_is_not_income(tmp_path):
    """账面误记的 +0.03 不应显示为绿色收入，保留账单、曲线和 +0.06 差额。"""
    target = run_replay(output=tmp_path / "funding", fault="funding-sign")
    model = load_monitor(target)
    page = build_dashboard(target).read_text(encoding="utf8")
    assert model["summary"]["reconciliation_status"] == "mismatch"
    assert '<span class="tentative">+0.03</span>' in page
    assert '<span class="gain">+0.03</span>' not in page
    assert "账面待核 · 永续结算" in page and "资金费 · 账面待核" in page
    assert '<span class="tentative">+0.06</span>' in page
    assert '<span class="loss">-0.03</span>' in page
    cash_curve = next(row for row in chart_data(model) if row["name"] == "永续抵押品")
    assert cash_curve["pending"] is True and cash_curve["labels"] == [
        "永续抵押品 · 账面待核"
    ]
    assert cash_curve["points"][-1]["values"] == ["999.73"]
    assert 'data.pending ? ["#f5c175"] : standard' in page


def test_m09_a5_t38_must_complete_checkpoint_before_publishing(tmp_path):
    directory = run_replay(output=tmp_path / "restart", stop_after_first_fill=True)
    with pytest.raises(MonitorError):
        build_dashboard(directory)
    assert not (directory / "dashboard.html").exists()
    resumed = resume_run(directory)
    contents = build_dashboard(resumed).read_text(encoding="utf8")
    assert "检查点恢复" in contents and "已覆盖 6 张" in contents
    assert "已达到目标" in contents and "999.67" in contents and "共 2 笔" in contents
