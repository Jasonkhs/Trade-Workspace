"""M03 试验、审查、冻结与一次性终审只用合成证据。"""

import pytest

from v5.data import PERP, SPOT
from v5.strategy import ResearchRegistry

PROTOCOL = {
    "hypothesis": "synthetic",
    "failure_condition": "underperformance",
    "frequency": "1h",
    "costs": "synthetic-fees",
    "benchmark": "cash",
    "source_scope": "synthetic",
    "stop_rule": "budget",
    "version": "v1",
    "budget": 8,
}
REVIEWS = {
    key: {
        "evidence": f"test-reference:{key}",
        "simulated": False,
        "verdict": "accepted",
    }
    for key in ("GPT", "DeepSeek", "GLM")
}
SEQUENCE = [
    {
        "available_at": "2026-01-01T07:00:07Z",
        "instrument_ids": [SPOT, PERP],
        "input_hash": "synthetic-input",
        "direction": [1, 0],
    }
]


def test_m03_a5_t06_review_and_relabel(tmp_path):
    """M03-A5 T06 缺审、模拟、条件通过和硬淘汰换名均无资格。"""
    registry = ResearchRegistry(tmp_path / "shared.db")
    registry.register_protocol("study", PROTOCOL)

    def trial(version, **changes):
        opts = {
            "candidate": f"name-{version}",
            "version": version,
            "formula": version,
            "reviews": REVIEWS,
            "direction": 1,
            "evidence": "numbers",
        }
        return registry.record_trial("study", **{**opts, **changes})

    assert trial("a", reviews={"GPT": REVIEWS["GPT"]})["verdict"] == "conditional"
    assert trial("b", simulation=True)["verdict"] == "conditional"
    assert (
        trial(
            "c",
            reviews={**REVIEWS, "GLM": {**REVIEWS["GLM"], "verdict": "conditional"}},
        )["verdict"]
        == "conditional"
    )
    assert trial("d", formula="x + y", hard_drop=True)["verdict"] == "drop"
    renamed = trial("renamed", formula="x+y")
    assert "DROPPED_FORMULA_RENAMED" in renamed["reasons"]
    assert trial("bad-parent", parent="d")["verdict"] == "drop"
    assert trial("pass")["verdict"] == "accepted"
    assert trial("change-sign", formula="pass", direction=-1)["verdict"] == "drop"
    assert "TRIAL_BUDGET_EXHAUSTED" in trial("extra")["reasons"]
    assert len(registry.trials("study")) == 9
    with pytest.raises(ValueError, match="PROTOCOL_CHANGED"):
        registry.register_protocol("study", {**PROTOCOL, "budget": 999})


def test_m03_a5_t10_t30_frozen_conflict_product_order_and_reuse(tmp_path):
    """M03-A5 T10 T30 不读取真实终审数据，改变目录仍由同一中央索引阻断。"""
    path = tmp_path / "shared" / "registry.db"
    registry = ResearchRegistry(path)
    digest = registry.freeze_signals("frozen", [SPOT, PERP], SEQUENCE, {"version": "a"})
    assert (
        registry.export_frozen_signals("frozen", expected_hash=digest)["sequence"]
        == SEQUENCE
    )
    with pytest.raises(ValueError, match="FROZEN_CHANGED"):
        registry.freeze_signals("frozen", [SPOT, PERP], SEQUENCE, {"version": "b"})
    with pytest.raises(ValueError, match="顺序"):
        registry.export_frozen_signals("frozen", ids=[PERP, SPOT])
    assert len(registry.history()["conflicts"]) == 1
    request = {
        "run_id": str(tmp_path / "first" / "run"),
        "dataset": "synthetic:demo",
        "product": SPOT,
        "start": "2026-02-01T00:00:00.000000Z",
        "end": "2026-02-03T00:00:00.000000Z",
        "phase": "final",
        "frozen_run": "frozen",
        "frozen_hash": digest,
        "reviewer": "independent",
        "developer": "other",
    }

    def attempt(**updates):
        args = {**request, **updates}
        return ResearchRegistry(path).reserve_sample(
            **args, authorization={**args, "approved": True}
        )

    with pytest.raises(PermissionError, match="INDEPENDENT"):
        attempt(reviewer="other")
    with pytest.raises(PermissionError, match="FROZEN_CHANGED"):
        attempt(frozen_hash="tamper")
    with pytest.raises(PermissionError, match="REAL_FINAL_DISABLED"):
        attempt(dataset="archive:example")
    assert attempt()["status"] == "seen"
    with pytest.raises(PermissionError, match="ALREADY_SEEN"):
        attempt(
            run_id=str(tmp_path / "second" / "run"),
            start="2026-02-02T00:00:00.000000Z",
            dataset="synthetic:renamed",
        )
    assert [r["status"] for r in registry.history()["access"]] == [
        "blocked",
        "blocked",
        "blocked",
        "seen",
        "blocked",
    ]


def test_t10_development_overlap_and_lost_receipt(tmp_path):
    registry = ResearchRegistry(tmp_path / "reg.db")
    source = {
        "dataset": "synthetic:market",
        "product": SPOT,
        "start": "2026-02-01T00:00:00Z",
        "end": "2026-02-03T00:00:00Z",
    }
    registry.reserve_sample("study", phase="development", **source)
    with pytest.raises(PermissionError, match="ALREADY_SEEN"):
        registry.reserve_sample("final-copy", phase="final", **source)
    # 即使独立复核者在预约后崩溃，也保留已见登记。
    assert registry.history()["access"][0]["status"] == "seen"
