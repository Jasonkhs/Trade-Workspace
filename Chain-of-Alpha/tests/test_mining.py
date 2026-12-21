"""双链行为的确定性用例。候选由测试函数返回，无需向外部发送请求。"""

from __future__ import annotations

from copy import deepcopy

import pandas as pd
import pytest

from chainofalpha.config import Config, load_config
from chainofalpha.metrics import diversity
from chainofalpha.mining import mine, rejection_reasons, select


def test_paper_defaults():
    cfg = Config()
    assert (cfg.train_start, cfg.train_end, cfg.valid_end, cfg.test_end) == (
        "2010-01-01",
        "2019-12-31",
        "2021-12-31",
        "2025-06-30",
    )
    assert (cfg.horizon, cfg.budget, cfg.top_k, cfg.max_steps) == (10, 1000, 100, 5)
    assert (
        cfg.min_rank_ic,
        cfg.min_rank_icir,
        cfg.max_turnover,
        cfg.min_diversity,
    ) == (0.015, 0.2, 1.5, 0.2)
    assert (cfg.top_fraction, cfg.open_cost, cfg.close_cost, cfg.annual_days) == (
        0.1,
        0.0003,
        0.001,
        252,
    )
    assert (cfg.rounds, cfg.early_stopping, cfg.temperature) == (2000, 200, 1.0)
    assert cfg.provider == "offline"


@pytest.mark.parametrize(
    "overrides",
    [
        {"horizon": 0},
        {"max_steps": -1},
        {"budget": True},
        {"runs": 0},
        {"top_k": 2.5},
        {"diversity_k": 0},
        {"test_end": "2019-05-01"},
        {"valid_end": "2020-02-31"},
        {"train_end": "2010-01-01"},
        {"top_fraction": 0},
        {"temperature": float("nan")},
        {"close_cost": -0.1},
        {"open_cost": 1},
        {"execution_lag": -1},
        {"max_turnover": 2.1},
        {"min_diversity": -0.01},
        {"strategy": "typo"},
        {"provider": "external"},
    ],
)
def test_bad_config(overrides):
    with pytest.raises(ValueError):
        Config(**overrides)


def test_config_does_not_silently_ignore_typos(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"horizoon": 3}', encoding="utf-8")
    with pytest.raises(ValueError, match="horizoon"):
        load_config(path)


def test_thresholds_are_inclusive_even_after_spearman_rounding():
    # 交换 4 名中的前两名，Spearman 恰好 0.8，即 D 恰好 0.2。
    # 1 - 0.8 的浮点结果比 0.2 略小，不能因此将因子拒收。
    original = pd.DataFrame([[1, 2, 3, 4]] * 3)
    swapped = pd.DataFrame([[2, 1, 3, 4]] * 3)
    boundary = {
        "rank_ic": 0.015,
        "rank_icir": 0.2,
        "turnover": 1.5,
        "diversity": diversity(original, [swapped]),
    }
    assert rejection_reasons(boundary, Config()) == []
    for key in boundary:
        bad = boundary.copy()
        bad[key] += 1e-8 if key == "turnover" else -1e-8
        assert rejection_reasons(bad, Config()) == [key]
        bad[key] = float("nan")
        assert rejection_reasons(bad, Config()) == [key]


def test_rank_ic_top_k_honors_rejections_and_tie_order():
    history = [
        {"id": i, "accepted": i != 1, "metrics": {"rank_ic": x}}
        for i, x in enumerate([0.05, 0.2, 0.1, 0.05, 0.04])
    ]
    assert [record["id"] for record in select(history, Config(top_k=2))] == [2, 0]


@pytest.fixture
def sample():
    dates = pd.bdate_range("2018-01-01", periods=8)
    close = pd.DataFrame(
        [[1, 2, 3, 4]] * 8, index=dates, columns=list("ABCD"), dtype=float
    )
    returns = close.copy()
    # 每隔一天交换第一、二名，日 RankIC 交替等于 1 和 0.8，波动非零。
    returns.iloc[::2] = [2, 1, 3, 4]
    return {"close": close, "open": close + 1, "volume": close * 100}, returns / 100


def run_proposals(sample, tmp_path, expressions, **settings):
    contexts = []

    def propose(context):
        index = len(contexts)
        contexts.append(deepcopy(context))
        return {
            "factor_name": f"candidate_{index}",
            "factor_expression": expressions[index],
            "description": "合成因子",
            "reason": "检验向下一轮传递的反馈",
        }

    cfg = Config(budget=len(expressions), **settings)
    fields, returns = sample
    result = mine(fields, returns, cfg, propose, tmp_path)
    assert len(result) == len(contexts) == cfg.budget
    return result, contexts


def test_optimization_uses_prior_scores_and_generation_sees_both_pools(
    sample, tmp_path
):
    expressions = ["Sub(0,$close)", "$close", "Mul($close,2)", "Div($open,$close)"]
    rows, contexts = run_proposals(sample, tmp_path, expressions, max_steps=2)
    assert [context["stage"] for context in contexts] == [
        "generation",
        "optimization",
        "optimization",
        "generation",
    ]
    assert [row["accepted"] for row in rows] == [False, True, False, False]
    assert rows[0]["metrics"]["rank_ic"] == pytest.approx(-0.9)
    assert rows[1]["metrics"]["rank_ic"] == pytest.approx(0.9)
    assert rows[2]["metrics"]["diversity"] == pytest.approx(0)
    assert rows[0]["seed_id"] == rows[1]["seed_id"] == rows[2]["seed_id"]
    assert rows[3]["seed_id"] != rows[0]["seed_id"]
    assert [item["step"] for item in contexts[2]["history"]] == [0, 1]
    assert contexts[1]["history"][0]["metrics"]["rank_ic"] == pytest.approx(-0.9)
    assert len(contexts[3]["effective"]) == 1
    assert len(contexts[3]["deprecated"]) == 2
    assert contexts[3]["history"] == []


def test_patience_releases_unproductive_chain_and_budget_cuts_next(sample, tmp_path):
    expressions = ["Sub(0,$close)", "Sub(1,$close)", "Sub(2,$close)", "$close", "$open"]
    rows, _ = run_proposals(sample, tmp_path, expressions, max_steps=5, patience=2)
    assert [row["step"] for row in rows] == [0, 1, 2, 0, 1]
    assert rows[3]["accepted"]


def test_optimization_ablation_keeps_one_valid_root(sample, tmp_path):
    expressions = ["$close", "Sub(0,$close)", "$open", "Mul($open,2)"]
    rows, contexts = run_proposals(
        sample, tmp_path, expressions, strategy="optimization", patience=1, max_steps=1
    )
    assert [context["stage"] for context in contexts] == ["generation"] + [
        "optimization"
    ] * 3
    assert len({row["seed_id"] for row in rows}) == 1
    assert [len(context["history"]) for context in contexts] == [0, 1, 2, 3]


def test_duplicate_invalid_and_nonfinite_results_each_consume_one_attempt(
    sample, tmp_path
):
    expressions = [
        "Add($close,1)",
        "Add( $close , 1.0 )",
        "Ref($close,-1)",
        "Sub($close,$close)",
        "__import__('os')",
    ]
    rows, contexts = run_proposals(sample, tmp_path, expressions, strategy="generation")
    assert [row["accepted"] for row in rows] == [True, False, False, False, False]
    assert all(row["rejected_by"] for row in rows[1:])
    assert all(context["stage"] == "generation" for context in contexts)
    assert all(row["step"] == 0 for row in rows)
