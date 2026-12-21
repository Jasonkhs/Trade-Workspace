"""现金、数量、费率和结算手算验收。"""

import copy

import numpy as np
import pandas as pd
import pytest
from execution_fixtures import execution_case, run_case


def test_sqrt_impact_cost_has_total_power_one_point_five():
    from backtest.helpers import _impact_cost

    params = {"impact_coef": 1.0, "impact_exponent": 0.5}
    cost = _impact_cost(0.01, 1e6, 1e7, params)
    assert cost == pytest.approx(10_000 * np.sqrt(0.001))
    assert _impact_cost(0.02, 1e6, 1e7, params) / cost == pytest.approx(2**1.5)


@pytest.mark.parametrize("charged_asset,expected", [("ALPHA", -7.5), ("BETA", 7.5)])
def test_funding_sign_and_three_events_on_constant_notional(charged_asset, expected):
    bundle, scores, config, dates = execution_case()
    bundle.derivs.loc[bundle.derivs.symbol == charged_asset, "funding_rate_8h"] = 0.001
    result = run_case(bundle, scores, config)
    ledger = result["ledger"]
    assert ledger.loc[dates[30], "funding_pnl"] == 0
    np.testing.assert_allclose(ledger.loc[dates[31] :, "funding_pnl"], expected)
    assert ledger.iloc[-1]["nav"] == pytest.approx(10_000 + 9 * expected)


def test_fees_and_price_drift_preserve_actual_units():
    bundle, scores, config, dates = execution_case()
    config["backtest"]["fee_bps"] = 10.0
    mask = (bundle.prices.symbol == "ALPHA") & (bundle.prices.date >= dates[32])
    bundle.prices.loc[mask, ["open", "close"]] = 110.0
    bundle.prices.loc[mask, "high"] = 111.0
    bundle.prices.loc[mask, "low"] = 109.0
    result = run_case(bundle, scores, config)
    ledger = result["ledger"]
    assert len(result["trades"]) == 2
    assert ledger.fees.sum() == pytest.approx(5.0)
    assert ledger.iloc[-1]["nav"] == pytest.approx(10_245.0)
    units = (
        result["positions"].loc[dates[32] :, "ALPHA"]
        * ledger.loc[dates[32] :, "nav"]
        / 110.0
    )
    np.testing.assert_allclose(units, 25.0)
    assert result["diagnostics"]["reconciliation"]["max_abs_gap"] < 1e-7


@pytest.mark.parametrize("recovery", [0.01, 0.0])
def test_delisting_loss_is_realized_and_position_is_removed(recovery):
    bundle, scores, config, dates = execution_case()
    bundle.meta.loc[bundle.meta.symbol == "ALPHA", "delisting_date"] = dates[34]
    terminal = (bundle.prices.symbol == "ALPHA") & (bundle.prices.date == dates[34])
    bundle.prices.loc[terminal, "close"] = recovery
    bundle.prices.loc[terminal, "low"] = recovery
    bundle.prices = bundle.prices.loc[
        ~((bundle.prices.symbol == "ALPHA") & (bundle.prices.date > dates[34]))
    ]
    result = run_case(bundle, scores, config)
    assert result["positions"].loc[dates[35] :, "ALPHA"].eq(0.0).all()
    settlements = result["diagnostics"]["delist_settlements"]
    assert len(settlements) == 1
    assert settlements[0]["price"] == pytest.approx(recovery)
    assert result["ledger"].iloc[-1]["nav"] == pytest.approx(
        7500 + 25 * recovery * 0.99
    )


def test_liquidation_stops_trading_and_charges_exit_notional_fee():
    bundle, scores, config, dates = execution_case()
    mask = (bundle.prices.symbol == "BETA") & (bundle.prices.date == dates[33])
    bundle.prices.loc[mask, "high"] = 480.0
    result = run_case(bundle, scores, config)
    events = result["diagnostics"]["liquidations"]
    assert len(events) == 1
    assert result["positions"].loc[dates[33] :].eq(0.0).all().all()
    assert result["ledger"].loc[dates[33] :, "nav"].nunique() == 1
    assert (
        result["trades"].date.max() < dates[33]
        or (result["trades"].date <= dates[33]).all()
    )
    # 多头25枚以low=99卖出；空头25枚以high=480买回。平仓费按两腿名义额。
    assert events[0]["fee_usd"] == pytest.approx((25 * 99 + 25 * 480) * 0.005)


def test_late_revision_cannot_rewrite_a_past_execution():
    bundle, scores, config, dates = execution_case()
    reference = run_case(bundle, scores, config)
    revised = copy.deepcopy(bundle)
    row = revised.prices.loc[
        (revised.prices.symbol == "ALPHA") & (revised.prices.date == dates[31])
    ].copy()
    row[["open", "high", "low", "close"]] *= 2
    row["available_at"] = dates[39]
    revised.prices = pd.concat([revised.prices, row], ignore_index=True)
    actual = run_case(revised, scores, config)
    pd.testing.assert_frame_equal(reference["trades"], actual["trades"])


def test_repeated_funding_record_is_not_a_second_cash_event():
    bundle, scores, config, dates = execution_case()
    bundle.derivs.loc[bundle.derivs.symbol == "ALPHA", "funding_rate_8h"] = 0.001
    original = run_case(bundle, scores, config)
    duplicate = bundle.derivs.loc[
        (bundle.derivs.symbol == "ALPHA") & (bundle.derivs.date == dates[31])
    ]
    bundle.derivs = pd.concat([bundle.derivs, duplicate], ignore_index=True)
    actual = run_case(bundle, scores, config)
    pd.testing.assert_series_equal(
        original["ledger"]["funding_pnl"], actual["ledger"]["funding_pnl"]
    )


def test_unpublished_first_price_version_is_not_available_for_execution():
    from backtest.helpers import _params, _prepare_panels
    from data import PITDataLoader

    bundle, scores, config, dates = execution_case()
    mask = (bundle.prices.symbol == "ALPHA") & (bundle.prices.date == dates[31])
    bundle.prices.loc[mask, "available_at"] = dates[39]
    loader = PITDataLoader(bundle)
    panels = _prepare_panels(loader, _params(config))
    assert pd.isna(panels["open"].loc[dates[31], "ALPHA"])
    result = run_case(bundle, scores, config)
    trades = result["trades"]
    assert not ((trades.symbol == "ALPHA") & (trades.date == dates[31])).any()
    assert "ALPHA" in result["diagnostics"]["untraded"][0]["symbols"]
