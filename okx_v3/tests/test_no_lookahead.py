"""Regression check: changing unavailable future bars cannot alter past signals."""
import numpy as np

from backtest.run_backtest import synthetic_ohlcv
from strategies.signal_engine import generate_factor_signals
from strategies.trend_following import generate_signals


def test_future_prices_do_not_change_prior_factor_or_ema_signals():
    bars = synthetic_ohlcv(bars=650)
    changed = bars.copy()
    pivot = 580
    multiplier = np.linspace(1.2, 1.7, len(changed) - pivot)
    for field in ("open", "high", "low", "close"):
        changed.loc[pivot:, field] *= multiplier
    baseline_ema = generate_signals(bars)
    changed_ema = generate_signals(changed)
    assert baseline_ema.signal.iloc[:pivot].equals(changed_ema.signal.iloc[:pivot])
    kwargs = dict(horizon=6, lookback=240, min_obs=60)
    baseline = generate_factor_signals(bars, **kwargs)
    modified = generate_factor_signals(changed, **kwargs)
    assert baseline.signal.iloc[:pivot].equals(modified.signal.iloc[:pivot])
    assert baseline.alpha_score.iloc[:pivot].equals(modified.alpha_score.iloc[:pivot])
