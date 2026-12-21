"""附录 E。手算截面相关性、换手和多样性，刻意区分几种容易混淆的定义。"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from chainofalpha.metrics import (
    daily_ic,
    diversity,
    score_factor,
    summarize_ic,
    turnover,
)


def panel(*rows):
    return pd.DataFrame(
        rows,
        index=pd.bdate_range("2020-01-01", periods=len(rows)),
        columns=list("ABCDEFGH")[: len(rows[0])],
        dtype=float,
    )


def test_daily_ic_ranking_follows_pairwise_deletion():
    signals = panel([1, 2, 3, 4], [1, 2, 2, np.nan], [1, 2, 3, 4])
    returns = panel([1, 10, 100, np.nan], [1, 2, 3, 1.5], [3, np.nan, 2, 1])
    daily = daily_ic(signals, returns)
    # 第一天收益离均差为 -36、-27、63。第二天信号并列，用 1、2.5、2.5。
    assert daily["ic"].iloc[0] == pytest.approx(
        99 / math.sqrt(2 * (36**2 + 27**2 + 63**2))
    )
    assert list(daily["rank_ic"]) == pytest.approx([1, math.sqrt(3) / 2, -1])


def test_ic_mean_ratio_and_score_do_not_annualize():
    signals = panel([1, 2, 3], [1, 2, 3], [1, 2, 3], [1, 2, 3])
    returns = panel([1, 3, 2], [2, 4, 6], [3, 3, 3], [1, 2, np.nan])
    daily = daily_ic(signals, returns)
    assert daily[["ic", "rank_ic"]].iloc[2:].isna().all().all()
    stats = summarize_ic(daily)
    score = score_factor(signals, returns, [])
    for key, expected in {
        "ic": 0.75,
        "rank_ic": 0.75,
        "icir": 3 / math.sqrt(2),
        "rank_icir": 3 / math.sqrt(2),
    }.items():
        assert stats[key] == pytest.approx(expected)
        assert score[key] == pytest.approx(expected)
    assert score["valid_days"] == 2
    assert score["turnover"] == pytest.approx(0)
    assert score["diversity"] == pytest.approx(1)


def test_constant_or_insufficient_information_is_undefined():
    flat = panel([1, 1, 1], [1, 1, 1])
    signal = panel([1, 2, 3], [1, 2, 3])
    assert daily_ic(flat, signal)[["ic", "rank_ic"]].isna().all().all()
    assert math.isnan(summarize_ic(daily_ic(signal, signal))["rank_icir"])
    assert math.isnan(summarize_ic(daily_ic(signal.iloc[:1], signal.iloc[:1]))["icir"])
    assert math.isnan(turnover(signal.iloc[:1]))
    assert math.isnan(diversity(signal, [flat]))


def test_symmetric_difference_not_half_turnover():
    # 取前两名，依次为 AB、BC、AD、AD。换手为 1、2、0。
    scores = panel([4, 3, 2, 1], [1, 4, 3, 2], [3, 1, 2, 4], [4, 2, 1, 3])
    assert turnover(scores, 0.5) == pytest.approx(1.0)
    tied = panel([1, 1, 1], [4, 2, 1])
    assert turnover(tied[["C", "B", "A"]]) == pytest.approx(0)
    # 缺测日断开序列，不能把它的前后两天硬接起来。
    gap = panel([1, 3, 2], [np.nan] * 3, [3, 2, 1], [3, 2, 1])
    assert turnover(gap) == pytest.approx(0)


def test_diversity_top_absolute_average_over_time():
    signal = panel([1, 2, 3], [1, 2, 3])
    inverted = -signal
    mixed = panel([1, 2, 3], [3, 2, 1])
    partial = panel([1, 3, 2], [1, 3, 2])
    assert diversity(signal, []) == pytest.approx(1)
    assert diversity(signal, [inverted]) == pytest.approx(0)
    # 先跨日均值，再取绝对值。若先取绝对值，mixed 会被错判成完全重复。
    assert diversity(signal, [mixed]) == pytest.approx(1)
    assert diversity(
        signal, iter([mixed, partial, inverted]), top_k=2
    ) == pytest.approx(0.25)
    assert diversity(signal, [partial], top_k=2) == pytest.approx(0.5)


def test_extreme_scale_alignment_and_constant_nonzero_ic():
    large = panel([-1e300, 0, 1e300])
    tiny = panel([-1e-300, 0, 1e-300])
    assert daily_ic(large, tiny)["ic"].iloc[0] == pytest.approx(1)
    with pytest.raises(ValueError):
        daily_ic(large, tiny[["B", "C", "A"]])
    constant = pd.DataFrame({"ic": [0.1] * 3, "rank_ic": [0.2] * 3})
    result = summarize_ic(constant)
    assert math.isnan(result["icir"]) and math.isnan(result["rank_icir"])
