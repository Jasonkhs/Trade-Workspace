"""T08/T09/T10 完整开发交付、不同费用口径和首处不一致定位。"""

from copy import deepcopy
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from v5.data.contracts import digest
from v5.strategy import ResearchRegistry
from v5.strategy import study, spot, ft_native
from v5.strategy.spot import native_request, native_config_hash, reconcile, replay


def short_trace():
    signals = (0, 0, 1, 1, 1, 0, 0, 1, 0, 0, 0)
    rows = [
        dict(
            ts=1767225600000 + idx * 3600000,
            open=str(50000 + idx * 100),
            high=str(50200 + idx * 100),
            low=str(49900 + idx * 100),
            close=str(50100 + idx * 100),
            volume="10",
            signal=signal,
        )
        for idx, signal in enumerate(signals)
    ]
    return replay(rows, "0.001")["trace"]


def independent_result(trace):
    # 固定的 Freqtrade 2026.4 离线原生结果。测试运行时不需要安装第二引擎。
    fills = []
    for ts, side, price, amount in (
        (1767236400000, "buy", "50300", "0.1988071570"),
        (1767247200000, "sell", "50600", "0.1988071570"),
        (1767254400000, "buy", "50800", "0.1976295768"),
        (1767258000000, "sell", "50900", "0.1976295768"),
    ):
        fills.append(
            {
                "ts": ts,
                "side": side,
                "price": price,
                "quantity": amount,
                "fee_rate": "0.001",
                "exit_reason": None if side == "buy" else "exit_signal",
            }
        )
    return {
        "version": "2026.4",
        "trade_count": 2,
        "initial_usdt": "10000",
        "balance_usdt": "10039.24653468",
        "fills": fills,
        "input_hash": digest(native_request(trace, "0.001")),
        "native_config_hash": native_config_hash("0.001"),
    }


def test_t09_raw_fee_basis_and_injected_discrepancies():
    """T09 手续费口径差异、故意错单和首处分歧。"""
    trace = short_trace()
    external = independent_result(trace)
    result = reconcile(trace, external, "0.001")
    assert result["verdict"] == "matched"
    assert result["raw_return_gap"] == pytest.approx(1.968111307287801e-6, abs=1e-13)
    assert result["max_normalized_equity_error"] == 0
    assert len(result["fills"]) == 4
    for key, value in (
        ("price", "52000"),
        ("quantity", "1.5"),
        ("fee_rate", "0.002"),
        ("side", "buy"),
        ("ts", 123),
    ):
        altered = deepcopy(external)
        altered["fills"][1][key] = value
        difference = reconcile(trace, altered, "0.001")
        assert difference["verdict"] == "mismatch"
        assert difference["first_difference"]["field"] == key
        assert difference["first_difference"]["ts"] == 1767247200000
        assert difference["first_difference"]["last_agreed_ts"] == 1767236400000
    altered = {**external, "balance_usdt": "10012.3"}
    assert (
        reconcile(trace, altered, "0.001")["first_difference"]["field"] == "wallet_usdt"
    )


def test_t09_empty_run_or_other_input_never_matches():
    """T09 相同无成交路径不是一次独立成交验证。"""
    empty = [{**row, "signal": 0} for row in short_trace()]
    trace = replay(empty, "0.001")["trace"]
    external = {
        **independent_result(trace),
        "trade_count": 0,
        "balance_usdt": "10000",
        "fills": [],
    }
    assert reconcile(trace, external, "0.001")["verdict"] == "no_trades"
    assert (
        reconcile(trace, {**external, "input_hash": "other"}, "0.001")[
            "first_difference"
        ]["field"]
        == "input_hash"
    )


