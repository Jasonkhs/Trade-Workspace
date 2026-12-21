"""Focused tests for the causal daily-regime trend signal."""

import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from strategies.trend_following import (
    MS_PER_DAY,
    MS_PER_HOUR,
    generate_daily_regime_signals,
    generate_signals,
)

START_DAY = 18_000


def _hourly_frame(daily_closes, start_day=START_DAY):
    rows = []
    for day, daily_close in enumerate(daily_closes):
        day_start = (start_day + day) * MS_PER_DAY
        for hour in range(24):
            rows.append((day_start + hour * MS_PER_HOUR, float(daily_close)))
    ts = np.asarray([row[0] for row in rows], dtype="int64")
    close = np.asarray([row[1] for row in rows], dtype=float)
    return pd.DataFrame({"ts": ts, "close": close})


def _increasing_hourly_frame(days, start_day=START_DAY, start_close=100.0, step=0.5):
    bars = days * 24
    ts = np.arange(bars, dtype="int64") * MS_PER_HOUR + start_day * MS_PER_DAY
    close = start_close + np.arange(bars, dtype=float) * step
    return pd.DataFrame({"ts": ts, "close": close})


def _day_hour(ts):
    day = ts // MS_PER_DAY - START_DAY
    hour = (ts % MS_PER_DAY) // MS_PER_HOUR
    return day, hour


def test_generate_signals_rejects_nonfinite_close():
    for bad in (np.inf, -np.inf):
        frame = pd.DataFrame({"close": [1.0, 2.0, bad]})
        with pytest.raises(ValueError, match="finite"):
            generate_signals(frame)


def test_daily_regime_rejects_nonfinite_close():
    frame = _increasing_hourly_frame(2)
    frame.loc[len(frame) - 1, "close"] = np.inf
    with pytest.raises(ValueError, match="finite"):
        generate_daily_regime_signals(frame, fast=2, slow=3, regime_days=2)


def test_signal_is_conjunction_and_binary():
    frame = _increasing_hourly_frame(days=8)
    out = generate_daily_regime_signals(frame, fast=2, slow=3, regime_days=3)
    assert set(out["signal"].unique()) <= {0, 1}
    assert set(out["daily_regime_long"].unique()) <= {0, 1}
    expected = (
        (out["ema_fast"] > out["ema_slow"]).fillna(False)
        & out["daily_regime_long"].astype(bool)
    ).astype("int64")
    assert out["signal"].equals(expected)


def test_regime_warmup_gates_signal():
    frame = _increasing_hourly_frame(days=8)
    out = generate_daily_regime_signals(frame, fast=2, slow=3, regime_days=3)
    day, hour = _day_hour(out["ts"])
    assert (out.loc[day <= 1, "daily_regime_long"] == 0).all()
    assert bool(out.loc[(day == 2) & (hour == 23), "daily_regime_long"].iloc[0])
    assert (out.loc[out["daily_regime_long"] == 0, "signal"] == 0).all()
    assert out["signal"].sum() > 0


def test_utc_boundary_switches_regime_only_after_day_completes():
    # With regime_days=3: day4 is 20 > mean(10,10,20), and day5 is 5 > mean(10,20,5) which is False.
    frame = _hourly_frame([10, 10, 10, 10, 20, 5, 5])
    out = generate_daily_regime_signals(frame, fast=2, slow=3, regime_days=3)
    day, hour = _day_hour(out["ts"])
    assert (out.loc[(day == 4) & (hour == 23), "daily_regime_long"] == 1).all()
    assert (out.loc[(day == 5) & (hour <= 22), "daily_regime_long"] == 1).all()
    assert (out.loc[(day == 5) & (hour == 23), "daily_regime_long"] == 0).all()


def test_incomplete_final_day_uses_prior_completed_day():
    frame = _hourly_frame([10, 10, 10, 10, 20, 5])
    day, hour = _day_hour(frame["ts"])
    last_day = day.max()
    keep = ~((day == last_day) & (hour > 5))
    frame = frame.loc[keep].reset_index(drop=True)
    out = generate_daily_regime_signals(frame, fast=2, slow=3, regime_days=3)
    day, hour = _day_hour(out["ts"])
    assert (out.loc[day == 5, "daily_regime_long"] == 1).all()
    assert (out.loc[day == 5, "signal"] == 0).all()


def test_future_perturbation_does_not_change_past_signal():
    frame = _increasing_hourly_frame(days=9)
    pivot = 6 * 24
    changed = frame.copy()
    changed.loc[pivot:, "close"] *= 5.0
    baseline = generate_daily_regime_signals(frame, fast=2, slow=3, regime_days=3)
    modified = generate_daily_regime_signals(changed, fast=2, slow=3, regime_days=3)
    for col in ("ema_fast", "ema_slow", "daily_regime_long", "signal"):
        assert baseline[col].iloc[:pivot].equals(modified[col].iloc[:pivot])


def test_missing_hour_fails_closed_before_daily_average():
    frame = _increasing_hourly_frame(days=5).drop(index=24).reset_index(drop=True)
    with pytest.raises(ValueError, match="contiguous"):
        generate_daily_regime_signals(frame, fast=2, slow=3, regime_days=3)
