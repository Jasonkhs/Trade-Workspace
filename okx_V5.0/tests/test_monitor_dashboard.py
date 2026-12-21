"""M09-A1 至 A5 的页面边界。服务端的证据与恢复判断由 audit 和 forms 独立测试。"""

from __future__ import annotations

from copy import deepcopy
from html.parser import HTMLParser
import json
from pathlib import Path
import re

import pytest

from v5.monitor._evidence import public
from v5.monitor._integrity import verified_run
from v5.monitor.dashboard import render_dashboard
from v5.monitor.dashboard_common import PERP, SPOT, matched_account
from v5.monitor.dashboard_overview import chart_data, _protected
from v5.monitor.dashboard_tables import _event_state
from v5.replay.runner import run_replay

ROOT = Path(__file__).resolve().parents[1]


class Page(HTMLParser):
    """用 HTML 解析器核验真实标签与链接，避免把脚本或转义后的文本当成标签。"""

    def __init__(self, contents):
        super().__init__()
        self.items = []
        self.feed(contents)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.items.append((tag, dict(attrs)))

    def tagged(self, tag):
        return [attrs for name, attrs in self.items if name == tag]


def _visual_model(directory):
    """仅供纯视图测试。读取同一运行核验后的脱敏投影，不能调用页面发布接口。"""
    raw = verified_run(directory)
    model = {
        key: public(raw[key])
        for key in "summary manifest rounds ledger fills state equity costs backtest events".split()
    }
    model["health"] = {
        "status": "historical",
        "last_success_at": model["summary"]["at"],
        "as_of": model["summary"]["at"],
        "execution_authorized": False,
    }
    return model


@pytest.fixture(scope="module")
def playback(tmp_path_factory):
    return run_replay(output=tmp_path_factory.mktemp("ui") / "chapter08")


def test_m09_a1_t34_t37_links_chart_and_non_real_time(playback):
    """实际两笔成交、五项分录、六次余额与三次净值分别展示。"""
    model = _visual_model(playback)
    html = render_dashboard(model, generated_at="2026-04-03T10:12:15Z")
    parsed = Page(html)
    assert "本地历史模拟 · 非实时" in html and "账户未授权" in html
    assert "2026-01-01 08:00:14 UTC" in html and "2026-04-03 10:12:15 UTC" in html
    assert "已覆盖 6 张" in html and "49,000 USDT" in html
    assert "999.67" in html and "300.00" in html and "0.30" in html
    assert "共 2 笔" in html and "已达到目标" in html and "保留已有保护" in html
    assert "-0.03" in html and "买卖点差" in html
    assert model["summary"]["run_id"] in html
    assert model["summary"]["input_fingerprint"] in html
    button_attrs = parsed.tagged("button")
    assert {b.get("data-decision") for b in button_attrs} == {None, "D1", "D2"}
    assert {b.get("data-events-for") for b in button_attrs} == {None, "D1", "D2"}
    assert {s["data-filter"] for s in parsed.tagged("select")} == {
        "decisionId",
        "state",
        "source",
        "kind",
    }
    ids = [attrs["id"] for _, attrs in parsed.items if "id" in attrs]
    assert len(ids) == len(set(ids))
    tabs = [b["aria-controls"] for b in button_attrs if b.get("role") == "tab"]
    assert [b["aria-label"] for b in button_attrs if b.get("role") == "tab"] == [
        "概览",
        "决策记录",
        "成交与账本",
        "事件追踪",
        "监控与来源",
    ]
    assert re.findall(
        r'<span class="tab-short" aria-hidden="true">([^<]+)</span>', html
    ) == ["概览", "决策", "账本", "事件", "监控"]
    assert "账面待核 · 永续结算" not in html
    assert tabs == ["overview", "decisions", "ledger", "events", "audit"] and set(
        tabs
    ) <= set(ids)
    event_rows = [d for d in parsed.tagged("details") if "data-source" in d]
    assert len(event_rows) == len(model["events"])
    assert {row["data-source"] for row in event_rows} == {
        f"M{i:02}" for i in range(1, 9)
    }
    assert (
        len([row for row in parsed.tagged("tr") if row.get("data-decision-id") == "D1"])
        == 5
    )
    series = {plot["name"]: plot["points"] for plot in chart_data(model)}
    assert [p["values"][0] for p in series["永续抵押品"]] == [
        "1000",
        "1000",
        "999.8",
        "999.7",
        "999.7",
        "999.67",
    ]
    assert [p["values"][0] for p in series["账户净值"]] == ["1000", "999.67", "999.67"]
    assert len(series["盘口"]) == 2 and series["盘口"][0]["values"] == ["50000"] * 3