def test_t08_t10_development_evidence_freeze_and_cost_stress(tmp_path, monkeypatch):
    """T08 T10 M03-A5 双倍费用、延迟和流动性各有结果，改动任一冻结文件会在独立调用前停止。"""
    central = tmp_path / "central" / "all.sqlite"
    monkeypatch.setattr(study, "_registry", lambda: ResearchRegistry(central))
    output = tmp_path / "independent" / "study"
    summary = study.run_study(
        output, start="2026-01-01T00:00:00Z", end="2026-01-08T00:00:00Z"
    )
    assert summary["engineering"] == "not_run" and summary["trades"] > 0
    assert (
        summary["strategy_eligibility"] == "development_only"
        and not summary["account_authorized"]
    )
    report = json.loads(Path(summary["report"]).read_bytes())
    f02 = json.loads((output / "F02.json").read_bytes())
    f03 = json.loads((output / "F03.json").read_bytes())
    assert report["availability"] == f02["availability"] == f03["availability"]
    assert f02["availability"]["counts"] == {
        "observed": 168,
        "estimated": 0,
        "unknown": 0,
    }
    assert f02["availability"]["sources"][0]["min_delay_seconds"] == 4
    assert f02["availability"]["decision_delay_seconds"] == 60
    old = report["summary"]
    doubled = report["stress"]["fee_x2"]
    assert doubled["fee_ratio_sum"] == pytest.approx(old["fee_ratio_sum"] * 2)
    assert doubled["net_return"] < old["net_return"]
    assert report["stress"]["delay_plus_one_hour"]["net_return"] != old["net_return"]
    assert report["stress"]["thin_book"]["partial_steps"] > 0
    assert "不适用" in report["stress"]["funding"]
    assert report["causality"]["status"] == "matched"
    assert len(report["folds"]) == 3
    assert all(
        row["training_estimate"]["status"]
        in ("READY", "INSUFFICIENT_SAMPLES", "INSUFFICIENT_BLOCKS")
        for row in report["folds"]
    )
    trials = json.loads((output / "trials.json").read_bytes())
    assert len(trials) == 3 and all(x["verdict"] != "accepted" for x in trials)
    assert (output / "F03.json").is_file()
    actual, fee = study._read_trace(output, ResearchRegistry(central))
    assert len(actual) == 168 and fee == "0.001"
    with (output / "signals.json").open("a", encoding="utf8") as stream:
        stream.write(" ")
    with pytest.raises(ValueError, match="冻结产物"):
        study.compare_study(output, ft_python="no-interpreter-should-be-touched")
    with pytest.raises(FileExistsError):
        study.run_study(output)


def test_t08_missing_data_rejected_before_replay(tmp_path, monkeypatch):
    """T08 保留失败立项、数据来源及失败位置，不能把缺失成本或时点补零。"""
    central = tmp_path / "isolated.db"
    monkeypatch.setattr(study, "_registry", lambda: ResearchRegistry(central))
    archive = tmp_path / "short.csv"
    archive.write_text(
        "ts,open,high,low,close,volume\n1767225600000,10,11,9,10,1\n", encoding="utf8"
    )
    with pytest.raises(ValueError, match="NO_NEW_DECISION"):
        study.run_study(
            tmp_path / "gap",
            source=archive,
            start="2026-01-01T00:00:00Z",
            end="2026-01-06T00:00:00Z",
        )
    assert (tmp_path / "gap" / "study_failure.json").is_file()
    assert not (tmp_path / "gap" / "frozen.json").exists()


def test_t09_t10_central_comparison_immutable_and_read_only(tmp_path, monkeypatch):
    """T09 T10 冻结对照不能换目录重做。只读核验既不建库也不改表。"""
    central = tmp_path / "登记簿 #1" / "central.sqlite"
    with pytest.raises(FileNotFoundError):
        ResearchRegistry(central, read_only=True)
    assert not central.parent.exists()
    registry = ResearchRegistry(central)
    monkeypatch.setattr(study, "_registry", lambda: registry)
    trace = short_trace()
    sequence = [
        {
            "available_at": "2026-01-01T00:00:00Z",
            "input_hash": digest(trace),
            "instrument_ids": ["BTC-USDT"],
        }
    ]
    output = tmp_path / "one"
    output.mkdir()
    for name in ("F01.json", "F02.json", "report.json", "trials.json"):
        (output / name).write_text("{}", encoding="utf8")
    frozen = study._freeze(
        output, registry, "r-1", sequence, trace, "0.001", {"slice_hash": digest(trace)}
    )
    copied = tmp_path / "two"
    shutil.copytree(output, copied)
    readonly = ResearchRegistry(central, read_only=True)
    assert readonly.export_comparison("r-1", expected_hash=frozen) is None
    example = {
        **independent_result(trace),
        "adapter_sha256": study._code_versions()["code"]["ft_native.py"],
    }
    # 源码、消费输入或原生配置任一不一致时，写失败证据并禁止登记对照。
    with monkeypatch.context() as scoped:
        versions = study._code_versions()
        versions["code"]["ft_native.py"] = "changed"
        scoped.setattr(study, "_code_versions", lambda: versions)
        scoped.setattr(
            study, "run_native", lambda *_: pytest.fail("不能运行变更后的适配器")
        )
        with pytest.raises(ValueError, match="冻结代码已改变"):
            study.compare_study(output, ft_python="no-external-interpreter")
        assert (
            "ft_native.py"
            in json.loads((output / "comparison_error.json").read_bytes())["reason"]
        )
    for key in ("input_hash", "native_config_hash", "adapter_sha256"):
        bad = {**example, key: "other"}
        monkeypatch.setattr(study, "run_native", lambda *args: bad)
        with pytest.raises(ValueError, match=key):
            study.compare_study(output, ft_python="no-external-interpreter")
        assert (
            readonly.export_comparison("r-1") is None
            and not (output / "comparison.json").exists()
        )
    monkeypatch.setattr(study, "run_native", lambda *args: example)
    actual = study.compare_study(output, ft_python="no-external-interpreter")
    assert actual["run_id"] == "r-1" and actual["frozen_hash"] == frozen
    assert actual["verdict"] == "matched"
    before = central.read_bytes()
    assert readonly.export_comparison("r-1", expected_hash=frozen) == actual
    with pytest.raises(ValueError, match="FROZEN_CHANGED"):
        readonly.export_comparison("r-1", expected_hash="other")
    with pytest.raises(sqlite3.OperationalError), readonly.transaction() as conn:
        conn.execute("CREATE TABLE unexpected (id INTEGER)")
    assert central.read_bytes() == before
    monkeypatch.setattr(study, "run_native", lambda *_: pytest.fail("不应重做"))
    assert study.compare_study(copied, ft_python="no-external-interpreter") == actual
    changed = {**actual, "verdict": "mismatch"}
    with pytest.raises(ValueError, match="COMPARISON_CHANGED"):
        registry.record_comparison(changed)
    assert readonly.export_comparison("r-1") == actual
    with registry.transaction() as conn:
        conn.execute("UPDATE research_comparisons SET contents='{}' WHERE run_id='r-1'")
    with pytest.raises(ValueError, match="COMPARISON_CHANGED"):
        readonly.export_comparison("r-1")


