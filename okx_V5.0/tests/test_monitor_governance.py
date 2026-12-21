"""M09A1–A5。真实隔离回放、文件故障和独立模拟收件箱。"""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from shutil import copytree
import json

import pytest

from v5.monitor.audit import MonitorError, load_monitor
from v5.monitor.forms import write_forms
from v5.monitor.governance import (
    Observer,
    SimulatedInbox,
    evaluate_rollback,
    evaluate_retirement,
)
from v5.replay.runner import run_replay, resume_run

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(path.read_bytes())


def canonical(obj):
    return json.dumps(
        obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode()


def checksum(path):
    return sha256(path.read_bytes()).hexdigest()


def rewrite(directory, name, payload):
    target = directory / name
    target.write_bytes(payload if isinstance(payload, bytes) else canonical(payload))
    manifest = read(directory / "integrity.json")
    manifest["files"][name] = checksum(target)
    (directory / "integrity.json").write_bytes(canonical(manifest))


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    return run_replay(output=tmp_path_factory.mktemp("monitor") / "live")


def test_m09_a1_t37_source_chain_disconnected_history_and_forms(tmp_path, live):
    directory = copytree(live, tmp_path / "local")
    baseline = {p.name: checksum(p) for p in directory.iterdir() if p.is_file()}
    model = load_monitor(directory)
    assert model["summary"]["fill_count"] == 2
    assert [r["fill_id"] for r in model["fills"]] == ["F1", "F2"]
    assert model["health"]["status"] == "historical"
    assert all(
        s["event_count"] > 0 and s["fingerprint"] for s in model["sources"].values()
    )
    assert "source_file" not in model["manifest"] and "sources" not in model["manifest"]
    assert set(model["forms"]) == {"F04", "F05", "F06", "F08", "F09", "F10", "F11"}
    assert len(model["forms"]["F11"]["rows"]) == 11
    assert model["forms"]["F06"]["handover_confirmed"] is False
    assert model["forms"]["F06"]["status"] == "matched"
    links = model["forms"]["F10"]["rows"]
    assert not any(row["status"] == "different" for row in links)
    assert any(
        row["object"] == "FillEvent"
        and row["producer_record"]["value"]["fill_id"] == "F2"
        and row["producer_record"]["value"] == row["consumer_record"]["value"]
        for row in links
    )
    assert all(
        g["status"] not in ("passed", "admitted") for g in model["gates"].values()
    )
    assert (
        model["gates"]["G5"]["status"] == "not_authorized"
        and model["gates"]["G6"]["status"] == "closed"
    )
    original = write_forms(directory, model)
    assert read(original) == model["forms"]
    disconnected = load_monitor(
        directory, as_of="2026-01-01T08:00:24Z", connected=False
    )
    assert disconnected["health"]["historical"] is True
    assert (
        disconnected["health"]["last_success_at"] == model["health"]["last_success_at"]
    )
    assert disconnected["health"]["backup_proposal"] == "request_approved_backup"
    assert set(disconnected["health"]["reasons"]) >= {
        "heartbeat_expired",
        "disconnected",
    }
    assert disconnected["fills"] == model["fills"]
    assert all(
        row["status"] == "disconnected" for row in disconnected["sources"].values()
    )
    assert write_forms(directory, disconnected) == original
    assert {name: checksum(directory / name) for name in baseline} == baseline
    with pytest.raises(MonitorError):
        load_monitor(directory, as_of="2026-01-01T08:00:13Z")


@pytest.mark.parametrize(
    "fault",
    [
        "mixed",
        "event",
        "sequence",
        "input",
        "fake_authority",
        "fake_zero",
        "ledger",
        "clock",
        "file_missing",
        "file_hash",
        "false_success",
        "source",
        "json",
        "traversal",
    ],
)
def test_m09_a1_t24_t37_tampered_or_mixed_files_never_displayed(live, tmp_path, fault):
    d = copytree(live, tmp_path / "copy")
    if fault == "mixed":
        other = run_replay(output=tmp_path / "other")
        rewrite(d, "external.json", read(other / "external.json"))
    elif fault in ("event", "sequence", "clock", "source"):
        lines = (d / "events.jsonl").read_bytes().splitlines()
        event = json.loads(lines[3])
        if fault == "event":
            event["body"]["status"] = "fake"
        elif fault == "sequence":
            event["event_id"] = "R000001"
        elif fault == "source":
            event["source"] = "M09"
        else:
            event["at"] = "2025-01-01T07:00:00Z"
        lines[3] = canonical(event)
        rewrite(d, "events.jsonl", b"\n".join(lines))
    elif fault in ("fake_authority", "fake_zero", "false_success"):
        obj = read(d / "summary.json")
        if fault == "fake_authority":
            obj["account_authorized"] = True
        elif fault == "fake_zero":
            obj["send_calls"] = True
        else:
            obj["equity"] = "5000"
        rewrite(d, "summary.json", obj)
    elif fault == "ledger":
        obj = read(d / "ledger.json")
        obj[0]["amount"] = "200"
        rewrite(d, "ledger.json", obj)
    elif fault == "input":
        obj = read(d / "manifest.json")
        obj["limits"]["portfolio_budget"] = "9999"
        rewrite(d, "manifest.json", obj)
    elif fault == "file_missing":
        (d / "fills.json").rename(d / "unrelated.json")
    elif fault == "file_hash":
        (d / "market.sqlite3").write_bytes(b"changed")
    elif fault == "json":
        rewrite(d, "fills.json", b'{"foo":0,"foo":1}')
    else:
        obj = read(d / "integrity.json")
        obj["files"]["../foreign.json"] = "0" * 64
        (d / "integrity.json").write_bytes(canonical(obj))
    with pytest.raises(MonitorError):
        load_monitor(d)


def test_m09_a1_t37_offline_history_dedup_conflict_and_bad_source(live):
    model = load_monitor(live)
    observer = Observer(model["summary"])
    first = read_event = next(
        json.loads(s) for s in (live / "events.jsonl").read_bytes().splitlines()
    )
    assert observer.observe(first)["status"] == "accepted"
    assert observer.observe(read_event)["status"] == "duplicate"
    conflict = deepcopy(first)
    conflict.pop("fingerprint")
    conflict["body"]["mode"] = "paper"
    assert observer.observe(conflict)["status"] == "quarantined"
    assert observer.observe({**conflict, "source": None})["status"] == "quarantined"
    assert (
        observer.observe({**conflict, "account_id": "sim-B"})["status"] == "quarantined"
    )
    assert len(observer.records) == 5


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("heartbeat-loss", "heartbeat_lost"),
        ("clock-drift", "clock_drift"),
        ("protection-gap", "protection_gap"),
        ("missing-fill", "reconciliation_mismatch"),
        ("timeout", "unknown_order"),
        ("funding-sign", "reconciliation_mismatch"),
    ],
)
def test_m09_a2_m09_a3_t20_t23_t37_real_faults_need_manual_review(
    tmp_path, fault, reason
):
    local = run_replay(output=tmp_path / fault, fault=fault)
    data = load_monitor(local)
    health = data["health"]
    assert health["status"] == "blocked" and reason in health["reasons"]
    assert health["execution_authorized"] is False
    if fault in ("heartbeat-loss", "clock-drift"):
        assert health["backup_proposal"] == "request_approved_backup"
        assert data["summary"]["send_calls"] == 0
    if fault in ("missing-fill", "funding-sign"):
        rows = data["forms"]["F10"]["rows"]
        assert any(row["status"] == "different" and row["difference"] for row in rows)
        assert data["summary"]["equity"] is None
    assert all(
        item["manual_required"] and not item["approved"]
        for item in data["forms"]["F08"]["rows"]
    )


