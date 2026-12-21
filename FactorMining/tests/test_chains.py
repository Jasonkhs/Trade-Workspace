"""假模型只提供提案与审查口径，父子身份和入库资格须由代码决定。"""

import json

import pytest

from src import chains
from src.state import State

LOOP = {
    "factors_per_round": 5,
    "max_windows": 3,
    "optimize_per_round": 2,
    "max_rewrites": 2,
}
PROMPTS = {"generate": "新假设", "optimize": "改写"}


def proposal(formula="Mean($close,W)", **changes):
    return {
        "name": "signal",
        "category": "反转",
        "logic": "价格暂时偏离近期水平后回归",
        "failure_regime": "持续趋势",
        "formula": formula,
        "fields": ["close"],
        "direction": "negative",
        "windows": [2, 4],
        **changes,
    }


class Researcher:
    def __init__(self, generated=(), **child_changes):
        self.requests = []
        self.generated = generated
        self.changes = child_changes

    def chat_json(self, prompt, payload):
        self.requests.append(payload)
        if payload["task"] == "generate":
            return {"factors": list(self.generated)}
        parent = payload["parent"]
        edits = {
            "parent_id": parent["id"],
            "change_reason": "使用中位数抑制异常波动",
            "formula": f"Med({parent['formula']},W)",
            **self.changes,
        }
        return {"factors": [proposal(**edits)]}


def plan(state, client, strategy="dual"):
    return chains.plan_round(
        state,
        LOOP,
        strategy,
        client,
        PROMPTS,
        ["close"],
        state.counters["round"] + 1,
        True,
    )


def audit(name="signal", **changes):
    return {
        "factor": name,
        "verdict": "keep",
        "code_audit": {"passed": True, "issues": []},
        "reasons": ["private-validation-marker"],
        **changes,
    }


def mark_improvable(record):
    record["engine_report"] = {
        "code_verdict": {"verdict": "improve", "reasons": ["训练期分层单调性不足"]},
        "train": {"rank_ic_mean": 0.04},
        "valid": {"rank_ic_mean": 0.987654},
    }
    chains.audit(record, audit(record["name"]), LOOP)
    assert record["result"] == "improve"


def test_cold_start_then_two_rewrites_with_training_only_context(tmp_path):
    state = State(tmp_path)
    generator = Researcher(
        proposal(f"{op}($close,W)") for op in ("Mean", "Max", "Min", "Delta", "Std")
    )
    roots = plan(state, generator)
    assert [r["num_factors"] for r in generator.requests] == [5]
    assert len({r["id"] for r in roots}) == 5
    assert len({r["name"] for r in roots}) == 5
    for root in roots:
        assert root["id"] == root["root_id"] and root["parent_id"] is None
        mark_improvable(root)
    state.chains.extend(roots)
    assert not chains.eligible_parents(state, LOOP)  # 本轮尚未提交
    state.counters["round"] = 1
    client = Researcher([proposal(f"{op}($close,W)") for op in ("Var", "Sum", "Mad")])
    second = plan(state, client)
    assert [r["num_factors"] for r in client.requests] == [3, 1, 1]
    assert [r["chain"] for r in second] == ["generate"] * 3 + ["optimize"] * 2
    assert len({row["parent_id"] for row in second[-2:]}) == 2
    for child, request in zip(second[-2:], client.requests[1:], strict=True):
        assert request["seed"]["id"] == child["root_id"] == child["parent_id"]
        assert request["parent"]["train"] == {"rank_ic_mean": 0.04}
        assert "valid" not in request["parent"]
        assert "0.987654" not in json.dumps(request)
        assert "private-validation-marker" not in json.dumps(request)
        assert child["direction"] == "negative" and child["version"] == 2
        assert child["change_reason"] and not child.get("result")

    control = Researcher()
    plan(state, control, strategy="generation")
    assert [(r["task"], r["num_factors"]) for r in control.requests] == [
        ("generate", 5)
    ]


