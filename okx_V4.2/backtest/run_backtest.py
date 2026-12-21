"""Run a factor or EMA strategy on OHLCV CSV or deterministic synthetic data."""

import argparse
import re

import numpy as np
import pandas as pd
import yaml

from backtest.backtest_engine import run_signal_backtest
from backtest.data_loader import load_ohlcv_csv
from backtest.performance import summarize
from strategies.trend_following import generate_signals as generate_ema_signals
from strategies.signal_engine import generate_factor_signals


def synthetic_ohlcv(bars=4000, seed=7, interval_ms=3_600_000):
    """Create reproducible regime-based data for a mechanics smoke test only."""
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
        "ts": np.arange(bars, dtype="int64") * interval_ms, "open": previous, "high": high, "low": low,
        "close": close, "volume": rng.lognormal(4, 0.5, bars),
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", nargs="?", help="OHLCV CSV with ts/open/high/low/close/volume")
    parser.add_argument("--strategy", choices=("factor", "ema"), default=None)
    parser.add_argument("--config", default="config/settings.yaml")
    parser.add_argument("--fast", type=int, default=12)
    parser.add_argument("--slow", type=int, default=48)
    parser.add_argument("--horizon", type=int)
    parser.add_argument("--lookback", type=int)
    parser.add_argument("--min-obs", type=int)
    parser.add_argument("--long-threshold", type=float)
    parser.add_argument("--short-threshold", type=float)
    parser.add_argument("--fee", type=float, default=0.0005, help="fee per side")
    parser.add_argument("--slippage", type=float, default=0.0002, help="slippage per side")
    parser.add_argument("--funding-rate", type=float, default=0.0,
                        help="signed funding rate per open-to-open interval; positive means longs pay")
    parser.add_argument("--funding-rate-col", help="CSV column with signed per-interval funding rates")
    args = parser.parse_args()
    if args.funding_rate_col and not args.csv:
        parser.error("--funding-rate-col requires an OHLCV CSV input")
    if args.funding_rate_col and args.funding_rate != 0:
        parser.error("choose either --funding-rate or --funding-rate-col")

    with open(args.config, "r", encoding="utf-8") as config_file:
        config = yaml.safe_load(config_file) or {}
    strategy_config = config.get("strategy", {})
    strategy_name = args.strategy or strategy_config.get("name", "factor")
    bar = config.get("universe", {}).get("bar", "1H")
    match = re.fullmatch(r"([1-9][0-9]*)(m|H|D)", str(bar))
    if not match:
        raise ValueError(f"Unsupported bar interval: {bar!r}")
    amount, unit = int(match.group(1)), match.group(2)
    unit_ms = {"m": 60_000, "H": 3_600_000, "D": 86_400_000}[unit]
    interval_ms = amount * unit_ms
    bars = (load_ohlcv_csv(
        args.csv,
        extra_numeric_columns=[args.funding_rate_col] if args.funding_rate_col else None,
    ) if args.csv else synthetic_ohlcv(interval_ms=interval_ms))
    timestamps = pd.to_numeric(bars["ts"], errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(timestamps).all():
        raise ValueError("ts must contain finite millisecond timestamps")
    if len(timestamps) > 1:
        deltas = np.diff(timestamps)
        if not np.isfinite(deltas).all() or (deltas <= 0).any():
            raise ValueError("input timestamps must be strictly increasing")
        if not np.allclose(deltas, deltas[0], rtol=0, atol=0):
            raise ValueError("input timestamps must be continuous at a single bar interval")
        interval_ms = int(deltas[0])
        if interval_ms != deltas[0]:
            raise ValueError("bar interval must be a whole number of milliseconds")
    if interval_ms != amount * unit_ms:
        raise ValueError("input bar interval must match universe.bar in the config")
    periods_per_year = 365 * 24 * 3_600_000 / interval_ms
    if strategy_name == "factor":
        bars = generate_factor_signals(
            bars,
            horizon=args.horizon if args.horizon is not None else strategy_config.get("alpha_horizon_bars", 6),
            lookback=args.lookback if args.lookback is not None else strategy_config.get("ic_lookback_bars", 720),
            min_obs=args.min_obs if args.min_obs is not None else strategy_config.get("min_ic_observations", 120),
            long_threshold=(args.long_threshold if args.long_threshold is not None
                            else strategy_config.get("long_threshold", 0.35)),
            short_threshold=(args.short_threshold if args.short_threshold is not None
                             else strategy_config.get("short_threshold", -0.35)),
            max_weight=strategy_config.get("max_factor_weight", 0.25),
            expected_interval_ms=amount * unit_ms,
        )
    elif strategy_name == "ema":
        bars = generate_ema_signals(bars, fast=args.fast, slow=args.slow)
    else:
        parser.error(f"unsupported strategy in config: {strategy_name!r}")
    result = run_signal_backtest(
        bars, fee_pct=args.fee, entry_slippage_pct=args.slippage,
        exit_slippage_pct=args.slippage, funding_rate_pct=args.funding_rate,
        funding_rate_col=args.funding_rate_col,
    )
    print("Strategy:", strategy_name)
    print("Data:", args.csv or "synthetic mechanics sample (not market evidence)")
    if strategy_name == "factor":
        print("WARNING: factor scores and performance are research outputs, not evidence of tradable alpha.")
    if args.funding_rate_col is None and args.funding_rate == 0:
        print("WARNING: no funding-rate data supplied; funding is omitted from this backtest.")
    if len(result) and result["position"].iloc[-1] != 0:
        print("WARNING: terminal position remains open; no final liquidation fee/slippage is included.")
    print("Bars:", len(result))
    for name, value in summarize(
        result["net_return"], periods_per_year=periods_per_year,
    ).items():
        print(f"{name}: {value:.6f}" if isinstance(value, float) else f"{name}: {value}")
    if len(result):
        turnover = result["position"].diff().abs().fillna(result["position"].abs())
        print(f"mean_turnover_per_bar: {turnover.mean():.6f}")
        print(f"execution_cost_sum: {result['execution_cost'].sum():.6f}")
        print(f"funding_cost_sum: {result['funding_cost'].sum():.6f}")


if __name__ == "__main__":
    main()