def test_m09_a2_t23_t24_redact_before_export_and_independent_inbox(live, tmp_path):
    d = copytree(live, tmp_path / "fixture")
    marker = "fictional-value-991"
    source = read(d / "summary.json")
    source["api_key"] = marker
    source["debug"] = {"password": marker}
    source["reason"] = "Bearer " + marker
    rewrite(d, "summary.json", source)
    model = load_monitor(d)
    assert marker not in json.dumps(model, ensure_ascii=False)
    assert marker.encode() not in write_forms(d, model).read_bytes()
    inbox = SimulatedInbox()
    one = "2026-01-01T08:00:14Z"
    two = "2026-01-01T08:00:15Z"
    first = inbox.notify(source, "clock_drift", one, severity="warning")
    duplicate = inbox.notify(source, "clock_drift", two, severity="warning")
    assert (
        first["notification_id"] == duplicate["notification_id"]
        and duplicate["count"] == 2
    )
    inbox.notify(source, "clock_drift", two)
    inbox.notify({**source, "account_id": "sim-B"}, "clock_drift", two)
    inbox.notify(source, "unknown_order", two)
    outage = inbox.notify(source, "heartbeat_lost", two, sent=False)
    assert outage["proposal"] == "request_approved_backup" and inbox.channel_failed
    assert len(inbox.alerts) == 5 and len(inbox.records) == 6
    with pytest.raises(MonitorError):
        inbox.acknowledge(first["notification_id"], two)
    with pytest.raises(MonitorError):
        inbox.deliver(outage["notification_id"], two)
    inbox.deliver(first["notification_id"], two)
    seen = inbox.acknowledge(first["notification_id"], two)
    assert (
        seen["resolved_at"] is None
        and seen["sent_at"] == one
        and seen["delivered_at"] == two
    )
    assert marker not in str(inbox.records) and marker not in str(inbox.alerts)