def test_m09_a2_t23_t24_no_executable_evidence_and_no_network(playback):
    """脱敏以外的防线。模拟异常文本同时进入属性、事件正文及图表 JSON。"""
    model = _visual_model(playback)
    text = '</script><img src=x onerror="alert(1)"><script>\u2028&'
    model["rounds"][0]["decision_id"] = text
    model["events"][0]["body"]["reason"] = text
    model["health"]["reasons"] = [text]
    model["summary"]["run_id"] = text
    html = render_dashboard(model)
    page = Page(html)
    assert text not in html and "&lt;img" in html
    assert not page.tagged("img") and not page.tagged("form")
    assert all(
        "src" not in entry and not any(k.startswith("on") for k in entry)
        for _, entry in page.items
    )
    assert [entry["href"] for entry in page.tagged("a")] == ["monitor/forms.json"]
    scripts = page.tagged("script")
    assert len(scripts) == 2 and scripts[0]["nonce"] == scripts[1]["nonce"]
    assert page.tagged("style")[0]["nonce"] == scripts[0]["nonce"]
    assert "default-src 'none'" in html and "connect-src 'none'" in html
    assert "innerHTML" not in html and "fetch(" not in html and "eval(" not in html
    match = re.search(
        r'<script type="application/json" id="plot-data" [^>]+>(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match and json.loads(match[1])[-1]["points"][0]["name"] == text


def test_m09_a3_t20_t25_missing_is_not_zero_or_valid_protection(playback):
    """结算不符不混用旧快照，保护必须是正确方向、减仓、有效触发与足量。"""
    model = _visual_model(playback)
    original = deepcopy(model["summary"])
    assert _protected(original, PERP)[1] == "good"
    for field, value in (
        ("side", "buy"),
        ("instrument_id", SPOT),
        ("quantity", "5"),
        ("active", False),
        ("reduce_only", False),
        ("trigger_price", None),
        ("trigger_source", None),
    ):
        changed = deepcopy(original)
        changed["protection"][0][field] = value
        assert _protected(changed, PERP)[1] == "bad"
    assert matched_account(model)
    model["state"]["last_account"]["as_of"] = "2026-01-01T07:00:09Z"
    assert matched_account(model) == {}
    model["summary"].update(
        equity=None, reconciliation_status="mismatch", locks=["funding_mismatch"]
    )
    model["equity"][-1]["reconciliation_status"] = "mismatch"
    model["health"].update(status="blocked", reasons=["disconnected"])
    assert chart_data(model)[1]["points"][-1]["values"] == [None]
    html = render_dashboard(model)
    assert "仅显示历史值" in html and "未接入" in html
    assert "已覆盖 6 张" not in html and "持仓依据不完整" in html
    assert "账实不符" in html and "受限待核" in html
    assert "冻结 1 项" in html


def test_m09_a4_t21_skipped_action_and_unknown_limits(tmp_path):
    """拒单后跳过的原始撤单提议不应作为风控结果或可执行操作。"""
    target = run_replay(output=tmp_path / "case", fault="reject")
    model = _visual_model(target)
    skipped = [e for e in model["events"] if e["kind"] == "skipped_action"]
    assert skipped and all(_event_state(e) == "skipped" for e in skipped)
    model["health"]["metrics"] = {
        "order_rtt_ms": {
            "value": None,
            "source": "M06",
            "unit": "ms",
            "status": "not_assessed",
        }
    }
    html = render_dashboard(model)
    assert "保证金限制" in html and "跳过模拟动作" in html
    assert "本次未成交" in html and "无法评估" in html and "订单往返时间" in html


def test_m09_a1_multi_product_and_missing_views(tmp_path):
    target = run_replay(ROOT / "examples" / "multi_hour.json", output=tmp_path / "many")
    model = _visual_model(target)
    html = render_dashboard(model)
    names = {p["name"] for p in chart_data(model)}
    assert {"现货盘口", "永续盘口", "账户净值", "永续抵押品", "现货现金"} <= names
    assert "BTC 组合" in html and "现货持仓" in html
    assert "无新决策" in html and "缺少策略观点" in html
    assert (
        len(
            [
                d
                for d in Page(html).tagged("details")
                if "decision-item" in d.get("class", "")
            ]
        )
        == 5
    )