def test_only_latest_branch_is_eligible_and_two_rewrites_end_a_lineage(tmp_path):
    state = State(tmp_path)
    (parent,) = plan(state, Researcher([proposal()]))
    seed_id = parent["id"]
    for version in (1, 2, 3):
        mark_improvable(parent)
        state.chains.append(parent)
        state.counters["round"] = version
        client = Researcher()
        children = plan(state, client)
        if version == 3:
            assert not children
            assert client.requests[0]["num_factors"] == 5
            assert parent["stop_reason"] == "rewrite_limit"
            break
        (child,) = children
        assert client.requests[0]["num_factors"] == 4
        request = client.requests[1]
        assert request["seed"]["id"] == seed_id
        assert [r["version"] for r in request["history"]] == list(range(1, version + 1))
        assert child["root_id"] == seed_id and child["parent_id"] == parent["id"]
        assert child["version"] == version + 1
        parent = child


@pytest.mark.parametrize(
    "changes",
    [
        {"parent_id": "unassigned"},
        {"direction": "positive"},
        {"formula": "Add(Mean($close,12),5)"},
        {"change_reason": " "},
    ],
)
def test_invalid_rewrite_cannot_resurrect_an_older_parent(tmp_path, changes):
    state = State(tmp_path)
    (parent,) = plan(state, Researcher([proposal()]))
    mark_improvable(parent)
    state.chains.append(parent)
    state.counters["round"] = 1
    (child,) = plan(state, Researcher(**changes))
    assert child["result"] == "drop@proposal"
    state.chains.append(child)
    state.counters["round"] = 2
    assert not chains.eligible_parents(state, LOOP)


def test_no_code_injection_or_undeclared_fields_and_no_duplicate_budget(tmp_path):
    client = Researcher(
        [
            proposal("Ref($close,1)", windows=[1, 2, 3]),
            proposal("Mul(Ref($close,W),-1)", direction="positive"),
            proposal(code="def compute(data, window): return data['close'].shift(-1)"),
            proposal("Mean($volume,W)", fields=["volume"]),
            proposal("Mean($close,W)", fields=["volume"]),
        ]
    )
    first, *invalid = plan(State(tmp_path), client)
    assert first["windows"] == [1]  # 固定公式只能计算一次
    assert all(r["result"] == "drop@proposal" for r in invalid)


PASS = {"factor": "signal", "verdict": "pass", "critical_issues": ["检查容量依赖"]}


@pytest.mark.parametrize(
    "gate,evaluator,result",
    [
        ("drop", audit(verdict="improve"), "drop@engine"),
        ("drop", audit(), "drop@engine"),
        ("improve", audit(), "improve"),
        ("keep", None, "drop@deepseek"),
        ("keep", audit("another"), "drop@deepseek"),
        ("keep", audit(code_audit={"passed": 1}), "drop@deepseek"),
        ("keep", audit(verdict="uncertain"), "drop@deepseek"),
        ("keep", audit(reasons=[]), "drop@deepseek"),
        ("keep", audit(verdict="improve"), "improve"),
    ],
)
def test_replaying_glm_pass_cannot_skip_engine_or_evaluator(gate, evaluator, result):
    record = {
        "name": "signal",
        "version": 1,
        "engine_report": {"code_verdict": {"verdict": gate, "reasons": []}},
        "evaluator_report": evaluator,
    }
    chains.review(record, {"reviews": [PASS]}, LOOP)
    assert record["result"] == result


@pytest.mark.parametrize(
    "reviews,expected",
    [
        ([], "pending"),
        ([PASS, PASS], "pending"),
        ([{**PASS, "factor": "another"}], "pending"),
        ([{**PASS, "verdict": "unknown"}], "pending"),
        ([{**PASS, "critical_issues": []}], "pending"),
        ([{**PASS, "verdict": "conditional", "required_changes": [" "]}], "pending"),
        ([{**PASS, "verdict": "reject"}], "drop@glm"),
        ([PASS], "accepted"),
    ],
)
def test_only_unique_well_formed_matching_risk_review_can_pass(reviews, expected):
    record = {
        "name": "signal",
        "engine_report": {"code_verdict": {"verdict": "keep", "reasons": []}},
        "evaluator_report": audit(),
    }
    chains.review(record, {"reviews": reviews}, LOOP)
    assert record["result"] == expected