def test_m09_a3_t22_audit_unavailable_and_untrusted_model(live, tmp_path, monkeypatch):
    d = copytree(live, tmp_path / "test")
    model = load_monitor(d)
    forged = deepcopy(model)
    forged["forms"]["F05"]["approved"] = True
    with pytest.raises(MonitorError, match="forms.binding"):
        write_forms(d, forged)
    assert not (d / "monitor").exists()
    from v5.monitor import forms

    def full(*_):
        raise OSError("simulated disk full")

    with monkeypatch.context() as scoped:
        scoped.setattr(forms.os, "fsync", full)
        with pytest.raises(MonitorError, match="forms.audit_unavailable"):
            write_forms(d, model)
    path = d / "monitor" / "forms.json"
    path.write_text("existing", encoding="utf-8")
    with pytest.raises(MonitorError, match="forms.conflict"):
        write_forms(d, model)
    assert path.read_text() == "existing"


def test_m09_a5_t25_t26_t38_checkpoint_and_late_fills_preserved(tmp_path):
    scenario = ROOT / "examples" / "multi_hour.json"
    plain = load_monitor(run_replay(scenario, output=tmp_path / "plain"))
    paused = run_replay(
        scenario, output=tmp_path / "paused", stop_after_first_fill=True
    )
    resume_run(paused)
    after = load_monitor(paused)
    assert (
        plain["evidence"]["economic_fingerprint"]
        == after["evidence"]["economic_fingerprint"]
    )
    assert plain["summary"]["last_event_hash"] != after["summary"]["last_event_hash"]
    assert plain["costs"] == after["costs"]
    for key in (
        "fills",
        "fees",
        "funding_bills",
        "protection",
        "open_orders",
        "funding",
        "transfers",
    ):
        assert (
            plain["forms"]["F06"]["local"][key] == after["forms"]["F06"]["local"][key]
        )
    assert plain["forms"]["F06"]["amounts"] == after["forms"]["F06"]["amounts"]
    assert after["forms"]["F09"]["restarts"] == 1
    seq = [e["kind"] for e in after["events"]]
    assert seq[seq.index("pause") + 1] == "restart"
    state = after["state"]
    original = {
        **after["summary"],
        "fills": state["fills"][:1],
        "entries": state["entries"][:2],
        "funding_bills": [],
        "protection": [{"order_id": "P1"}],
        "locks": [{"incident_id": "LOCK1"}],
    }
    rebuilt = {
        **original,
        **state,
        "protection_change_verified": True,
        "orders_verified": True,
        "fees_verified": True,
        "single_writer": True,
        "audit_writable": True,
        "protection_verified": True,
        "handover_confirmed": True,
    }
    lost = evaluate_rollback(original, rebuilt)
    assert (
        "rollback.lost_locks" in lost["reasons"]
        and lost["late_fills"] == state["fills"][1:]
    )
    held = evaluate_rollback(original, {**rebuilt, "locks": original["locks"]})
    assert held["status"] == "blocked" and held["preserved_locks"] == original["locks"]
    assert not held["unlock"] and not held["execution_authorized"]
    retired = evaluate_retirement(
        {
            **rebuilt,
            "disabled": True,
            "unsettled_fees": "0.1",
            "unsettled_funding": "0",
            "open_orders": [{"order_id": "O2"}],
            "protection": original["protection"],
        }
    )
    assert retired["status"] == "blocked"
    assert set(retired["reasons"]) >= {
        "retirement.open_orders",
        "retirement.protection",
        "retirement.unsettled_fees",
    }


@pytest.mark.parametrize("case", ["forged_ledger", "forged_account", "forged_approval"])
def test_m09_a1_t37_t38_crosscheck_rehashed_files_against_independent_evidence(
    live, tmp_path, case
):
    d = copytree(live, tmp_path / "copy")
    if case == "forged_account":
        original = read(d / "external.json")
        original["fills"][0]["fee_amount"] = "0.00"
        rewrite(d, "external.json", original)
    elif case == "forged_ledger":
        state = read(d / "state.json")
        state["entries"][0]["amount"] = "50"
        rewrite(d, "state.json", state)
        rewrite(d, "ledger.json", state["entries"])
    else:
        chain = read(d / "audit.json")
        decision = next(a for a in chain if a["kind"] == "risk_decision")
        decision["payload"]["decision"]["action"] = "halt"
        prior = ""
        for record in chain:
            record["previous_hash"] = prior
            prior = sha256(
                canonical(
                    [
                        prior,
                        record["run_id"],
                        record["kind"],
                        record["at"],
                        record["payload"],
                    ]
                )
            ).hexdigest()
            record["fingerprint"] = prior
        rewrite(d, "audit.json", chain)
    with pytest.raises(MonitorError, match="audit"):
        load_monitor(d)
