"""Minimal bar-based research backtest; not an exchange-grade event simulator."""
import numpy as np
import pandas as pd

from .cost_model import net_return


def _execution_costs(position, fee_pct, entry_slippage_pct, exit_slippage_pct):
    previous = position.shift(1).fillna(0)
    # A direct long/short flip closes the old exposure and opens the new one.
    same_direction = previous * position >= 0
    opened = (position.abs() - previous.abs()).clip(lower=0).where(
        same_direction, position.abs()
    )
    closed = (previous.abs() - position.abs()).clip(lower=0).where(
        same_direction, previous.abs()
    )
    execution_cost = opened * (fee_pct + entry_slippage_pct)
    execution_cost += closed * (fee_pct + exit_slippage_pct)
    return execution_cost


def run_signal_backtest(frame, signal_col="signal", fee_pct=0.0005,
                        entry_slippage_pct=0.0002, exit_slippage_pct=0.0002,
                        funding_cost_pct=None, funding_rate_pct=0.0,
                        funding_rate_col=None):
    """
    Signal at close t is executed at open t+1. Gross open-to-open returns use
    the exposure held since the previous open; transaction costs are charged
    in the row of the fill open. A signal that would execute at the final open
    is omitted because no subsequent bar exists to measure its return.
    Funding is charged at each bar's open on the exposure held at that open
    (position after the open fill). This matches OKX funding settlement, which
    applies a rate realized at settlement time T to the position held at T.
    Assumes full fills; partial fills, queue position, impact and liquidation
    are NOT simulated and must be added before production decisions.
    """
    x = frame.copy()
    if "open" not in x.columns:
        raise ValueError("open prices are required for next-bar-open execution")
    open_prices = x["open"].astype(float)
    if not np.isfinite(open_prices.to_numpy()).all() or (open_prices <= 0).any():
        raise ValueError("open prices must be finite and positive")
    signal = x[signal_col].astype(float)
    if not np.isfinite(signal.to_numpy()).all() or (signal.abs() > 1).any():
        raise ValueError("signals must be finite exposures in [-1, 1]")
    costs = [fee_pct, entry_slippage_pct, exit_slippage_pct, funding_rate_pct]
    if not np.isfinite(costs).all() or min(fee_pct, entry_slippage_pct, exit_slippage_pct) < 0:
        raise ValueError("fees/slippage must be finite and non-negative; funding rates must be finite")
    if funding_cost_pct is not None and (funding_rate_col is not None or funding_rate_pct != 0):
        raise ValueError("use either legacy funding_cost_pct or directional funding rate inputs")
    if funding_rate_col is not None and funding_rate_pct != 0:
        raise ValueError("use either funding_rate_col or funding_rate_pct")
    if funding_cost_pct is not None and (not np.isfinite(funding_cost_pct) or funding_cost_pct < 0):
        raise ValueError("legacy funding_cost_pct must be finite and non-negative")
    if funding_rate_col is not None:
        if funding_rate_col in {"ts", "open", "high", "low", "close", "volume"}:
            raise ValueError("funding_rate_col must not refer to a required OHLCV column")
        if funding_rate_col not in x.columns:
            raise ValueError(f"funding-rate column not found: {funding_rate_col}")
        funding_rates = x[funding_rate_col].astype(float)
    else:
        funding_rates = pd.Series(funding_rate_pct, index=x.index, dtype=float)
    if not np.isfinite(funding_rates.to_numpy()).all():
        raise ValueError("funding rates must be finite")

    # position is exposure immediately after each row's open. Drop the final
    # open execution because there is no following open-to-open return to score.
    position = signal.shift(1).fillna(0)
    if len(position) > 1:
        position.iloc[-1] = position.iloc[-2]
    x["position"] = position
    x["gross_return"] = open_prices.pct_change().fillna(0) * x.position.shift(1).fillna(0)
    execution_cost = _execution_costs(
        x.position, fee_pct, entry_slippage_pct, exit_slippage_pct,
    )
    x["execution_cost"] = execution_cost
    x["cost"] = execution_cost
    # Funding settles at bar opens (OKX marks positions at settlement time), so
    # charge the exposure held at each open rather than the prior bar's exposure.
    held_position = x.position
    if funding_cost_pct is not None:
        # Backward-compatible symmetric cost; prefer signed funding_rate inputs.
        x["funding_cost"] = held_position.abs() * float(funding_cost_pct)
    else:
        # Positive rate means longs pay and shorts receive; negative reverses it.
        x["funding_cost"] = held_position * funding_rates
    x["cost"] += x["funding_cost"]
    x["net_return"] = x.gross_return - x.cost
    x["equity_curve"] = (1+x.net_return).cumprod()
    return x
