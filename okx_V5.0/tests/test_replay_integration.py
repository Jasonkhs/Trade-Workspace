"""M01 到 M08 的真实离线模块联合验收。模拟行情、预测、盘口和账户单列。"""

from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path

import pytest

from v5.cli import main
from v5.data import DataEngine
from v5.replay import AmbiguousEvents, first_difference
from v5.replay.common import PERP, fingerprint
from v5.replay.evidence import verify_trace
from v5.replay.manifest import CHAPTER_PATH, ROOT, file_hash
from v5.replay.runner import resume_run, run_replay


def data(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def case(folder: Path, name: str, **params):
    return run_replay(output=folder / name, **params)


def events(directory: Path, kind=None):
    rows = [
        json.loads(line)
        for line in (directory / "events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    return rows if kind is None else [row for row in rows if row["kind"] == kind]


def test_m08_a1_t34_t35_two_decisions_trace_back_to_input(tmp_path):
    """M08-A1 T18 T19 T34 T35 T37 回查 A1、F2、原委托及 D1，不把累计回报当成交。"""
    folder = case(tmp_path, "golden")
    summary = data(folder / "summary.json")
    manifest = data(folder / "manifest.json")
    expected = data(ROOT / "acceptance" / "golden.json")["chapter08"]["expected"]
    assert manifest["input_fingerprint"] == fingerprint(
        {k: manifest[k] for k in ("scenario", "mode", "fault", "limits")}
    )
    assert (summary["event_count"], summary["last_event_hash"]) == verify_trace(
        folder / "events.jsonl", manifest
    )
    for path, digest in data(folder / "integrity.json")["files"].items():
        assert file_hash(folder / path) == digest
    assert {row["source"] for row in events(folder)} == {f"M0{i}" for i in range(1, 9)}
    assert summary["reconciliation_status"] == "matched" and not summary["locks"]
    assert (
        summary["fill_count"] == 2 and summary["send_calls"] == expected["send_calls"]
    )
    for key, expected_key in (
        ("cash", "spot_cash"),
        ("collateral", "collateral"),
        ("fees", "total_fee"),
        ("funding", "signed_funding"),
        ("contracts", "held"),
        ("equity", "equity"),
    ):
        assert Decimal(summary[key]) == Decimal(expected[expected_key])
    d1, d2 = data(folder / "rounds.json")
    assert d1["plan"]["calculations"][PERP]["unit_loss"] == "1.25"
    assert d1["review"]["action"] == "allow"
    assert d1["plan"]["snapshot"]["decision_id"] == d1["review"]["decision_id"] == "D1"
    intent = d1["plan"]["intents"][0]
    assert intent["quantity"] == "10" and d1["review"]["order_intent_ids"] == [
        intent["order_intent_id"]
    ]
    assert d2["account"]["positions"][0]["quantity"] == "6"
    assert d2["plan"]["target"]["targets"][0]["target_quantity"] == "6"
    assert (
        d2["outcome"] == "HOLD"
        and d2["plan"]["intents"] == []
        and d2["submission"] is None
    )
    assert "already_at_target" in d2["reasons"]
    ledger = data(folder / "ledger.json")
    fills = data(folder / "fills.json")
    assert [row["quantity"] for row in fills] == ["4", "2"]
    assert [row["amount"] for row in ledger if row["event_type"] == "fee"] == [
        "-0.2",
        "-0.1",
    ]
    assert [row["source_id"] for row in ledger if row["event_type"] == "funding"] == [
        "B1"
    ]
    state = data(folder / "state.json")
    assert state["orders"][0]["client_order_id"] == intent["client_order_id"]
    assert {fill["order_id"] for fill in fills} == {state["orders"][0]["order_id"]}
    assert state["orders"][0]["status"] == "canceled"
    assert state["orders"][0]["filled_quantity"] == "6" and not state["open_orders"]
    history = events(folder, "accounting")
    assert [row["body"]["contracts"] for row in history] == ["0", "4", "6", "6", "6"]
    assert [row["body"]["risk_occupation"]["total"] for row in history[:4]] == [
        "12.5",
        "12.5",
        "12.5",
        "7.5",
    ]
    assert history[2]["body"]["open_orders"][0]["quantity"] == "4"
    assert history[2]["body"]["protection"][0]["quantity"] == "6"
    assert data(folder / "backtest.json")["metrics"]["final_equity"] == "999.67"
    assert data(folder / "venue.json")["original_account"]["fills"] == fills
    assert not summary["account_authorized"] and not summary["strategy_admitted"]


@pytest.mark.parametrize(
    ("fault", "outcome", "reason"),
    [
        ("reject", "REJECT", "context.margin"),
        ("changed-account", "BLOCKED", "context.account.changed"),
        ("no-quote", "NO_NEW_DECISION", "NO_NEW_DECISION"),
        ("heartbeat-loss", "BLOCKED", "context.heartbeat_ok"),
        ("clock-drift", "REJECT", "context.clock_skew"),
    ],
)
def test_m08_a5_t14_t23_rejection_never_delivers_or_books(
    tmp_path, fault, outcome, reason
):
    """M08-A5 T14 T23 T28 T32 正式拒绝、复核失败、行情缺失与时钟异常。"""
    folder = case(tmp_path, fault, fault=fault)
    summary = data(folder / "summary.json")
    assert (
        summary["send_calls"] == summary["fill_count"] == 0
        and summary["collateral"] == "1000"
    )
    assert summary["funding"] == "0" and not data(folder / "ledger.json")
    first = data(folder / "rounds.json")[0]
    assert first["outcome"] == outcome and reason in first["reasons"]
    if outcome == "BLOCKED":
        assert first["review"]["action"] == "allow" and first["submission"]["sent"] == 0
        assert [
            e["kind"]
            for e in data(folder / "audit.json")
            if e["kind"] in ("registered", "preflight_reject")
        ][:2] == ["registered", "preflight_reject"]
    assert data(folder / "venue.json")["requests"] == []


def test_t17_timeout_receipts_queried_and_frozen(tmp_path):
    """T17 T20 T33 一次查空仍按原客户号补查，账实匹配也不解锁。"""
    directory = case(tmp_path, "lost", fault="timeout")
    summary = data(directory / "summary.json")
    assert summary["send_calls"] == 1 and summary["query_calls"] == 2
    assert summary["fill_count"] == 2 and summary["collateral"] == "999.67"
    assert summary["reconciliation_status"] == "matched"
    assert {lock["reason"] for lock in summary["locks"]} >= {
        "unknown_order",
        "query_unconfirmed",
    }
    sent = data(directory / "rounds.json")[0]["plan"]["intents"][0]["client_order_id"]
    attempts = events(directory, "query")
    assert {item["body"]["client_order_id"] for item in attempts} == {sent}
    assert [item["body"]["result"]["status"] for item in attempts] == ["unknown", "new"]


def test_t18_duplicate_after_cancellation(tmp_path):
    """T18 终态后再投递相同成交不会多记费用。"""
    directory = case(tmp_path, "duplicate", fault="duplicate")
    reports = events(directory, "report")
    assert (
        reports[-1]["body"]["duplicate"]
        and reports[-1]["body"]["fills"][0]["fill_id"] == "F2"
    )
    state = data(directory / "state.json")
    assert state["orders"][0]["status"] == "canceled" and len(state["fills"]) == 2
    assert state["collateral"] == "999.67" and state["fees"]["USDT"] == "0.3"


@pytest.mark.parametrize(
    ("fault", "field"),
    [
        ("missing-fill", "fills"),
        ("protection-gap", "protection"),
        ("funding-sign", "funding.B1"),
    ],
)
def test_t20_independent_reconciliation_can_fail(tmp_path, fault, field):
    """T20 T34 T37 保持原始模拟证据并独立阻断。"""
    directory = case(tmp_path, fault, fault=fault)
    summary = data(directory / "summary.json")
    assert summary["send_calls"] == 1 and summary["reconciliation_status"] == "mismatch"
    assert summary["equity"] is None and summary["locks"]
    assert field in {diff["field"] for diff in summary["differences"]}
    assert not data(directory / "backtest.json")["metrics"]["fully_reconciled"]
    if fault == "missing-fill":
        assert len(data(directory / "external.json")["fills"]) == 1
        assert len(data(directory / "venue.json")["original_account"]["fills"]) == 2
    if fault == "funding-sign":
        assert summary["collateral"] == "999.73"
        assert any(item.get("delta") == "0.06" for item in summary["differences"])


def test_t16_t36_append_revision_never_changes_old_selection(tmp_path):
    """T01 T16 T36 旧时点仍读原版，修订之后另取新版。"""
    base = case(tmp_path, "unchanged")
    late = case(tmp_path, "revision", fault="revision")
    d1 = data(base / "rounds.json")[0]
    other = data(late / "rounds.json")[0]
    assert (
        d1["inputs"]["manifest"]["fingerprint"]
        == other["inputs"]["manifest"]["fingerprint"]
    )
    assert other["revision"]["as_known"][0]["close"] == "50000"
    assert other["revision"]["as_revised"][0]["close"] == "50001"
    engine = DataEngine(late / "market.sqlite3")
    args = ([PERP], "1h", "2026-01-01T06:00:00Z", "2026-01-01T07:00:00Z")
    assert not engine.get_bars(*args, "2026-01-01T07:00:03Z")
    assert engine.get_bars(*args, "2026-01-01T07:00:04Z")[0]["revision_seq"] == 1
    assert engine.get_bars(*args, "2026-01-01T07:00:30Z")[0]["revision_seq"] == 2


def test_m08_a5_t38_continuous_repeat_and_checkpoint_equivalent(tmp_path):
    """M08-A5 T16 T25 T38 独立重复、停止恢复和不覆盖结果。"""
    baseline = case(tmp_path, "baseline")
    repeat = case(tmp_path, "repeat")
    restart = case(tmp_path, "restart", stop_after_first_fill=True)
    assert not (restart / "summary.json").exists()
    assert (
        data(restart / "venue-checkpoint.json")["state"]["wallet"]["contracts"] == "4"
    )
    assert resume_run(restart) == restart
    expected = data(baseline / "economic.json")
    for folder in (repeat, restart):
        assert (
            data(folder / "manifest.json")["run_id"]
            != data(baseline / "manifest.json")["run_id"]
        )
        assert first_difference(expected, data(folder / "economic.json")) is None
    assert len(events(restart, "restart")) == 1
    assert data(restart / "summary.json")["send_calls"] == 1
    with pytest.raises(ValueError, match="检查点"):
        resume_run(restart)
    with pytest.raises(FileExistsError):
        run_replay(output=baseline)


def test_t38_t24_refuse_changed_source_or_database(tmp_path):
    """T24 T38 不信任改过的输入或落盘事实，失败不消费检查点。"""
    path = tmp_path / "custom.json"
    path.write_bytes(CHAPTER_PATH.read_bytes())
    directory = case(tmp_path, "paused", scenario=path, stop_after_first_fill=True)
    path.write_bytes(CHAPTER_PATH.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="原文件"):
        resume_run(directory)
    path.write_bytes(CHAPTER_PATH.read_bytes())
    with (directory / "trading.sqlite3").open("ab") as stream:
        stream.write(b"tamper")
    with pytest.raises(ValueError, match="数据库"):
        resume_run(directory)
    assert not (directory / "resume.json").exists()


def test_t17_t24_shadow_paper_and_explicit_venue_rejection(tmp_path):
    """T17 T24 只读、纸面和已发拒单分别保留。"""
    shadow = case(tmp_path, "shadow", mode="shadow")
    paper = case(tmp_path, "paper", mode="paper")
    refused = case(tmp_path, "refused", fault="venue-reject")
    assert data(shadow / "summary.json")["send_calls"] == 0
    assert all(
        row["plan"]["target"] is not None and row["submission"] is None
        for row in data(shadow / "rounds.json")
    )
    assert data(paper / "summary.json")["fill_count"] == 2
    rejected = data(refused / "state.json")
    assert (
        all(item["status"] == "rejected" for item in rejected["orders"])
        and not rejected["fills"]
    )
    assert len({item["client_order_id"] for item in rejected["orders"]}) == 2
    with pytest.raises(ValueError):
        case(tmp_path, "forbidden", mode="demo")
    assert not (tmp_path / "forbidden").exists()


def test_t36_same_timestamp_reliable_or_ambiguous(tmp_path):
    """T36 成交和结算由有据可依的输入顺序决定。"""
    raw = deepcopy(data(CHAPTER_PATH))
    raw["events"][-1]["at"] = raw["events"][1]["at"]
    path = tmp_path / "same.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(AmbiguousEvents):
        case(tmp_path, "ambiguous", scenario=path)
    for index, expected in ((1, "-0.02"), (3, "-0.03")):
        raw["events"][1]["sequence"] = 2
        raw["events"][-1]["sequence"] = index
        path.write_text(json.dumps(raw), encoding="utf-8")
        actual = case(tmp_path, f"ordered-{index}", scenario=path)
        summary = data(actual / "summary.json")
        assert (
            summary["reconciliation_status"] == "matched"
            and summary["funding"] == expected
        )


def test_t35_multihour_cash_spot_and_perpetual_protection(tmp_path):
    """T35 T16 多小时逐档买入、现货清仓、开空、保护触发与缺失观点。"""
    directory = case(tmp_path, "multi", scenario=ROOT / "examples" / "multi_hour.json")
    summary = data(directory / "summary.json")
    assert [r["outcome"] for r in data(directory / "rounds.json")] == [
        "SENT",
        "SENT",
        "SENT",
        "HOLD",
        "NO_NEW_DECISION",
    ]
    assert summary["send_calls"] == 3 and summary["fill_count"] == 5
    assert summary["btc"] == summary["contracts"] == "0" and summary["protection"] == []
    assert summary["cash"] == "1002.001604" and summary["collateral"] == "996.66577"
    assert (
        summary["equity"] == "1998.667374"
        and summary["reconciliation_status"] == "matched"
    )
    assert data(directory / "rounds.json")[1]["review"]["action"] == "reduce_only"
    assert events(directory, "protection_fill")[0]["body"]["fill"]["side"] == "buy"


def test_t38_multihour_resume_orders_and_depth(tmp_path):
    """T38 M08-A5 五小时回放中途暂停核账，恢复后可独立审批未来新小时。"""
    path = ROOT / "examples" / "multi_hour.json"
    continuous = case(tmp_path, "continuous", scenario=path)
    resumed = case(tmp_path, "resumed", scenario=path, stop_after_first_fill=True)
    paused = data(resumed / "pause.json")
    frozen = data(resumed / "venue-checkpoint.json")["state"]
    assert paused["checkpoint_reconciliation_status"] == "matched"
    assert len(frozen["wallet"]["fills"]) == 1 and frozen["wallet"]["btc"] == "0.002"
    assert frozen["book"]["remaining"]["BTC-USDT/S1"]["asks"] == [
        ["49998", "0"],
        ["50000", "0.005"],
    ]
    resume_run(resumed)
    assert data(continuous / "fills.json") == data(resumed / "fills.json")
    assert data(continuous / "costs.json") == data(resumed / "costs.json")
    assert (
        data(continuous / "venue.json")["remaining"]
        == data(resumed / "venue.json")["remaining"]
    )
    assert (
        first_difference(
            data(continuous / "economic.json"), data(resumed / "economic.json")
        )
        is None
    )
    assert data(resumed / "summary.json")["send_calls"] == 3


def test_t38_locks_and_paper_remain_restricted(tmp_path):
    """T20 T24 T38 未知订单锁不因检查点消失，纸面账户禁止自动续发新委托。"""
    path = ROOT / "examples" / "multi_hour.json"
    for name, options in (
        ("unknown", {"fault": "timeout"}),
        ("paper", {"mode": "paper"}),
    ):
        directory = case(
            tmp_path, name, scenario=path, stop_after_first_fill=True, **options
        )
        resume_run(directory)
        summary = data(directory / "summary.json")
        assert summary["send_calls"] == 1
        assert summary["btc"] == "0.004" and summary["fill_count"] == 2
        if name == "unknown":
            assert "unknown_order" in {lock["reason"] for lock in summary["locks"]}
        else:
            assert (
                "restart.recovery_required"
                in data(directory / "rounds.json")[1]["reasons"]
            )


def test_t38_venue_cursor_and_depth_are_independently_checked(tmp_path):
    """T38 修改日程位置或剩余深度，即使重算本地文件摘要也不能复用。"""
    path = ROOT / "examples" / "multi_hour.json"
    output = case(tmp_path, "checkpoint", scenario=path, stop_after_first_fill=True)
    seal = output / "pause.json"
    checkpoint = output / "venue-checkpoint.json"
    saved = data(seal)
    state = data(checkpoint)

    def save_pause(fields):
        payload = {k: v for k, v in fields.items() if k != "fingerprint"}
        seal.write_text(
            json.dumps({**payload, "fingerprint": fingerprint(payload)}),
            encoding="utf8",
        )

    save_pause({**saved, "next_step": saved["next_step"] + 1})
    with pytest.raises(ValueError, match="日程"):
        resume_run(output)
    state["state"]["book"]["remaining"]["BTC-USDT/S1"]["asks"][0][1] = "0.002"
    state["sha256"] = fingerprint(state["state"])
    checkpoint.write_text(json.dumps(state), encoding="utf8")
    saved["files"]["venue-checkpoint.json"] = file_hash(checkpoint)
    save_pause(saved)
    with pytest.raises(ValueError, match="盘口"):
        resume_run(output)
    assert not (output / "resume.json").exists()
    (output / ".trading.sqlite3.dispatch.guard").write_bytes(b"unexpected data")
    with pytest.raises(ValueError, match="互斥文件"):
        resume_run(output)


def test_t28_heartbeat_remains_current_or_reports_last_success(tmp_path):
    """T28 持仓不动仍然采集监督时点，失联时不生成虚假的新成功时间。"""
    healthy = case(tmp_path, "healthy")
    last = events(healthy, "heartbeat")[-1]
    assert last["body"]["heartbeat_at"] == data(healthy / "summary.json")["at"]
    outage = case(tmp_path, "lost", fault="heartbeat-loss")
    samples = [item["body"] for item in events(outage, "heartbeat")]
    success = [row["heartbeat_at"] for row in samples if row["heartbeat_ok"]]
    failed = [row["heartbeat_at"] for row in samples if not row["heartbeat_ok"]]
    assert success and failed and set(failed) == {success[-1]}
    assert not samples[-1]["heartbeat_ok"]


def test_t24_unknown_fields_and_commands_are_blocked(tmp_path, capsys):
    """T24 禁止不在白名单上的参数，改变运行身份不能产生交易。"""
    path = tmp_path / "bad.json"
    source = data(CHAPTER_PATH)
    source["execution"]["api_key"] = "fictional-sensitive-value"
    path.write_text(json.dumps(source), encoding="utf-8")
    target = tmp_path / "bad"
    assert main(["replay", "--scenario", str(path), "--output", str(target)]) == 2
    assert not target.exists()
    assert "fictional-sensitive-value" not in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["replay", "--mode", "live"])
    assert (
        main(
            ["study", "--source", "//host.invalid/share/x.csv", "--output", str(target)]
        )
        == 2
    )
    assert "本机路径" in capsys.readouterr().err
    assert not target.exists()
