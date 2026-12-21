"""Ahr999 and inverse-Ahr999 Bitcoin valuation index, computed without look-ahead.

Ahr999 is a long-cycle accumulation index that is only defined for Bitcoin.
Each bar's value is (price / 200-day cost basis) * (price / exponential growth
valuation). The cost basis is a strictly trailing average, and the growth
valuation depends only on elapsed time since the Bitcoin genesis block, so the
indicator uses no future prices. Values are available at bar close t; a
backtest that executes at the next bar open observes them one bar before using
them, matching the repository's signal convention.

The 200-day cost basis is approximated by a trailing simple average over
(cost_basis_days * bars_per_day) bars. With 1H bars this weights each hour
equally rather than resampling to daily closes; use daily bars for the exact
ahr999 definition.
"""
from __future__ import annotations

import math
from numbers import Integral, Real

import numpy as np
import pandas as pd
if __package__ == "strategies":
    from indicators.ahr999 import ahr999_components
else:
    from ..indicators.ahr999 import ahr999_components

BTC_GENESIS_TS_MS = 1_230_940_800_000  # 2009-01-03T00:00:00Z
MS_PER_DAY = 86_400_000

DEFAULT_COST_BASIS_DAYS = 200
DEFAULT_BARS_PER_DAY = 24  # 1H bars

ZONE_ACCUMULATE = "accumulate"
ZONE_DCA = "dca"
ZONE_OVERVALUED = "overvalued"
ZONE_INSUFFICIENT = "insufficient_history"

# Classic ahr999 exponential growth curve: 10 ** (5.84 * log10(age_days) - 17.01).
GROWTH_SLOPE = 5.84
GROWTH_INTERCEPT = 17.01


def is_btc_instrument(instrument) -> bool:
    """Return True when an instrument id refers to Bitcoin."""
    if not isinstance(instrument, str):
        return False
    norm = instrument.strip().upper().replace("_", "-")
    if not norm:
        return False
    base = norm.split("-")[0]
    if base in {"BTC", "XBT"}:
        return True
    compact_quotes = {"", "USDT", "USD", "USDC", "PERP", "USDTM", "USDM"}
    return base.startswith("BTC") and base[3:] in compact_quotes


def _positive_int(name, value):
    if isinstance(value, bool) or not isinstance(value, Integral) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def _positive_float(name, value):
    if (isinstance(value, bool) or not isinstance(value, Real)
            or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} must be a finite positive number")
    return float(value)


def _parse_timestamps_ms(ts):
    numeric = pd.to_numeric(ts, errors="coerce")
    if numeric.notna().all():
        values = numeric.to_numpy(dtype=float)
    else:
        parsed = pd.to_datetime(ts, errors="coerce", utc=True)
        if parsed.isna().any():
            raise ValueError("ts must contain valid numeric or datetime timestamps")
        values = parsed.astype("int64").to_numpy(dtype=float) / 1_000_000
    if not np.isfinite(values).all():
        raise ValueError("ts must be finite")
    return values


def _classify_zone(values, ready, accumulate_threshold, dca_threshold):
    out = np.full(len(values), ZONE_INSUFFICIENT, dtype=object)
    out[ready & (values < accumulate_threshold)] = ZONE_ACCUMULATE
    out[ready & (values >= accumulate_threshold) & (values < dca_threshold)] = ZONE_DCA
    out[ready & (values >= dca_threshold)] = ZONE_OVERVALUED
    return out


def compute_ahr999(frame, instrument, *, ts_col="ts", price_col="close",
                   cost_basis_days=DEFAULT_COST_BASIS_DAYS,
                   bars_per_day=DEFAULT_BARS_PER_DAY,
                   genesis_ts_ms=BTC_GENESIS_TS_MS,
                   accumulate_threshold=0.45, dca_threshold=1.20):
    """Compute trailing ahr999 and inverse-ahr999 columns without look-ahead.

    Returns a copy of frame sorted by ts_col with the added columns. Rows
    before (cost_basis_days * bars_per_day) completed bars carry NaN indicator
    values and ahr999_ready == False with status insufficient_history. Only
    Bitcoin instruments are accepted.
    """
    if not is_btc_instrument(instrument):
        raise ValueError("ahr999 is defined only for Bitcoin (BTC) instruments")
    if not isinstance(frame, pd.DataFrame):
        raise ValueError("frame must be a pandas DataFrame")
    missing = {ts_col, price_col}.difference(frame.columns)
    if missing:
        raise ValueError(f"missing columns: {sorted(missing)}")
    cost_basis_days = _positive_int("cost_basis_days", cost_basis_days)
    bars_per_day = _positive_int("bars_per_day", bars_per_day)
    genesis_ts_ms = _positive_float("genesis_ts_ms", genesis_ts_ms)
    accumulate_threshold = _positive_float("accumulate_threshold", accumulate_threshold)
    dca_threshold = _positive_float("dca_threshold", dca_threshold)
    if accumulate_threshold >= dca_threshold:
        raise ValueError("accumulate_threshold must be strictly below dca_threshold")

    x = frame.copy().sort_values(ts_col, kind="mergesort")
    if x[ts_col].duplicated().any():
        raise ValueError("ts must contain unique bar timestamps")
    price = pd.to_numeric(x[price_col], errors="coerce").astype(float)
    if price.isna().any() or not np.isfinite(price.to_numpy()).all() or (price <= 0).any():
        raise ValueError("price must be finite and positive")

    ts_ms = _parse_timestamps_ms(x[ts_col])
    coin_age_days = (ts_ms - genesis_ts_ms) / MS_PER_DAY
    if (coin_age_days <= 0).any():
        raise ValueError("timestamps predate the Bitcoin genesis block")

    window = cost_basis_days * bars_per_day
    dca_cost_basis, growth_valuation, ahr999 = ahr999_components(
        price, coin_age_days, window, GROWTH_SLOPE, GROWTH_INTERCEPT,
    )
    ahr999_values = ahr999.to_numpy(dtype=float)
    anti_values = 1.0 / ahr999_values
    ready = (
        np.isfinite(ahr999_values)
        & np.isfinite(anti_values)
        & (ahr999_values > 0)
    )
    zone = _classify_zone(ahr999_values, ready, accumulate_threshold, dca_threshold)
    signal = np.zeros(len(x), dtype="int64")
    signal[ready & (zone == ZONE_ACCUMULATE)] = 1
    signal[ready & (zone == ZONE_OVERVALUED)] = -1

    x["coin_age_days"] = coin_age_days
    x["exponential_growth_valuation"] = growth_valuation
    x["dca_cost_basis"] = dca_cost_basis
    x["ahr999"] = ahr999_values
    x["anti_ahr999"] = anti_values
    x["ahr999_ready"] = ready
    x["ahr999_status"] = np.where(ready, "ready", ZONE_INSUFFICIENT)
    x["ahr999_zone"] = zone
    x["ahr999_signal"] = signal
    return x
