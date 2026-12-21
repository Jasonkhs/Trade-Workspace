"""Regression checks for chronological spot-strategy evaluation."""

import numpy as np
import pandas as pd

from backtest.long_history_spot_report import _expanding_walk_forward


def test_future_fold_returns_do_not_change_earlier_walk_forward_folds():
    n = 1000
    x = np.arange(n)
    returns = pd.DataFrame({
        "BTC-USDT": 0.0004 + 0.002 * np.sin(x / 13),
        "ETH-USDT": 0.0003 + 0.003 * np.cos(x / 17),
    }, index=1_700_000_000_000 + x * 3_600_000)
    baseline = _expanding_walk_forward(returns, list(returns.columns))
    changed = returns.copy()
    changed.iloc[800:] *= -3
    modified = _expanding_walk_forward(changed, list(changed.columns))
    assert all(before["weights"] == after["weights"]
               for before, after in zip(baseline, modified))
    for before, after in zip(baseline[:2], modified[:2]):
        assert before["weights"] == after["weights"]
        assert before["metrics"] == after["metrics"]
