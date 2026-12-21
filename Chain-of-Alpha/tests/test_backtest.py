"""用独立现金流和持股数验证交易、费用和附录 E 的公式 17—19。"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from chainofalpha.backtest import backtest, return_metrics
from chainofalpha.config import Config


def panel(*rows):
    return pd.DataFrame(
        rows,
        index=pd.bdate_range("2023-01-02", periods=len(rows)),
        columns=list("ABCDEFGH")[: len(rows[0])],
        dtype=float,
    )


def check_membership_changes(daily, weights, horizon):
    """从实际持仓权重复核进出数，防止只修改账本统计而没有实际交易。"""
    names = weights > 0
    previous = names.shift(1, fill_value=False)
    added = (names & ~previous).sum(axis=1)
    removed = (~names & previous).sum(axis=1)
    assert list(added) == list(daily["added"])
    assert list(removed) == list(daily["removed"])
    assert list(names.sum(axis=1)) == list(daily["held"])
    started = False
    for day, record in daily.iterrows():
        k = int(record["k"])
        if k == 0:
            assert added[day] == 0
            assert removed[day] == record["cash_exit"]
            continue
        cap = max(1, k // horizon) if started else k
        assert record["limit"] == cap
        assert added[day] <= cap and removed[day] <= cap
        started = started or bool(names.loc[day].any())
    return ["".join(day.index[day]) for _, day in names.iterrows()]


@pytest.mark.parametrize(
    "initial_width,horizon,expected",
    [
        (2, 4, ["A", "AH", "AGH", "AFGH", "EFGH"]),
        (4, 2, ["AB", "ABGH", "EFGH", "EFGH", "EFGH"]),
        (6, 2, ["ABC", "BCGH", "EFGH", "EFGH", "EFGH"]),
    ],
)
def test_growing_k_fills_open_slots_before_discretionary_swaps(
    initial_width, horizon, expected
):
    # 股票池扩容且名次彻底反转。先用买入额度填空位，仅用剩余额度替换旧股。
    cfg = Config(top_fraction=0.5, horizon=horizon, open_cost=0, close_cost=0)
    scores = panel(range(8, 0, -1), *([range(1, 9)] * 5))
    universe = scores.notna()
    universe.iloc[0, initial_width:] = False
    daily, weights = backtest(scores, scores * 0 + 10, cfg, universe=universe)
    assert list(daily["k"]) == [initial_width // 2, 4, 4, 4, 4]
    assert check_membership_changes(daily, weights, horizon) == expected


def test_delayed_larger_pool_closes_gap_even_when_new_leaders_change_daily():
    # 目标从 44 只增加为 49 只，单日限额 4。每天最看好的 49 只完全换一批。
    cfg = Config(top_fraction=0.1, horizon=10, execution_lag=1)
    days = pd.bdate_range("2023-01-02", periods=8)
    names = [f"S{j:03d}" for j in range(490)]
    scores = pd.DataFrame(0.0, index=days, columns=names)
    for day in range(len(scores)):
        scores.iloc[day, day * 49 : (day + 1) * 49] = range(49, 0, -1)
    universe = scores.notna()
    universe.iloc[0, 440:] = False
    daily, weights = backtest(scores, scores * 0 + 10, cfg, universe=universe)
    check_membership_changes(daily, weights, cfg.horizon)
    assert list(daily["k"]) == [0, 44, 49, 49, 49, 49, 49]
    assert list(daily["held"]) == [0, 44, 48, 49, 49, 49, 49]
    assert list(daily["added"]) == [0, 44, 4, 4, 4, 4, 4]
    assert list(daily["removed"]) == [0, 0, 0, 3, 4, 4, 4]
    np.testing.assert_allclose(weights.iloc[3:].max(axis=1), 1 / 49)


def test_shrinking_pool_limits_exits_then_refills_before_replacing():
    cfg = Config(top_fraction=0.5, horizon=2, open_cost=0, close_cost=0)
    # ABCD 同时退池后还有 EFGH 可排名，不触发整池清仓的例外。
    high_first = range(8, 0, -1)
    low_first = range(1, 9)
    scores = panel(high_first, *([low_first] * 4), *([high_first] * 3))
    universe = scores.notna()
    universe.iloc[1:5, :4] = False
    close = scores * 0 + 10
    # 被动等候卖出的旧股产生真实价格漂移，不能通过增持它们恢复等权。
    close.iloc[2:5, :4] = [9, 8, 7, 6]
    daily, weights = backtest(scores, close, cfg, universe=universe)
    actual = check_membership_changes(daily, weights, cfg.horizon)
    assert list(daily["k"]) == [4, 2, 2, 2, 2, 4, 4]
    assert list(daily["held"]) == [4, 3, 2, 2, 2, 4, 4]
    assert list(daily["frozen"]) == [0, 3, 2, 1, 0, 0, 0]
    assert list(daily["added"]) == [4, 0, 0, 1, 1, 2, 2]
    assert list(daily["removed"]) == [0, 1, 1, 1, 1, 0, 2]
    assert daily["buy"].iloc[1:3].eq(0).all()
    assert actual[-3:] == ["GH", "ABGH", "ABCD"]


@pytest.mark.parametrize("halted", [True, False])
def test_lagged_signal_prioritizes_exit_of_retired_stock_except_when_halted(halted):
    cfg = Config(
        top_fraction=0.5, horizon=3, execution_lag=1, open_cost=0, close_cost=0
    )
    scores = panel(
        [8, 7, 6, 5, 100, 99, 98, 97],
        [1, 99, 2, 3, 9, 8, 7, 6],
        *([[1, 2, 3, 4, 5, 6, 7, 8]] * 5),
    )
    universe = scores.notna()
    universe.iloc[0, 4:] = False
    universe.loc[universe.index[2:], "B"] = False
    volume = scores * 0 + 100
    if halted:
        volume.iloc[2, 1] = 0
    daily, weights = backtest(
        scores, scores * 0 + 10, cfg, universe=universe, volume=volume
    )
    expected = ["", "AB", "ABE" if halted else "AE", "AEH", "EGH", "FGH"]
    assert check_membership_changes(daily, weights, cfg.horizon) == expected
    assert weights["B"].iloc[2] == pytest.approx(0.5 if halted else 0)
    assert daily["frozen"].iloc[2] == int(halted)


@pytest.mark.parametrize("opening", [0.0, 0.0003])
def test_all_assets_frozen_cannot_buy_on_rounding_dust(opening):
    cfg = Config(top_fraction=0.5, horizon=3, open_cost=opening)
    scores = panel(range(8, 0, -1), *([range(1, 9)] * 4))
    universe = scores.notna()
    universe.iloc[0, 4:] = False
    volume = scores * 0 + 100
    volume.iloc[1:3, :2] = 0
    daily, weights = backtest(
        scores, scores * 0 + 10, cfg, universe=universe, volume=volume
    )
    # A、B 冻结两天，没有可动用的资金。二分求解后的机器精度残差不能算新仓。
    assert check_membership_changes(daily, weights, cfg.horizon) == [
        "AB",
        "AB",
        "AB",
        "ABH",
    ]
    assert daily["buy"].iloc[1:3].eq(0).all()


def test_equal_weight_limits_replacements_and_applies_prices_forward():
    # 先持有 A、B。次日排序变为 C、D、B、A，限制每天只替换 1 只。
    cfg = Config(top_fraction=0.5, horizon=2, open_cost=0, close_cost=0)
    close = panel([10] * 4, [11, 12, 2, 3], [11, 12, 2, 3], [11, 12, 2, 3])
    scores = panel([4, 3, 2, 1], [1, 2, 4, 3], [1, 2, 4, 3], [2, 1, 3, 4])
    daily, weights = backtest(scores, close, cfg)
    assert daily.index.equals(close.index[1:])
    assert weights.index.equals(daily.index)
    assert daily["net_return"].iloc[0] == pytest.approx((0.1 + 0.2) / 2)
    assert list(daily["added"].iloc[1:]) == [1, 1]
    assert list(daily["removed"].iloc[1:]) == [1, 1]
    np.testing.assert_allclose(
        weights.to_numpy(),
        [[0.5, 0.5, 0, 0], [0, 0.5, 0.5, 0], [0, 0, 0.5, 0.5]],
    )
    # 不提供基准时不应出现伪造的指数超额收益。
    assert daily["benchmark_return"].isna().all()
    assert daily["excess_return"].isna().all()


def test_fees_use_traded_amount_and_no_implicit_final_sale():
    cfg = Config(top_fraction=0.5, horizon=1)
    close = panel([10, 10], [11, 20], [10, 24])
    scores = panel([1, 0], [0, 1], [1, 0])
    benchmark = pd.Series([100, 110, 99], index=close.index)
    daily, _ = backtest(scores, close, cfg, benchmark=benchmark)

    # 初始 1 元现金。把买入费用留在现金内；第二次先卖 A 再买 B。
    first_buy = 1 / (1 + cfg.open_cost)
    capital = 1.1 * first_buy
    second_buy = (1 - cfg.close_cost) / (1 + cfg.open_cost)
    terminal = capital * second_buy * 1.2
    assert list(daily["buy"]) == pytest.approx([first_buy, second_buy])
    assert list(daily["sell"]) == pytest.approx([0, 1])
    assert list(daily["cost"]) == pytest.approx(
        [cfg.open_cost * first_buy, cfg.close_cost + cfg.open_cost * second_buy]
    )
    assert list(daily["net_return"]) == pytest.approx(
        [capital - 1, terminal / capital - 1]
    )
    assert list(daily["nav"]) == pytest.approx([capital, terminal])
    assert list(daily["benchmark_return"]) == pytest.approx([0.1, -0.1])
    assert list(daily["excess_return"]) == pytest.approx(
        [capital - 1.1, terminal / capital - 0.9]
    )
    np.testing.assert_allclose(
        daily["gross_return"] - daily["cost"], daily["net_return"]
    )


def test_price_drift_requires_rebalancing_even_with_identical_names():
    cfg = Config(top_fraction=1)
    close = panel([10, 10], [20, 10], [20, 10])
    daily, _ = backtest(close, close, cfg)
    opening, closing = cfg.open_cost, cfg.close_cost
    # A 涨一倍后 A、B 权重变成 2/3、1/3。若扣费后净值比例 q，则各持 q/2。
    q = (1 - 2 * closing / 3 + opening / 3) / (1 + (opening - closing) / 2)
    day = daily.iloc[-1]
    assert day["buy"] == pytest.approx(q / 2 - 1 / 3)
    assert day["sell"] == pytest.approx(2 / 3 - q / 2)
    assert day["net_return"] == pytest.approx(q - 1)
    assert day["added"] == day["removed"] == 0


@pytest.mark.parametrize("cause", ["removed", "no_signal"])
def test_empty_ranking_exits_tradable_positions_to_cash(cause):
    cfg = Config(top_fraction=1, horizon=10, open_cost=0, close_cost=0.01)
    close = panel([10, 10], [10, 10], [100, 100], [50, 50])
    scores = panel(*([[2, 1]] * 4))
    universe = close.notna()
    if cause == "removed":
        universe.iloc[1:] = False
    else:
        scores.iloc[1:] = np.nan
    daily, weights = backtest(scores, close, cfg, universe=universe)
    # 第二天已退出。随后两只股票的暴涨不能归入组合收益。
    assert list(daily["cash_exit"]) == [0, 2, 0]
    assert list(daily["k"]) == [2, 0, 0]
    assert daily["limit"].iloc[1] == 2
    assert list(daily["sell"]) == pytest.approx([0, 1, 0])
    assert list(daily["cost"]) == pytest.approx([0, 0.01, 0])
    assert list(daily["nav"]) == pytest.approx([1, 0.99, 0.99])
    assert weights.iloc[1:].eq(0).all().all()


@pytest.mark.parametrize("suspended_price", [np.nan, 10])
def test_empty_ranking_freezes_halted_shares_until_sale_is_possible(suspended_price):
    cfg = Config(top_fraction=1, open_cost=0, close_cost=0.01)
    close = panel([10, 10], [10, suspended_price], [100, 8], [100, 200])
    scores = panel([2, 1], [np.nan] * 2, [np.nan] * 2, [np.nan] * 2)
    volume = panel([10, 10], [10, 0], [10, 10], [10, 10])
    daily, weights = backtest(scores, close, cfg, volume=volume)
    assert list(daily["cash_exit"]) == [0, 1, 1]
    assert list(daily["frozen"]) == [0, 1, 0]
    # A 第二天售出，B 停牌时保留股数，第三天按 8 元卖出。两次各付 1%。
    assert weights["B"].iloc[1] == pytest.approx(0.5 / (1 - 0.5 * cfg.close_cost))
    assert daily["nav"].iloc[-1] == pytest.approx((0.5 + 0.5 * 0.8) * 0.99)
    assert weights.iloc[-1].eq(0).all()


def test_one_day_execution_delay_and_contemporaneous_membership():
    cfg = Config(top_fraction=0.5, execution_lag=1, open_cost=0, close_cost=0)
    close = panel([10, 10], [20, 8], [22, 4])
    scores = panel([2, 1], [1, 2], [1, 2])
    daily, weights = backtest(scores, close, cfg)
    np.testing.assert_allclose(weights.to_numpy(), [[0, 0], [1, 0]])
    assert list(daily["net_return"]) == pytest.approx([0, 0.1])

    # 昨日信号看好 A，但今天 A 已退池，成交时不能买入 A。
    universe = panel([1, 1], [0, 1], [0, 1]).astype(bool)
    _, weights = backtest(scores, close, cfg, universe=universe)
    assert weights["A"].eq(0).all()


def test_future_suspension_does_not_select_away_yesterdays_holding():
    cfg = Config(top_fraction=0.5, open_cost=0, close_cost=0)
    scores = panel([2, 1], [1, 2], [1, 2], [1, 2])
    close = panel([10, 10], [np.nan, 20], [8, 20], [8, 20])
    volume = panel([10, 10], [0, 10], [10, 10], [10, 10])
    daily, weights = backtest(scores, close, cfg, volume=volume)
    # A 缺测时冻结，恢复报价时确认从 10 元跌至 8 元的损失。
    assert list(weights["A"]) == pytest.approx([1, 1, 0])
    assert daily["nav"].iloc[-1] == pytest.approx(0.8)
    with pytest.raises(ValueError):
        backtest(scores.iloc[:2], close.iloc[:2], cfg, volume=volume.iloc[:2])


def test_no_entry_on_zero_volume_and_no_silent_benchmark_gap():
    cfg = Config(top_fraction=0.5)
    close = panel([10, 10], [11, 20], [12, 18])
    scores = panel([2, 1], [2, 1], [2, 1])
    volume = panel([0, 10], [10, 10], [10, 10])
    _, weights = backtest(scores, close, cfg, volume=volume)
    assert weights["A"].iloc[0] == 0
    with pytest.raises(ValueError):
        backtest(scores, close, cfg, benchmark=close["A"].iloc[[0, 2]])


def test_ar_and_ir_arithmetic_daily_annualization():
    returns = pd.Series([0.10, -0.05, 0.01])
    stats = return_metrics(returns, annual_days=252)
    annual = 0.02 * 252
    volatility = math.sqrt((0.08**2 + 0.07**2 + 0.01**2) / 2)
    assert stats["annualized_return"] == pytest.approx(annual)
    assert stats["ir"] == pytest.approx(annual / (volatility * math.sqrt(252)))
    assert math.isnan(return_metrics(pd.Series([0.0, 0.0]))["ir"])
    assert math.isnan(return_metrics(pd.Series([0.1, 0.1, 0.1]))["ir"])
