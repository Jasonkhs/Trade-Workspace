"""T25、T38 同一历史输入有无断点对照。演练不赋予账户恢复或解冻权限。"""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from v5.replay.runner import resume_run, run_replay
from v5.trading import Rejection, TradingEngine

SCENARIO = Path(__file__).resolve().parents[1] / "examples" / "multi_hour.json"


def read(directory, name):
    return json.loads((directory / name).read_bytes())


def test_t38_m06_a5_verified_replay_only_new_hour(tmp_path):
    plain = run_replay(SCENARIO, output=tmp_path / "plain")
    paused = run_replay(
        SCENARIO, output=tmp_path / "paused", stop_after_first_fill=True
    )
    resume_run(paused)
    assert read(plain, "economic.json") == read(paused, "economic.json")
    assert read(plain, "costs.json") == read(paused, "costs.json")
    assert read(paused, "summary.json")["send_calls"] == 3
    trace = read(paused, "audit.json")
    registered = [
        a["payload"]["client_order_id"] for a in trace if a["kind"] == "registered"
    ]
    assert len(registered) == len(set(registered)) == 3
    checks = [
        a["payload"]
        for a in trace
        if a["kind"] in ("checkpoint_verified", "checkpoint_continuation")
    ]
    assert [a["status"] for a in checks] == ["pending", "replay_only"]
    assert checks[0]["prior_reconciliation"] == checks[1]["reconciliation_id"]


def test_t25_t38_restart_preserves_existing_locks(tmp_path):
    paused = run_replay(
        SCENARIO,
        output=tmp_path / "paused",
        fault="timeout",
        stop_after_first_fill=True,
    )
    resume_run(paused)
    summary = read(paused, "summary.json")
    assert summary["send_calls"] == 1 and summary["locks"]
    assert summary["fill_count"] >= 1
    assert any(
        a["kind"] == "checkpoint_verified"
        and "persistent_freeze" in a["payload"]["reasons"]
        for a in read(paused, "audit.json")
    )


def test_t38_rehashed_pause_with_wrong_reconciliation_cannot_continue(tmp_path):
    paused = run_replay(
        SCENARIO, output=tmp_path / "paused", stop_after_first_fill=True
    )
    original = read(paused, "pause.json")
    original.pop("fingerprint")
    original["checkpoint_reconciliation_id"] = "R-wrong"
    original["fingerprint"] = sha256(
        json.dumps(
            original, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    (paused / "pause.json").write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(Rejection, match="checkpoint.reconciliation"):
        resume_run(paused)
    assert not (paused / "summary.json").exists()


@pytest.mark.parametrize("mode", ["replay", "paper", "shadow"])
def test_t38_naked_restart_cannot_claim_replay_continuation(tmp_path, mode):
    opts = {"mode": mode, "account_id": "sim-A", "run_id": "isolated"}
    db = tmp_path / "trading.sqlite3"
    with TradingEngine(db, **opts) as first:
        first.initialize(
            cash="0",
            collateral="1000",
            leverage=5,
            multiplier="0.001",
            maintenance_rate="0.005",
        )
    with TradingEngine(db, **opts) as reopened:
        with pytest.raises(Rejection, match="checkpoint.scope"):
            reopened.resume_checkpoint()
        assert not any(a["kind"] == "checkpoint_continuation" for a in reopened.audit())
