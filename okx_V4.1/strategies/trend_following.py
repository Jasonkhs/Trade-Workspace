"""Trend-following signal helpers for research and backtesting."""

from __future__ import annotations

import numpy as np
import pandas as pd
if __package__ == "strategies":
    from indicators.trend import ema_pair, trailing_daily_sma
else:
    from ..indicators.trend import ema_pair, trailing_daily_sma

MS_PER_HOUR = 3_600_000
MS_PER_DAY = 86_400_000


def _timestamps_to_ms(ts):
    """Return integer millisecond timestamps from numeric ms or UTC values."""
    if pd.api.types.is_datetime64_any_dtype(ts):
        parsed = pd.to_datetime(ts, errors="coerce", utc=True)
        if parsed.isna().any():
            raise ValueError("ts must contain valid UTC timestamps")
        values_ns = parsed.dt.as_unit("ns").astype("int64").to_numpy(dtype="int64")
        if (values_ns % 1_000_000 != 0).any():
            raise ValueError("ts must have millisecond precision")
        values = values_ns // 1_000_000
    else:
        numeric = pd.to_numeric(ts, errors="coerce")
        if numeric.notna().all():
            values = numeric.to_numpy(dtype=float)
        else:
            parsed = pd.to_datetime(ts, errors="coerce", utc=True)
            if parsed.isna().any():
                raise ValueError("ts must contain valid millisecond or UTC-parseable timestamps")
            values_ns = parsed.dt.as_unit("ns").astype("int64").to_numpy(dtype="int64")
            if (values_ns % 1_000_000 != 0).any():
                raise ValueError("ts must have millisecond precision")
            values = values_ns // 1_000_000
    if not np.isfinite(values).all() or not np.equal(values, np.floor(values)).all():
        raise ValueError("ts must contain finite integer millisecond timestamps")
    return values.astype("int64")


def _positive_close(close):
    """Validate close prices: numeric, complete, finite, and positive."""
    numeric = pd.to_numeric(close, errors="coerce")
    if numeric.isna().any():
        raise ValueError("close prices must be numeric and complete")
    values = numeric.to_numpy(dtype=float)
    if not np.isfinite(values).all():
        raise ValueError("close prices must be finite")
    if (values <= 0).any():
        raise ValueError("close prices must be positive")
    return numeric.astype(float)


def generate_signals(frame, fast=12, slow=48, deadband=0.0):
    """Return a copy with close-only EMA signals in {-1, 0, 1}.

    The signal at bar t uses that bar's close. The backtest applies it from
    bar t+1, so the same close is never used as both signal and fill.
    """
    if "close" not in frame.columns:
        raise ValueError("OHLCV frame must contain close")
    if fast < 1 or slow <= fast:
        raise ValueError("Require 1 <= fast < slow")
    if deadband < 0:
        raise ValueError("deadband must be non-negative")
    close = _positive_close(frame["close"])

    fast_ema, slow_ema = ema_pair(close, fast, slow)
    spread = fast_ema / slow_ema - 1.0
    signal = pd.Series(0, index=frame.index, dtype="int64")
    signal.loc[spread > deadband] = 1
    signal.loc[spread < -deadband] = -1
    result = frame.copy()
    result["ema_fast"] = fast_ema
    result["ema_slow"] = slow_ema
    result["signal"] = signal
    return result


def generate_daily_regime_signals(frame, fast=12, slow=48, regime_days=200):
    """Return hourly 0/1 long signal gated by a completed-UTC-day regime.

    The hourly leg is long when the fast EMA is strictly above the slow EMA.
    The regime leg is long when the close of the most recently completed UTC
    day is strictly above that day's trailing regime_days completed-day SMA.
    The returned signal column is the conjunction of the two legs and the
    daily_regime_long column is the regime leg alone.

    The regime is keyed off each bar's close time (the next bar's open). A
    23:00 bar therefore observes the day it just closed, while every earlier
    bar in a UTC day observes the prior completed day. No bar ever uses the
    still-forming UTC day, so the signal has no same-day or future leakage.
    """
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("frame must be a pandas DataFrame")
    missing = {"ts", "close"}.difference(frame.columns)
    if missing:
        raise ValueError(f"missing columns: {sorted(missing)}")
    if fast < 1 or slow <= fast:
        raise ValueError("Require 1 <= fast < slow")
    if (isinstance(regime_days, bool) or not isinstance(regime_days, (int, np.integer))
            or regime_days <= 0):
        raise ValueError("regime_days must be a positive integer")
    regime_days = int(regime_days)

    x = frame.copy()
    x["close"] = _positive_close(x["close"])
    x["ts"] = _timestamps_to_ms(x["ts"])
    if x["ts"].duplicated().any():
        raise ValueError("ts must contain unique bar timestamps")
    x = x.sort_values("ts", kind="mergesort").reset_index(drop=True)

    ts = x["ts"].to_numpy(dtype="int64")
    if (ts % MS_PER_HOUR != 0).any():
        raise ValueError("ts must be aligned to whole UTC hours for hourly signals")
    if len(ts) > 1 and (np.diff(ts) != MS_PER_HOUR).any():
        raise ValueError("hourly signals require contiguous bars without gaps")
    close = x["close"].to_numpy(dtype=float)

    fast_ema, slow_ema = ema_pair(x["close"], fast, slow)
    fast_ema_arr = fast_ema.to_numpy(dtype=float)
    slow_ema_arr = slow_ema.to_numpy(dtype=float)
    ema_long_arr = fast_ema_arr > slow_ema_arr

    bar_day = ts // MS_PER_DAY
    decision_day = (ts + MS_PER_HOUR) // MS_PER_DAY
    prev_complete_day = decision_day - 1

    daily = pd.DataFrame({"day": bar_day, "close": close}).groupby("day").agg(
        bar_count=("close", "size"),
        daily_close=("close", "last"),
    )
    daily = daily.loc[daily["bar_count"] == 24].copy()
    daily["daily_sma"] = trailing_daily_sma(daily["daily_close"], regime_days)
    daily["regime_long"] = daily["daily_close"] > daily["daily_sma"]

    x["_prev_complete_day"] = prev_complete_day
    merged = x.merge(
        daily["regime_long"], left_on="_prev_complete_day", right_index=True,
        how="left", sort=False,
    )
    regime_long_arr = merged["regime_long"].fillna(False).to_numpy(dtype=bool)
    x = merged.drop(columns=["_prev_complete_day"])

    x["ema_fast"] = fast_ema_arr
    x["ema_slow"] = slow_ema_arr
    x["daily_regime_long"] = regime_long_arr.astype("int64")
    x["signal"] = (ema_long_arr & regime_long_arr).astype("int64")
    return x