def test_t09_native_hash_uses_actual_fields_and_raw_echo_is_never_replaced(monkeypatch):
    """隔离端按最终双精度与 UTC 列计算。故意修改无成交影响的字段也必须发现。"""
    trace = short_trace()
    rows = [
        SimpleNamespace(
            **{k: r[k] for k in ("signal", "open", "high", "low", "close", "volume")},
            date=SimpleNamespace(value=r["ts"] * 1_000_000),
        )
        for r in trace
    ]
    expected = spot.consumed_hash(trace, "0.001")
    assert ft_native.consumed_fingerprint("BTC/USDT", "1h", 0.001, rows) == expected
    rows[0].volume = "12"
    other = ft_native.consumed_fingerprint("BTC/USDT", "1h", 0.001, rows)
    assert other != expected
    actual = {
        **independent_result(trace),
        "adapter_sha256": study._code_versions()["code"]["ft_native.py"],
    }
    for missing in (False, True):
        reply = {**actual, "input_hash": other}
        if missing:
            reply.pop("input_hash")
        monkeypatch.setattr(
            spot.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(
                returncode=0, stdout=json.dumps(reply)
            ),
        )
        with pytest.raises(ValueError, match="input_hash"):
            spot.run_native(trace, "0.001", sys.executable)
        assert (
            reconcile(trace, reply, "0.001")["first_difference"]["field"]
            == "input_hash"
        )


def test_t08_development_time_estimates_disclose_counts_delays_and_limitations(
    tmp_path, monkeypatch
):
    archive = tmp_path / "seen.csv"
    rows = ["ts,open,high,low,close,volume"]
    rows.extend(f"{1767225600000 + i * 3600000},10,11,9,10,1" for i in range(120))
    archive.write_text("\n".join(rows), encoding="utf8")
    monkeypatch.setattr(
        study, "_registry", lambda: ResearchRegistry(tmp_path / "index.db")
    )
    output = tmp_path / "out"
    summary = study.run_study(
        output,
        start="2026-01-01T00:00:00Z",
        end="2026-01-06T00:00:00Z",
        source=archive,
        delay_seconds=87,
    )
    metadata = summary["availability"]
    assert metadata["total"] == 120 and metadata["counts"] == {
        "estimated": 120,
        "observed": 0,
        "unknown": 0,
    }
    assert metadata["ratios"] == {"estimated": 1.0, "observed": 0, "unknown": 0}
    assert metadata["sources"][0]["max_delay_seconds"] == 87
    assert metadata["allow_estimated"] and metadata["decision_delay_seconds"] == 87
    assert "87 秒" in metadata["model"] and "估计" in metadata["limitation"]
    for name in ("F02", "report", "F03"):
        assert (
            json.loads((output / (name + ".json")).read_bytes())["availability"]
            == metadata
        )
