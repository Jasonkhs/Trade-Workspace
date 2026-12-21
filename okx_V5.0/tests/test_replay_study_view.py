"""单独的研究页面只能消费绑定同一研究编号的冻结证据。"""

from base64 import b64encode
from hashlib import sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from shutil import copytree, copyfile

import pytest

from v5.cli import main
from v5.data.contracts import digest
from v5.replay.manifest import file_hash
from v5.research_view import build_study_report
from v5.research_view.charts import extrema
from v5.research_view.evidence import read_study
from v5.research_view.render import render_study
from v5.strategy import registry, study
from v5.strategy.spot import native_request


class Inspector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.targets = []
        self.tags = []
        self.policy = ""

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        attrs = dict(attrs)
        assert "src" not in attrs
        if "id" in attrs:
            assert attrs["id"] not in self.ids
            self.ids.add(attrs["id"])
        if tag == "meta" and attrs.get("http-equiv") == "Content-Security-Policy":
            self.policy = attrs["content"]
        if tag == "a":
            assert attrs["href"].startswith("#")
            self.targets.append(attrs["href"][1:])


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    root = tmp_path_factory.mktemp("study")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(registry, "REGISTRY_PATH", root / "central.sqlite3")
        assert (
            main(
                [
                    "study",
                    "--start",
                    "2026-01-01T00:00:00Z",
                    "--end",
                    "2026-01-08T00:00:00Z",
                    "--output",
                    str(root / "source"),
                ]
            )
            == 0
        )
    return root


@pytest.fixture
def archive(tmp_path, sample, monkeypatch):
    log = tmp_path / "测试登记簿.sqlite3"
    copyfile(sample / "central.sqlite3", log)
    monkeypatch.setattr(registry, "REGISTRY_PATH", log)
    return copytree(sample / "source", tmp_path / "研究 目录")


def test_t24_t37_report_strictly_local_and_read_only(archive, monkeypatch):
    """T24 T37 无脚本、无外链、无开户提示，重读冻结文件不改登记库和旧页面。"""
    path = archive / "study.html"
    payload = path.read_text(encoding="utf8")
    inspector = Inspector()
    inspector.feed(payload)
    assert len(inspector.targets) == 6 and set(inspector.targets) <= inspector.ids
    assert {"form", "script", "iframe", "button", "object", "img"}.isdisjoint(
        inspector.tags
    )
    assert "default-src 'none'" in inspector.policy
    css = re.search(r"<style>([\s\S]+?)</style>", payload).group(1)
    assert b64encode(sha256(css.encode()).digest()).decode() in inspector.policy
    for term in [
        "Freqtrade 未测",
        "净值与回撤",
        "训练净收益",
        "验证净收益",
        "买入持有",
        "成本与执行压力",
        "独立工程对照",
        "模拟成交",
        "仅供开发",
        "未获终审",
        "仅开发样本",
    ]:
        assert term in payload
    assert "dashboard.html" not in payload and str(archive) not in payload
    stamp = path.stat().st_mtime_ns
    before = file_hash(registry.REGISTRY_PATH)
    monkeypatch.setattr(
        study, "run_study", lambda *_args, **_kw: pytest.fail("禁止重算")
    )
    monkeypatch.setattr(
        study, "run_native", lambda *_args, **_kw: pytest.fail("禁止启动外部对照")
    )
    assert main(["report", str(archive)]) == 0
    assert (
        path.stat().st_mtime_ns == stamp and file_hash(registry.REGISTRY_PATH) == before
    )
    path.write_text("自有文档", encoding="utf8")
    with pytest.raises(FileExistsError, match="未覆盖"):
        build_study_report(archive)
    assert path.read_text(encoding="utf8") == "自有文档"


@pytest.mark.parametrize(
    "name",
    [
        "signals.json",
        "F01.json",
        "F02.json",
        "report.json",
        "replay.csv",
        "trials.json",
    ],
)
def test_t16_t37_report_refuses_changed_file(archive, name):
    """T16 T37 逐一改变冻结文件的原始字节必须被识别。"""
    with (archive / name).open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(ValueError, match=name):
        build_study_report(archive)


def test_t37_central_registry_missing_never_creates(archive, monkeypatch, tmp_path):
    """T37 丢失中央冻结时，不能从本地报告反建登记簿。"""
    missing = tmp_path / "missing.sqlite3"
    monkeypatch.setattr(registry, "REGISTRY_PATH", missing)
    with pytest.raises((ValueError, FileNotFoundError)):
        read_study(archive)
    assert not missing.exists()


