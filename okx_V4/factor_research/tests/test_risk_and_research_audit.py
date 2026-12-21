"""风险时序及研究统计的独立验收。"""

import copy

import numpy as np
import pandas as pd
import pytest
from execution_fixtures import execution_case

from data import PITDataLoader


def test_risk_is_psd_and_future_revisions_do_not_change_present(panel_bundle):
    from risk import estimate_risk

    date = pd.Timestamp("2023-04-20", tz="UTC")
    panel_bundle = copy.deepcopy(panel_bundle)
    symbols = ["BTC", "ALPHA", "BETA", "GAMMA", "DEAD", "STABLE", "WRAPPED"]
    for offset, symbol in enumerate(symbols):
        mask = panel_bundle.prices.symbol == symbol
        positions = np.arange(mask.sum())
        returns = 0.01 * np.sin(positions / 5) + 0.002 * np.cos(
            positions / (offset + 2)
        )
        panel_bundle.prices.loc[mask, "close"] = 100 * np.exp(np.cumsum(returns))
    result = estimate_risk(PITDataLoader(panel_bundle), date, symbols, {})
    covariance = result["covariance"].to_numpy()
    np.testing.assert_allclose(covariance, covariance.T, atol=1e-12)
    assert np.linalg.eigvalsh(covariance).min() >= -1e-12
    assert result["diagnostics"]["market_proxy"] == "BTC"
    changed = copy.deepcopy(panel_bundle)
    rows = changed.prices.loc[changed.prices.date <= date].copy()
    rows["close"] *= 100
    rows["available_at"] = date + pd.Timedelta(days=20)
    changed.prices = pd.concat([changed.prices, rows], ignore_index=True)
    actual = estimate_risk(PITDataLoader(changed), date, symbols, {})
    pd.testing.assert_frame_equal(result["covariance"], actual["covariance"])


def test_risk_short_history_is_explicitly_degraded_and_finite(panel_bundle):
    from risk import estimate_risk

    result = estimate_risk(
        PITDataLoader(panel_bundle),
        pd.Timestamp("2023-01-03", tz="UTC"),
        ["BTC", "ALPHA", "BETA"],
        {},
    )
    assert result["diagnostics"]["degraded"]
    assert np.isfinite(result["covariance"]).all().all()
    assert np.linalg.eigvalsh(result["covariance"]).min() >= 0


def two_period_labels():
    dates = pd.date_range("2024-01-01", periods=14, tz="UTC")
    symbols = [f"ASSET{index}" for index in range(10)]
    factor = pd.DataFrame(
        np.tile(np.arange(10.0), (14, 1)), index=dates, columns=symbols
    )
    rows = []
    for date in dates:
        for position, symbol in enumerate(symbols):
            value = -0.1 if position >= 8 else 0.0
            rows.append(
                {
                    "date": date,
                    "symbol": symbol,
                    "return": value,
                    "excess_return": value + 0.02,
                    "rank": position / 10,
                    "entry_time": date + pd.Timedelta(days=1),
                    "label_end": date + pd.Timedelta(days=8),
                    "available_at": date + pd.Timedelta(days=8),
                }
            )
    return factor, pd.DataFrame(rows).set_index(["date", "symbol"])


def test_quantile_returns_are_nonoverlapping_and_drawdown_includes_initial_capital():
    from evaluation import _quantile_panel

    factor, labels = two_period_labels()
    result = _quantile_panel(factor, labels, n_q=5, horizon=7, cfg={})
    assert result["n_periods"] == 2
    assert result["long_short"]["nav"].iloc[-1] == pytest.approx(0.81)
    assert result["long_short"]["max_drawdown"] == pytest.approx(-0.19)


def test_duplicate_factor_has_no_incremental_information():
    from evaluation import incremental_ic

    factor, labels = two_period_labels()
    labels["excess_return"] = (
        labels.index.get_level_values("symbol").str[-1].astype(float)
    )
    result = incremental_ic(factor, labels, {"same_factor": factor}, None, {})
    values = result["ic_series"].dropna()
    assert values.empty or values.abs().max() < 1e-8, (
        "不可把回归浮点残差放大成增量RankIC"
    )


def test_optimizer_receives_positions_that_just_left_universe(monkeypatch):
    from backtest import engine

    bundle, scores, config, dates = execution_case()
    cap = {"ALPHA": 5e9, "BETA": 4e9, "GAMMA": 3e9, "DELTA": 2e9, "BTC": 1e9}
    bundle.market["circ_mcap"] = bundle.market.symbol.map(cap)
    mask = (bundle.market.symbol == "ALPHA") & (bundle.market.date >= dates[32])
    bundle.market.loc[mask, "circ_mcap"] = 0.5e9
    config["universe"]["top_n"] = 4
    config["backtest"]["rebalance_days"] = 2
    config["optimize"] = {
        "impact_coef": 0.0,
        "turnover_penalty": 0.0,
        "alpha_scale": 1.0,
    }
    scores = scores.reindex(dates[30:35]).ffill()
    original = engine.optimize_portfolio
    previous_calls = []

    def observe(**kwargs):
        previous_calls.append(kwargs["previous_weights"].copy())
        return original(**kwargs)

    monkeypatch.setattr(engine, "optimize_portfolio", observe)
    result = engine.run_backtest(PITDataLoader(bundle), scores, config)
    assert result["positions"].loc[dates[31], "ALPHA"] > 0.001
    assert len(previous_calls) >= 2
    assert previous_calls[1].get("ALPHA", 0.0) > 0.001, (
        "不能在优化前丢掉退出币池的实际仓位"
    )


@pytest.mark.parametrize("sign", [1.0, -1.0])
def test_exited_position_keeps_market_inputs_and_can_close(monkeypatch, sign):
    from backtest import engine

    bundle, scores, config, dates = execution_case()
    bundle.market["circ_mcap"] = bundle.market.symbol.map(
        {"ALPHA": 5e9, "BETA": 4e9, "GAMMA": 3e9, "DELTA": 2e9, "BTC": 1e9}
    )
    mask = (bundle.market.symbol == "ALPHA") & (bundle.market.date >= dates[32])
    bundle.market.loc[mask, "circ_mcap"] = 0.5e9
    config["universe"]["top_n"] = 4
    config["backtest"]["rebalance_days"] = 2
    config["optimize"] = {
        "impact_coef": 0.0,
        "turnover_penalty": 0.0,
        "alpha_scale": 1.0,
    }
    scores = (scores * sign).reindex(dates[30:35]).ffill()
    original = engine.optimize_portfolio
    calls = []

    def observe(**kwargs):
        result = original(**kwargs)
        calls.append((kwargs, result))
        return result

    monkeypatch.setattr(engine, "optimize_portfolio", observe)
    engine.run_backtest(PITDataLoader(bundle), scores, config)
    inputs, result = calls[1]
    assert inputs["previous_weights"]["ALPHA"] * sign > 0.001
    assert "ALPHA" not in inputs["alpha"].index
    assert inputs["adv"]["ALPHA"] == 10_000_000.0
    assert inputs["shortable"]["ALPHA"]
    assert inputs["sectors"]["ALPHA"] == "L1"
    assert np.isfinite(inputs["risk"]["beta"]["ALPHA"])
    assert result["diagnostics"]["feasible"]
    assert abs(result["weights"]["ALPHA"]) < 1e-4
    change = abs(result["weights"]["ALPHA"] - inputs["previous_weights"]["ALPHA"])
    assert change * inputs["nav"] <= 0.1 * inputs["adv"]["ALPHA"]
