"""锁定现有策略所依赖的指标预热与因子公式。"""

import numpy as np
import pandas as pd
from pandas.testing import assert_series_equal

from indicators.ahr999 import ahr999_components
from indicators.factors import EPS, add_factor_columns
from indicators.trend import ema_pair, trailing_daily_sma
from strategies.trend_following import generate_signals


def test_trend_indicators_preserve_full_warmup():
    close = pd.Series(np.linspace(10.0, 30.0, 35), index=pd.RangeIndex(10, 45))

    fast_ema, slow_ema = ema_pair(close, 5, 20)
    assert_series_equal(fast_ema, close.ewm(span=5, adjust=False, min_periods=5).mean())
    assert_series_equal(slow_ema, close.ewm(span=20, adjust=False, min_periods=20).mean())
    assert fast_ema.iloc[:4].isna().all()
    assert slow_ema.iloc[:19].isna().all()

    daily_sma = trailing_daily_sma(close, 20)
    assert_series_equal(daily_sma, close.rolling(20, min_periods=20).mean())


def test_ahr999_cost_basis_preserves_long_warmup_and_history():
    price = pd.Series(np.linspace(100.0, 300.0, 750))
    coin_age_days = pd.Series(np.arange(1000, 1750))

    cost_basis, growth_valuation, score = ahr999_components(
        price, coin_age_days, 200, 0.5, 2.0,
    )
    expected_cost = price.rolling(200, min_periods=200).mean()
    expected_growth = np.power(10.0, 0.5 * np.log10(coin_age_days) - 2.0)
    assert_series_equal(cost_basis, expected_cost)
    assert_series_equal(growth_valuation, expected_growth)
    assert_series_equal(score, price / expected_cost * (price / expected_growth))


def test_factor_ema_momentum_and_volume_preserve_original_formulas():
    index = pd.RangeIndex(20, 120)
    close = pd.Series(np.linspace(100.0, 150.0, len(index)), index=index)
    volume = pd.Series(np.linspace(10.0, 40.0, len(index)), index=index)
    output = pd.DataFrame(index=index)

    add_factor_columns(
        output, close, close + 2.0, close - 2.0, close - 1.0, volume,
        bars_3h=3, bars_6h=6, bars_12h=12, bars_24h=24,
        bars_48h=48, bars_72h=72,
    )
    expected_trend = (
        close.ewm(span=12, adjust=False).mean()
        / (close.ewm(span=48, adjust=False).mean() + EPS) - 1
    )
    assert_series_equal(output["trend_ema"], expected_trend, check_names=False)
    assert not pd.isna(output["trend_ema"].iloc[0])
    assert_series_equal(output["mom_24h"], close.pct_change(24), check_names=False)
    assert_series_equal(
        output["volume_surprise"],
        volume / (volume.rolling(24).mean() + EPS) - 1,
        check_names=False,
    )


def test_existing_indicator_wrappers_accept_empty_series():
    empty = pd.Series([], dtype="float64", name="close")
    fast_ema, slow_ema = ema_pair(empty, 2, 5)
    assert_series_equal(fast_ema, empty.ewm(span=2, adjust=False, min_periods=2).mean())
    assert_series_equal(slow_ema, empty.ewm(span=5, adjust=False, min_periods=5).mean())
    assert_series_equal(trailing_daily_sma(empty, 5), empty.rolling(5).mean())

    cost_basis, _, _ = ahr999_components(empty, empty, 5, 0.5, 2.0)
    assert_series_equal(cost_basis, empty.rolling(5).mean())
    output = pd.DataFrame(index=empty.index)
    add_factor_columns(
        output, empty, empty, empty, empty, empty,
        bars_3h=3, bars_6h=6, bars_12h=12, bars_24h=24,
        bars_48h=48, bars_72h=72,
    )
    assert output.empty
    assert set(output.columns) == {
        "mom_6h", "mom_24h", "mom_72h", "trend_ema", "reversal_3h",
        "vol_24h", "vol_adj_mom", "close_location", "candle_body",
        "volume_surprise", "range_expansion",
    }

    signals = generate_signals(pd.DataFrame({"close": empty}), fast=2, slow=5)
    assert signals.empty
    assert {"close", "ema_fast", "ema_slow", "signal"}.issubset(signals.columns)
