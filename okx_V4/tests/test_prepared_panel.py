"""下载后研究面板的归一化、对齐与缺失处理验证。"""

import numpy as np
import pandas as pd
import pytest

from backtest.data_loader import PREPARED_FEATURES, align_ohlcv_frames, prepare_research_panel


def _bars(prices, volumes):
    values = np.asarray(prices, dtype=float)
    return pd.DataFrame({
        "ts": np.arange(len(values), dtype="int64") * 3_600_000,
        "open": values, "high": values + 1.0, "low": values - 1.0,
        "close": values + 0.5, "volume": volumes,
    })


def test_prepared_panel_balanced_finite_and_preserves_raw_prices():
    btc = _bars([100, 110, 120, 130], [10, 20, 40, 80])
    eth = _bars([10, 11, 12, 13], [0, 1, 2, 3])
    aligned = align_ohlcv_frames({"BTC": btc, "ETH": eth}, 3_600_000)

    prepared = prepare_research_panel(aligned, 3_600_000)

    assert len(prepared) == 6
    assert prepared.ts.unique().tolist() == [3_600_000, 7_200_000, 10_800_000]
    assert prepared.groupby("ts").instId.nunique().eq(2).all()
    assert np.isfinite(prepared[PREPARED_FEATURES].to_numpy()).all()
    btc_second = prepared.loc[(prepared.instId == "BTC") &
                              (prepared.ts == 3_600_000)].iloc[0]
    assert btc_second.open == 110.0
    assert btc_second.open_rel_prev_close == pytest.approx(110 / 100.5 - 1)
    assert btc_second.log_volume_change == pytest.approx(np.log1p(20) - np.log1p(10))


def test_prepared_panel_ignores_future_changes():
    btc = _bars([100, 110, 120, 130], [10, 20, 40, 80])
    eth = _bars([10, 11, 12, 13], [1, 2, 3, 4])
    original = prepare_research_panel(
        align_ohlcv_frames({"BTC": btc, "ETH": eth}, 3_600_000), 3_600_000,
    )
    changed = btc.copy()
    changed.loc[3, ["open", "high", "low", "close", "volume"]] *= 5
    altered = prepare_research_panel(
        align_ohlcv_frames({"BTC": changed, "ETH": eth}, 3_600_000), 3_600_000,
    )
    pd.testing.assert_frame_equal(original.loc[original.ts < 10_800_000].reset_index(drop=True),
                                  altered.loc[altered.ts < 10_800_000].reset_index(drop=True))


def test_prepared_panel_rejects_duplicate_and_missing_instrument_bar():
    btc = _bars([100, 110, 120], [1, 2, 3])
    eth = _bars([10, 11, 12], [1, 2, 3])
    aligned = align_ohlcv_frames({"BTC": btc, "ETH": eth}, 3_600_000)
    duplicate = pd.concat([aligned, aligned.iloc[[0]]], ignore_index=True)
    with pytest.raises(ValueError, match="duplicate"):
        prepare_research_panel(duplicate, 3_600_000)
    missing = aligned.loc[~((aligned.instId == "ETH") & (aligned.ts == 3_600_000))]
    with pytest.raises(ValueError, match="gaps"):
        prepare_research_panel(missing, 3_600_000)


def test_prepared_panel_requires_two_common_bars():
    one_bar = align_ohlcv_frames({"BTC": _bars([100], [1])}, 3_600_000)
    with pytest.raises(ValueError, match="at least two"):
        prepare_research_panel(one_bar, 3_600_000)
