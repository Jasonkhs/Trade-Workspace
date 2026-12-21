import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from strategies.ahr999 import (
    BTC_GENESIS_TS_MS,
    MS_PER_DAY,
    ZONE_ACCUMULATE,
    ZONE_DCA,
    ZONE_INSUFFICIENT,
    ZONE_OVERVALUED,
    compute_ahr999,
    is_btc_instrument,
)


def _daily_frame(days=260, start_day=5000, price=None):
    ts = np.asarray(
        [BTC_GENESIS_TS_MS + (start_day + i) * MS_PER_DAY for i in range(days)],
        dtype="int64",
    )
    if price is None:
        price = 100.0 * np.exp(np.linspace(0.0, 0.5, days))
    return pd.DataFrame({"ts": ts, "close": price})


def test_is_btc_instrument():
    assert is_btc_instrument("BTC-USDT-SWAP")
    assert is_btc_instrument("XBT-USD-SWAP")
    assert is_btc_instrument("BTCUSDT")
    assert not is_btc_instrument("ETH-USDT-SWAP")
    assert not is_btc_instrument("SOL-USDT-SWAP")
    assert not is_btc_instrument("BTC.DOM")
    assert not is_btc_instrument(None)
    assert not is_btc_instrument("")


def test_non_btc_instrument_rejected():
    with pytest.raises(ValueError, match="Bitcoin"):
        compute_ahr999(_daily_frame(), instrument="ETH-USDT-SWAP")


def test_insufficient_history_is_nan_and_not_ready():
    out = compute_ahr999(
        _daily_frame(days=6), "BTC-USDT-SWAP", cost_basis_days=2, bars_per_day=2,
    )
    assert out.ahr999.iloc[:3].isna().all()
    assert (out.ahr999_status.iloc[:3] == ZONE_INSUFFICIENT).all()
    assert not out.ahr999_ready.iloc[:3].any()
    assert bool(out.ahr999_ready.iloc[3])
    assert not out.ahr999.iloc[3:].isna().any()


def test_anti_ahr999_is_reciprocal():
    out = compute_ahr999(_daily_frame(), "BTC-USDT-SWAP", bars_per_day=1)
    ready = out[out.ahr999_ready]
    assert len(ready) > 0
    assert np.allclose((ready.anti_ahr999 * ready.ahr999).to_numpy(), 1.0)


def test_no_lookahead_future_close_does_not_change_past():
    base = _daily_frame()
    changed = base.copy()
    changed.loc[250:, "close"] *= 3.0
    a = compute_ahr999(base, "BTC-USDT-SWAP", bars_per_day=1)
    b = compute_ahr999(changed, "BTC-USDT-SWAP", bars_per_day=1)
    assert np.allclose(
        a.ahr999.iloc[:250].to_numpy(), b.ahr999.iloc[:250].to_numpy(), equal_nan=True,
    )
    assert not np.allclose(
        a.ahr999.iloc[250:].to_numpy(), b.ahr999.iloc[250:].to_numpy(), equal_nan=True,
    )


def test_growth_valuation_increases_with_coin_age():
    out = compute_ahr999(_daily_frame(days=300, start_day=4000), "BTC-USDT-SWAP")
    growth = out.exponential_growth_valuation.to_numpy()
    assert (np.diff(growth) > 0).all()
    assert (out.coin_age_days.to_numpy() > 0).all()


def test_zone_classification_spans_all_thresholds():
    start_day = 4000
    days = 2000
    ts = np.asarray(
        [BTC_GENESIS_TS_MS + (start_day + i) * MS_PER_DAY for i in range(days)],
        dtype="int64",
    )
    out = compute_ahr999(
        pd.DataFrame({"ts": ts, "close": 50000.0}), "BTC-USDT-SWAP",
        cost_basis_days=200, bars_per_day=1,
    )
    ready = out[out.ahr999_ready]
    assert set(ready.ahr999_zone.unique()) == {ZONE_ACCUMULATE, ZONE_DCA, ZONE_OVERVALUED}
    assert (out.loc[out.ahr999_zone == ZONE_OVERVALUED, "ahr999"] >= 1.2).all()
    assert (
        (out.loc[out.ahr999_zone == ZONE_DCA, "ahr999"] >= 0.45)
        & (out.loc[out.ahr999_zone == ZONE_DCA, "ahr999"] < 1.2)
    ).all()
    assert (out.loc[out.ahr999_zone == ZONE_ACCUMULATE, "ahr999"] < 0.45).all()
    assert (out.loc[out.ahr999_zone == ZONE_ACCUMULATE, "ahr999_signal"] == 1).all()
    assert (out.loc[out.ahr999_zone == ZONE_OVERVALUED, "ahr999_signal"] == -1).all()


def test_rejects_predates_genesis():
    frame = pd.DataFrame({"ts": [BTC_GENESIS_TS_MS - MS_PER_DAY], "close": [100.0]})
    with pytest.raises(ValueError, match="genesis"):
        compute_ahr999(frame, "BTC-USDT-SWAP")


def test_rejects_reversed_thresholds():
    with pytest.raises(ValueError, match="accumulate_threshold"):
        compute_ahr999(
            _daily_frame(), "BTC-USDT-SWAP", accumulate_threshold=1.0, dca_threshold=0.5,
        )


def test_rejects_missing_columns():
    with pytest.raises(ValueError, match="missing"):
        compute_ahr999(pd.DataFrame({"ts": [1]}), "BTC-USDT-SWAP")


def test_sorts_by_timestamp():
    out = compute_ahr999(_daily_frame().iloc[::-1].reset_index(drop=True), "BTC-USDT-SWAP")
    assert out.ts.is_monotonic_increasing