def test_t09_t37_mismatch_report_does_not_replace_prior(archive, monkeypatch):
    """T09 T37 故障模拟的独立引擎零成交，逐笔报告首处漏单差异。"""
    frozen = json.loads((archive / "frozen.json").read_bytes())
    original = file_hash(archive / "study.html")

    def no_fills(trace, fee, interpreter):
        return {
            "version": "2026.4",
            "initial_usdt": "10000",
            "balance_usdt": "10000",
            "fills": [],
            "trade_count": 0,
            "adapter_sha256": frozen["versions"]["code"]["ft_native.py"],
            "native_config_hash": frozen["versions"].get("native_config_hash"),
            "input_hash": digest(native_request(trace, fee)),
        }

    monkeypatch.setattr(study, "run_native", no_fills)
    assert (
        main(["compare", str(archive), "--freqtrade-python", str(Path("test-python"))])
        == 1
    )
    html = (archive / "study-compared.html").read_text(encoding="utf8")
    assert "missing_fill" in html and "首处差异" in html and "存在差异" in html
    assert "原生净收益" in html and "按自研费率口径复算" in html
    unsanitized = read_study(archive)
    unsanitized["comparison"]["version"] = "test<unsafe>"
    preview = render_study(unsanitized)
    assert "&lt;unsafe&gt;" in preview and "test<unsafe>" not in preview
    assert file_hash(archive / "study.html") == original
    target = archive / "comparison.json"
    result = json.loads(target.read_bytes())
    result.update(verdict="matched", first_difference=None)
    target.write_text(json.dumps(result), encoding="utf8")
    with pytest.raises(ValueError, match="独立对照"):
        read_study(archive)


def test_t37_report_rejects_modified_permission_or_identity(archive):
    """T37 冻结身份和摘要中的账户权限不能被修改。"""
    summary = archive / "F03.json"
    content = summary.read_bytes()
    summary.write_text(
        json.dumps({**json.loads(content), "account_authorized": True}), encoding="utf8"
    )
    with pytest.raises(ValueError, match="F03"):
        read_study(archive)
    summary.write_bytes(content)
    path = archive / "frozen.json"
    data = json.loads(path.read_bytes())
    data["trading_enabled"] = True
    path.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError, match="冻结清单"):
        read_study(archive)


def test_t37_comparison_interrupted_preserves_previous_report(archive, monkeypatch):
    """T37 后补独立对照被拒绝时另存失败版，不显示错误日志中的任意外部字段。"""
    original = file_hash(archive / "study.html")

    def failed(trace, fee, interpreter):
        raise RuntimeError("private-test-marker")

    monkeypatch.setattr(study, "run_native", failed)
    assert main(["compare", str(archive), "--freqtrade-python", "test-python"]) == 2
    html = (archive / "study-comparison-error.html").read_text(encoding="utf8")
    assert "对照中断" in html and "private-test-marker" not in html
    assert file_hash(archive / "study.html") == original
    assert not (archive / "comparison.json").exists()
    path = archive / "comparison_error.json"
    data = json.loads(path.read_bytes())
    data["frozen_file_hash"] = "0" * 64
    path.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError, match="对照失败记录"):
        read_study(archive)


def test_t37_verified_availability_and_delay(archive):
    """T37 归档切片披露按同一中央登记计量，不能用决策延迟替代实收时间。"""
    html = (archive / "study.html").read_text(encoding="utf8")
    assert "已见开发样本" in html and "未见终审样本尚未测试" in html
    assert (
        "估计可见时间" in html
        and "收盘后 4 秒" in html
        and "决策延迟参数为 60 秒" in html
    )
    assert "100.00%" in html and "0.00%" in html
    summary = archive / "F03.json"
    data = json.loads(summary.read_bytes())
    data["availability"]["ratios"]["estimated"] = 0.8
    summary.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError, match="F03"):
        read_study(archive)


def test_t37_long_series_preserves_extrema_and_order():
    """T37 显示降采样须保留极端回撤、峰值、首尾和时间顺序。"""
    values = [1.0] * 30000
    values[501] = 1.3
    values[21555] = 0.5
    selected = extrema(values)
    assert {0, 501, 21555, 29999} <= set(selected)
    assert selected == sorted(set(selected))
    assert len(selected) <= 1562
