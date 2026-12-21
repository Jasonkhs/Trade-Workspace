"""Strict half-Kelly position sizing with a dynamic leverage ceiling in [1, 50].

The half-Kelly fraction is an estimator, not a safe-leverage guarantee. This
module makes the estimator fail closed: the fraction is zero unless the sample
is large enough, the variance is stable, and the estimated edge is strictly
positive. The final notional is the minimum of the per-trade risk budget, the
half-Kelly notional, the per-instrument cap, and the dynamic leverage ceiling.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from numbers import Integral, Real

import numpy as np

from .dynamic_leverage import leverage_cap


@dataclass
class StrictSizingResult:
    notional: float
    margin_required: float
    leverage: int
    risk_budget: float
    half_kelly_fraction: float
    dynamic_leverage_cap: int
    reason: str


def _finite_number(name, value):
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def _positive_number(name, value):
    v = _finite_number(name, value)
    if v <= 0:
        raise ValueError(f"{name} must be positive")
    return v


def _nonnegative_number(name, value):
    v = _finite_number(name, value)
    if v < 0:
        raise ValueError(f"{name} must be non-negative")
    return v


def _unit_interval(name, value):
    v = _finite_number(name, value)
    if not 0.0 < v <= 1.0:
        raise ValueError(f"{name} must be in (0, 1]")
    return v


def _positive_int(name, value):
    if isinstance(value, bool) or not isinstance(value, Integral) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def dynamic_leverage_ceiling(trend_strength, annualized_volatility,
                             exchange_max=50, runtime_cap=2):
    """Return the trend/volatility leverage tier clamped to [1, 50].

    exchange_max is the configured exchange ceiling (at most 50) and runtime_cap
    is an independent, lower approval tier. The result always lies in [1, 50].
    """
    trend = _finite_number("trend_strength", trend_strength)
    vol = _finite_number("annualized_volatility", annualized_volatility)
    if not 0 <= trend <= 1 or vol < 0:
        raise ValueError("trend_strength must be in [0, 1] and volatility non-negative")
    return leverage_cap(trend, vol, exchange_max=exchange_max, runtime_cap=runtime_cap)


def strict_half_kelly(net_returns, *, min_obs=150, shrink=0.25,
                      max_fraction_of_equity=0.30, max_leverage=2.0):
    """Conservative half-Kelly notional fraction of equity.

    fraction = clip(0.5 * shrink * mean / variance, 0, min(max_fraction,
    max_leverage)). Fails closed (0) on insufficient observations, non-positive
    edge, or unstable variance. net_returns must already be net of all costs and
    synchronized to one decision period.
    """
    _positive_int("min_obs", min_obs)
    shrink = _unit_interval("shrink", shrink)
    max_fraction_of_equity = _positive_number("max_fraction_of_equity", max_fraction_of_equity)
    max_leverage = _positive_number("max_leverage", max_leverage)
    r = np.asarray(net_returns, dtype=float)
    if r.ndim != 1 or not np.isfinite(r).all():
        raise ValueError("net_returns must be a one-dimensional finite series")
    if len(r) < min_obs:
        return {
            "fraction": 0.0, "raw_kelly": 0.0, "mu": None, "variance": None,
            "reason": "insufficient_observations",
        }
    mu = float(np.mean(r))
    var = float(np.var(r, ddof=1))
    if mu <= 0:
        return {
            "fraction": 0.0, "raw_kelly": 0.0, "mu": mu, "variance": var,
            "reason": "non_positive_edge",
        }
    if var <= 1e-12:
        return {
            "fraction": 0.0, "raw_kelly": 0.0, "mu": mu, "variance": var,
            "reason": "unstable_variance",
        }
    raw = mu / var
    half = 0.5 * shrink * raw
    cap = min(max_fraction_of_equity, max_leverage)
    fraction = float(np.clip(half, 0.0, cap))
    return {
        "fraction": fraction, "raw_kelly": raw, "mu": mu, "variance": var,
        "reason": "ok",
    }


def size_position(net_returns, equity, trend_strength, annualized_volatility,
                  stop_distance_pct, round_trip_cost_pct, *,
                  risk_pct=0.0025, max_instrument_pct=0.15,
                  max_fraction_of_equity=0.30, min_obs=150, shrink=0.25,
                  exchange_max=50, runtime_cap=2, min_notional=0.0):
    """Size one position using strict half-Kelly and a 1-50x leverage ceiling.

    The returned notional is the smallest of four ceilings: the stop-loss risk
    budget, the half-Kelly notional, the per-instrument notional cap, and the
    dynamic leverage ceiling. Any failed gate returns zero notional with the
    failing reason.
    """
    equity = _positive_number("equity", equity)
    risk_pct = _nonnegative_number("risk_pct", risk_pct)
    max_instrument_pct = _positive_number("max_instrument_pct", max_instrument_pct)
    stop_distance_pct = _nonnegative_number("stop_distance_pct", stop_distance_pct)
    round_trip_cost_pct = _nonnegative_number("round_trip_cost_pct", round_trip_cost_pct)
    min_notional = _nonnegative_number("min_notional", min_notional)

    lev = int(dynamic_leverage_ceiling(
        trend_strength, annualized_volatility,
        exchange_max=exchange_max, runtime_cap=runtime_cap,
    ))

    risk_budget = equity * risk_pct
    total_loss_pct = stop_distance_pct + round_trip_cost_pct
    if total_loss_pct <= 0:
        return StrictSizingResult(0.0, 0.0, lev, risk_budget, 0.0, lev,
                                  "invalid_cost_or_stop_estimate")
    if risk_budget <= 0:
        return StrictSizingResult(0.0, 0.0, lev, risk_budget, 0.0, lev,
                                  "non_positive_risk_budget")

    kelly = strict_half_kelly(
        net_returns, min_obs=min_obs, shrink=shrink,
        max_fraction_of_equity=max_fraction_of_equity, max_leverage=float(lev),
    )
    if kelly["reason"] != "ok" or kelly["fraction"] <= 0:
        return StrictSizingResult(0.0, 0.0, lev, risk_budget, kelly["fraction"],
                                  lev, kelly["reason"])

    risk_notional = risk_budget / total_loss_pct
    kelly_notional = kelly["fraction"] * equity
    cap_notional = equity * max_instrument_pct
    leverage_notional = equity * lev
    notional = min(risk_notional, kelly_notional, cap_notional, leverage_notional)

    if notional < min_notional:
        return StrictSizingResult(0.0, 0.0, lev, risk_budget, kelly["fraction"],
                                  lev, "below_minimum_notional")

    margin_required = notional / lev
    return StrictSizingResult(notional, margin_required, lev, risk_budget,
                              kelly["fraction"], lev, "ok")
