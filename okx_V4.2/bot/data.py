"""Deterministic, network-free market data for the paper harness.

The synthetic generator mirrors the regime-based sample used by the research
backtest but keeps this package free of a PyYAML import dependency. CSV loading
reuses the existing backtest data loader.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from backtest.data_loader import load_ohlcv_csv as _load_ohlcv_csv


def synthetic_ohlcv(bars=4000, seed=7, interval_ms=3_600_000):
    """Reproducible regime-based OHLCV used only for mechanics smoke tests."""
    if not isinstance(interval_ms, int) or isinstance(interval_ms, bool) or interval_ms <= 0:
        raise ValueError("interval_ms must be a positive integer")
    rng = np.random.default_rng(seed)
    regime_cycle = np.repeat(np.array([0.00045, -0.00035, 0.00015, -0.0001]), 1000)
    regimes = np.resize(regime_cycle, bars)
    returns = regimes + rng.normal(0.0, 0.002, bars)
    close = 50000.0 * np.exp(np.cumsum(returns))
    previous = np.concatenate(([close[0]], close[:-1]))
    spread = rng.uniform(0.0001, 0.0015, bars)
    high = np.maximum(previous, close) * (1 + spread)
    low = np.minimum(previous, close) * (1 - spread)
    return pd.DataFrame({
        "ts": np.arange(bars, dtype="int64") * interval_ms,
        "open": previous,
        "high": high,
        "low": low,
        "close": close,
        "volume": rng.lognormal(4, 0.5, bars),
    })


def load_ohlcv_csv(path, expected_interval_ms=None, require_contiguous=False):
    """Load and validate an OHLCV CSV using the existing data loader."""
    return _load_ohlcv_csv(
        path, expected_interval_ms=expected_interval_ms,
        require_contiguous=require_contiguous,
    )
