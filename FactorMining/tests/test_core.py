import numpy as np
import pandas as pd
import pytest

from src.backtest import rowwise_corr
from src.backtest import Backtester
from src.data_loader import load_panel
from src.sandbox import CodeRejected, validate_code, load_compute


def test_sandbox_rejects_bad_code():
    for bad in ["import os\ndef compute(data, window):\n    return data['close']",
                "def compute(data, window):\n    open('x')",
                "def compute(data, window):\n    return data['close'].to_csv('a')",
                "def compute(data, window):\n    return getattr(data, 'close')",
                "x = 1"]:
        with pytest.raises(CodeRejected):
            validate_code(bad)


def test_sandbox_accepts_good_code():
    fn = load_compute("def compute(data, window):\n    return data['close'].rolling(window).mean()")
    df = pd.DataFrame(np.arange(20.0).reshape(10, 2))
    assert fn({"close": df}, 3).shape == df.shape


def test_rowwise_corr_matches_numpy():
    rng = np.random.default_rng(0)
    a = pd.DataFrame(rng.normal(size=(5, 30)))
    b = a * 2 + pd.DataFrame(rng.normal(size=(5, 30))) * 0.1
    b.iloc[0, :5] = np.nan
    got = rowwise_corr(a, b)
    m = a.iloc[0].notna() & b.iloc[0].notna()
    assert abs(got.iloc[0] - np.corrcoef(a.iloc[0][m], b.iloc[0][m])[0, 1]) < 1e-9


def _engine():
    from src.factor_engine import FactorEngine
    rng = np.random.default_rng(2)
    dates = pd.date_range("2024-01-01", periods=100)
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .02, (100, 12)), axis=0)), index=dates)
    funding = pd.DataFrame(rng.normal(0, .001, (100, 12)), index=dates, columns=close.columns)
    universe = pd.DataFrame(True, index=dates, columns=close.columns)
    cfg = {"loop": {"exec_timeout_sec": 5}, "backtest": {"winsor_q": .01}}
    return FactorEngine({"close": close, "funding_rate": funding}, universe, cfg)


def test_lookahead_detected():
    eng = _engine()
    bad = "def compute(data, window):\n    c = data['close']\n    return c.shift(-1) / c - 1\n"
    assert not eng.lookahead_check(bad, 1)["passed"]


def test_lookahead_not_false_positive():
    eng = _engine()
    good = ("def compute(data, window):\n    c = data['close']\n"
            "    return c / c.shift(window) - 1 + data['funding_rate'].ewm(span=window).mean()\n")
    assert eng.lookahead_check(good, 5)["passed"]


def test_iterative_load_excludes_test_rows(tmp_path):
    dates = pd.date_range("2024-01-01", periods=4)
    panel = pd.DataFrame({"COIN": [1., 2., 3., 4.]}, index=dates)
    path = tmp_path / "panel"
    path.mkdir()
    panel.to_parquet(path / "close.parquet")
    cfg = {"data": {"dir": "panel"}, "splits": {
        "train": ["2024-01-01", "2024-01-02"],
        "valid": ["2024-01-03", "2024-01-03"],
        "test": ["2024-01-04", "2024-01-04"],
    }}
    assert len(load_panel(cfg, tmp_path)["close"]) == 3
    assert len(load_panel(cfg, tmp_path, include_test=True)["close"]) == 4


def test_split_end_does_not_use_next_split_price():
    rng = np.random.default_rng(3)
    dates = pd.date_range("2024-01-01", periods=8)
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .02, (8, 12)), axis=0)), index=dates)
    factor = pd.DataFrame(rng.normal(size=(8, 12)), index=dates, columns=close.columns)
    cfg = {"data": {"bars_per_year": 365}, "backtest": {
        "rebalance_bars": 1, "n_groups": 2, "fee_bps": 0,
        "slippage_bps": 0, "decay_horizons": [1],
    }}
    bt = Backtester({"close": close}, cfg)
    metrics = bt.metrics(factor, "2024-01-01", "2024-01-05")
    assert metrics["n_obs"] == 3
