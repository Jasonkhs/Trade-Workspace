"""indicators/technical 指标函数的因果性与数值正确性单测。"""

import numpy as np
import pandas as pd
import pytest

from indicators.technical import (
    atr,
    bollinger_bands,
    ema,
    macd,
    obv,
    roc,
    rsi,
    sma,
    true_range,
)


def _series(values):
    """构造带默认 RangeIndex 的 float64 Series。"""
    return pd.Series([float(value) for value in values])


def test_sma_constant_price_and_warmup():
    result = sma(_series([5.0, 5.0, 5.0, 5.0]), window=3)
    assert result.iloc[:2].isna().all()
    assert (result.iloc[2:] == 5.0).all()


def test_sma_short_sample_is_all_nan():
    result = sma(_series([1.0, 2.0]), window=3)
    assert result.isna().all()


def test_sma_no_lookahead():
    base = _series([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    changed = base.copy()
    changed.iloc[4:] *= 100.0
    assert sma(base, window=3).iloc[:4].equals(sma(changed, window=3).iloc[:4])


def test_ema_matches_adjust_false_min_periods():
    values = _series([1.0, 2.0, 3.0, 4.0, 5.0])
    result = ema(values, span=3)
    expected = values.ewm(span=3, adjust=False, min_periods=3).mean()
    assert result.iloc[:2].isna().all()
    assert np.allclose(result.iloc[2:].to_numpy(), expected.iloc[2:].to_numpy())


def test_ema_constant_price():
    result = ema(_series([7.0] * 6), span=4)
    assert result.iloc[:3].isna().all()
    assert np.allclose(result.iloc[3:].to_numpy(), 7.0)


def test_roc_percent_and_warmup():
    result = roc(_series([100.0, 110.0, 121.0]), period=1)
    assert np.isnan(result.iloc[0])
    assert np.allclose(result.iloc[1], 10.0)
    assert np.allclose(result.iloc[2], 10.0)


def test_roc_constant_is_zero():
    result = roc(_series([3.0] * 5), period=2)
    assert result.iloc[:2].isna().all()
    assert (result.iloc[2:] == 0.0).all()


def test_roc_does_not_fill_missing_prices():
    result = roc(_series([100.0, np.nan, 120.0, 130.0]), period=1)
    assert result.iloc[:3].isna().all()
    assert result.iloc[3] == pytest.approx((130.0 / 120.0 - 1.0) * 100.0)


def test_rsi_flat_is_50_after_warmup():
    result = rsi(_series([5.0] * 8), period=3)
    assert result.iloc[:3].isna().all()
    assert (result.iloc[3:] == 50.0).all()


def test_rsi_all_up_is_100():
    result = rsi(_series(range(1, 10)), period=3)
    assert result.iloc[:3].isna().all()
    assert (result.iloc[3:] == 100.0).all()


def test_rsi_all_down_is_0():
    result = rsi(_series(range(10, 1, -1)), period=3)
    assert result.iloc[:3].isna().all()
    assert (result.iloc[3:] == 0.0).all()


def test_macd_constant_price():
    result = macd(_series([4.0] * 20), fast=3, slow=5, signal=3)
    assert isinstance(result, pd.DataFrame)
    assert list(result.columns) == ["macd", "signal", "histogram"]
    assert result.index.equals(pd.RangeIndex(20))
    assert result["macd"].iloc[:4].isna().all()
    assert (result["macd"].iloc[4:] == 0.0).all()
    assert result["signal"].iloc[:6].isna().all()
    assert (result["signal"].iloc[6:] == 0.0).all()
    assert np.allclose(
        (result["macd"] - result["signal"]).to_numpy(),
        result["histogram"].to_numpy(),
        equal_nan=True,
    )


def test_bollinger_constant_price():
    result = bollinger_bands(_series([10.0] * 10), window=5, num_std=2.0)
    assert list(result.columns) == ["middle", "upper", "lower"]
    assert result["middle"].iloc[:4].isna().all()
    assert (result["middle"].iloc[4:] == 10.0).all()
    assert np.allclose(result["upper"].iloc[4:].to_numpy(), 10.0)
    assert np.allclose(result["lower"].iloc[4:].to_numpy(), 10.0)


def test_bollinger_bands_ordering():
    result = bollinger_bands(
        _series([1.0, 2.0, 3.0, 4.0, 5.0, 6.0]), window=5, num_std=2.0
    )
    valid = result.dropna()
    assert (valid["upper"] >= valid["middle"]).all()
    assert (valid["middle"] >= valid["lower"]).all()


def test_true_range_known_values():
    high = _series([3.0, 4.0, 5.0])
    low = _series([1.0, 2.0, 3.0])
    close = _series([2.0, 3.0, 4.0])
    result = true_range(high, low, close)
    assert np.allclose(result.to_numpy(), [2.0, 2.0, 2.0])


def test_true_range_with_gap():
    high = _series([3.0, 5.0])
    low = _series([2.0, 4.0])
    close = _series([2.5, 4.5])
    result = true_range(high, low, close)
    assert np.allclose(result.to_numpy(), [1.0, 2.5])


def test_atr_constant_tr_is_constant():
    high = _series([3.0, 4.0, 5.0, 6.0, 7.0])
    low = _series([1.0, 2.0, 3.0, 4.0, 5.0])
    close = _series([2.0, 3.0, 4.0, 5.0, 6.0])
    result = atr(high, low, close, period=3)
    assert result.iloc[:2].isna().all()
    assert np.allclose(result.iloc[2:].to_numpy(), 2.0)


def test_atr_missing_bar_is_not_reported_as_valid():
    high = _series([3.0, 4.0, 5.0, np.nan, 7.0, 8.0, 9.0])
    low = _series([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])
    close = _series([2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0])
    result = atr(high, low, close, period=3)
    assert result.iloc[2] == pytest.approx(2.0)
    assert pd.isna(result.iloc[3])
    assert result.iloc[4] == pytest.approx(2.0)


def test_obv_known_values():
    close = _series([1.0, 2.0, 2.0, 3.0, 1.0])
    volume = _series([10.0] * 5)
    result = obv(close, volume)
    assert np.allclose(result.to_numpy(), [0.0, 10.0, 10.0, 20.0, 10.0])


def test_obv_no_lookahead():
    close = _series([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    volume = _series([10.0] * 6)
    base = obv(close, volume)
    changed_close = close.copy()
    changed_close.iloc[4:] *= 100.0
    assert base.iloc[:4].equals(obv(changed_close, volume).iloc[:4])


def test_output_preserves_input_index():
    index = pd.Index([10, 11, 12, 13, 14], name="ts")
    values = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0], index=index)
    result = sma(values, window=3)
    assert result.index.equals(index)
    assert result.index.name == "ts"


def test_future_perturbation_does_not_change_past_series():
    pivot = 20
    base = pd.Series(np.linspace(100.0, 110.0, 30))
    changed = base.copy()
    changed.iloc[pivot:] *= 5.0
    cases = {
        "sma": lambda series: sma(series, window=5),
        "ema": lambda series: ema(series, span=5),
        "roc": lambda series: roc(series, period=3),
        "rsi": lambda series: rsi(series, period=5),
    }
    for name, function in cases.items():
        left = function(base)
        right = function(changed)
        assert np.allclose(
            left.iloc[:pivot].to_numpy(), right.iloc[:pivot].to_numpy(), equal_nan=True
        ), name


def test_future_perturbation_does_not_change_past_frames():
    pivot = 20
    base = pd.Series(np.linspace(100.0, 110.0, 30))
    changed = base.copy()
    changed.iloc[pivot:] *= 5.0
    volume = pd.Series(100.0, index=base.index)
    cases = [
        ("macd", macd(base, 5, 10, 5), macd(changed, 5, 10, 5)),
        (
            "bollinger",
            bollinger_bands(base, 5, 2.0),
            bollinger_bands(changed, 5, 2.0),
        ),
        (
            "true_range",
            true_range(base + 1.0, base - 1.0, base),
            true_range(changed + 1.0, changed - 1.0, changed),
        ),
        (
            "atr",
            atr(base + 1.0, base - 1.0, base, 5),
            atr(changed + 1.0, changed - 1.0, changed, 5),
        ),
        ("obv", obv(base, volume), obv(changed, volume)),
    ]
    for name, left, right in cases:
        assert np.allclose(
            left.iloc[:pivot].to_numpy(), right.iloc[:pivot].to_numpy(), equal_nan=True
        ), name


def test_sma_rejects_invalid_window():
    values = _series([1.0, 2.0, 3.0])
    with pytest.raises(TypeError):
        sma(values, window=3.5)
    with pytest.raises(ValueError):
        sma(values, window=0)
    with pytest.raises(TypeError):
        sma(values, window=True)


def test_rejects_empty_and_non_numeric_input():
    with pytest.raises(ValueError, match="不能为空"):
        ema(pd.Series([], dtype="float64"), span=3)
    with pytest.raises(TypeError, match="数值"):
        ema(pd.Series(["a", "b"]), span=3)


def test_macd_requires_slow_greater_than_fast():
    with pytest.raises(ValueError, match="slow"):
        macd(_series([1.0, 2.0, 3.0]), fast=10, slow=5)


def test_bollinger_requires_positive_num_std():
    with pytest.raises(ValueError, match="num_std"):
        bollinger_bands(_series([1.0, 2.0, 3.0]), window=2, num_std=0.0)


def test_true_range_requires_aligned_index():
    high = _series([1.0, 2.0, 3.0])
    low = _series([0.0, 1.0, 2.0])
    close = pd.Series([1.0, 2.0, 3.0], index=[3, 4, 5])
    with pytest.raises(ValueError, match="索引"):
        true_range(high, low, close)


def test_ema_min_periods_default_equals_span():
    values = _series([1.0, 2.0, 3.0, 4.0, 5.0])
    assert ema(values, span=3).iloc[:2].isna().all()
    assert np.allclose(
        ema(values, span=3).iloc[2:].to_numpy(),
        ema(values, span=3, min_periods=3).iloc[2:].to_numpy(),
    )


def test_ema_min_periods_zero_matches_factor_semantics():
    values = _series([1.0, 2.0, 3.0, 4.0, 5.0])
    result = ema(values, span=3, min_periods=0)
    expected = values.ewm(span=3, adjust=False, min_periods=0).mean()
    assert not np.isnan(result.iloc[0])
    assert np.allclose(result.iloc[0], 1.0)
    assert np.allclose(result.to_numpy(), expected.to_numpy())


def test_ema_min_periods_larger_than_span():
    values = _series([1.0, 2.0, 3.0, 4.0, 5.0])
    result = ema(values, span=3, min_periods=5)
    assert result.iloc[:4].isna().all()


def test_ema_rejects_negative_min_periods():
    with pytest.raises(ValueError, match="min_periods"):
        ema(_series([1.0, 2.0, 3.0]), span=3, min_periods=-1)


def test_true_range_nan_when_current_high_missing():
    high = _series([3.0, np.nan, 5.0])
    low = _series([2.0, 3.0, 4.0])
    close = _series([2.5, 3.5, 4.5])
    result = true_range(high, low, close)
    assert np.allclose(result.iloc[0], 1.0)
    assert np.isnan(result.iloc[1])
    assert np.allclose(result.iloc[2], 1.5)


def test_true_range_nan_when_current_low_missing():
    high = _series([3.0, 4.0])
    low = _series([2.0, np.nan])
    close = _series([2.5, 3.5])
    result = true_range(high, low, close)
    assert np.allclose(result.iloc[0], 1.0)
    assert np.isnan(result.iloc[1])


def test_true_range_nan_when_prev_close_gap_not_first_bar():
    high = _series([3.0, 4.0, 5.0])
    low = _series([2.0, 3.0, 4.0])
    close = _series([2.5, np.nan, 4.5])
    result = true_range(high, low, close)
    assert np.allclose(result.iloc[0], 1.0)
    assert np.isnan(result.iloc[1])
    assert np.isnan(result.iloc[2])


def test_obv_preserves_missing_volume_as_nan():
    close = _series([1.0, 2.0, 3.0, 4.0])
    volume = _series([10.0, np.nan, 10.0, 10.0])
    result = obv(close, volume)
    assert np.allclose(result.iloc[0], 0.0)
    assert np.isnan(result.iloc[1])
    assert np.isnan(result.iloc[2])
    assert np.isnan(result.iloc[3])


def test_obv_missing_volume_does_not_change_prior_values():
    close = _series([1.0, 2.0, 3.0, 4.0])
    volume = _series([10.0, 10.0, 10.0, np.nan])
    result = obv(close, volume)
    assert np.allclose(result.iloc[0], 0.0)
    assert np.allclose(result.iloc[1], 10.0)
    assert np.allclose(result.iloc[2], 20.0)
    assert np.isnan(result.iloc[3])


def test_obv_first_row_missing_yields_nan():
    close_missing = obv(
        _series([np.nan, 2.0, 3.0, 4.0]), _series([10.0, 10.0, 10.0, 10.0])
    )
    volume_missing = obv(
        _series([1.0, 2.0, 3.0, 4.0]), _series([np.nan, 10.0, 10.0, 10.0])
    )
    assert close_missing.isna().all()
    assert volume_missing.isna().all()

