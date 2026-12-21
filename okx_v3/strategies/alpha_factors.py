"""OHLCV alpha factors and point-in-time rolling IC weights."""
import numpy as np
import pandas as pd
from numbers import Integral, Real
if __package__ == "strategies":
    from indicators.factors import EPS, add_factor_columns, zscore as _zscore
else:
    from ..indicators.factors import EPS, add_factor_columns, zscore as _zscore

def build_factors(df: pd.DataFrame, expected_interval_ms=3_600_000) -> pd.DataFrame:
    """Build OHLCV factors using bar counts approximating named hour windows."""
    required = {"ts", "open", "high", "low", "close", "volume"}
    missing = required.difference(df.columns)
    if missing:
        raise ValueError(f"Missing OHLCV columns: {sorted(missing)}")
    x = df.copy()
    x = x.sort_values("ts", kind="mergesort")
    if x["ts"].duplicated().any():
        raise ValueError("ts must contain unique bar timestamps")
    ts_numeric = pd.to_numeric(x["ts"], errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(ts_numeric).all():
        parsed = pd.to_datetime(x["ts"], errors="coerce", utc=True)
        if parsed.isna().any():
            raise ValueError("ts must contain valid numeric or datetime timestamps")
        ts_numeric = parsed.astype("int64").to_numpy(dtype=float) / 1_000_000
    if (not isinstance(expected_interval_ms, Integral) or isinstance(expected_interval_ms, bool)
            or expected_interval_ms <= 0):
        raise ValueError("expected_interval_ms must be a positive integer")
    def bars_for_hours(hours):
        return max(1, int(round(hours * 3_600_000 / expected_interval_ms)))

    if len(ts_numeric) > 1:
        deltas = np.diff(ts_numeric)
        if not np.allclose(deltas, expected_interval_ms, rtol=0, atol=0):
            raise ValueError("ts must be continuous at the configured bar interval")
    c, h, low, o, v = x.close.astype(float), x.high.astype(float), x.low.astype(float), x.open.astype(float), x.volume.astype(float)
    ohlcv = pd.concat([o, h, low, c, v], axis=1).to_numpy(dtype=float)
    if not np.isfinite(ohlcv).all() or (ohlcv[:, :4] <= 0).any() or (v < 0).any():
        raise ValueError("OHLCV values must be finite; prices positive and volume non-negative")
    if (h < pd.concat([o, c], axis=1).max(axis=1)).any() or (low > pd.concat([o, c], axis=1).min(axis=1)).any() or (h < low).any():
        raise ValueError("OHLC values are internally inconsistent")
    bars_3h, bars_6h = bars_for_hours(3), bars_for_hours(6)
    bars_12h, bars_24h = bars_for_hours(12), bars_for_hours(24)
    bars_48h, bars_72h = bars_for_hours(48), bars_for_hours(72)
    bars_240h = bars_for_hours(240)
    named_windows = [bars_3h, bars_6h, bars_12h, bars_24h, bars_48h, bars_72h, bars_240h]
    if any(left >= right for left, right in zip(named_windows, named_windows[1:])):
        raise ValueError(
            "bar interval is too coarse to preserve distinct factor windows; "
            "use a smaller interval"
        )
    add_factor_columns(
        x, c, h, low, o, v, bars_3h=bars_3h, bars_6h=bars_6h,
        bars_12h=bars_12h, bars_24h=bars_24h, bars_48h=bars_48h,
        bars_72h=bars_72h,
    )
    for f in RAW_FACTOR_COLS:
        x["z_"+f] = _zscore(x[f], window=bars_240h)
    return x

RAW_FACTOR_COLS = [
    "mom_6h", "mom_24h", "mom_72h", "trend_ema", "reversal_3h",
    "vol_adj_mom", "close_location", "candle_body",
    "volume_surprise", "range_expansion"
]
FACTOR_COLS = ["z_"+c for c in RAW_FACTOR_COLS]

def execution_aligned_forward_return(open_prices, horizon):
    """Return signal-close labels for entry open[t+1] and exit open[t+h+1]."""
    if not isinstance(horizon, Integral) or isinstance(horizon, bool) or horizon < 1:
        raise ValueError("horizon must be a positive integer")
    prices = pd.to_numeric(pd.Series(open_prices), errors="coerce")
    values = prices.to_numpy(dtype=float)
    if not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError("open prices must be finite and positive")
    return prices.shift(-(horizon + 1)) / prices.shift(-1) - 1

def _spearman(a, b):
    ar = pd.Series(a).rank(method="average").to_numpy()
    br = pd.Series(b).rank(method="average").to_numpy()
    if np.std(ar) < EPS or np.std(br) < EPS:
        return np.nan
    return float(np.corrcoef(ar, br)[0, 1])


def _capped_simplex_weights(values, upper=0.25):
    """Normalize nonnegative scores to sum to one without exceeding upper."""
    scores = pd.Series(values, dtype=float).replace([np.inf, -np.inf], np.nan).fillna(0).clip(lower=0)
    if not len(scores):
        return scores
    if upper * len(scores) < 1.0 - EPS:
        raise ValueError("upper weight cap is too small for the number of factors")
    if scores.sum() <= EPS:
        return pd.Series(1.0 / len(scores), index=scores.index)

    weights = pd.Series(0.0, index=scores.index)
    remaining = 1.0
    active = scores[scores > 0].index
    while len(active):
        active_scores = scores.loc[active]
        proposal = active_scores / active_scores.sum() * remaining
        capped = proposal[proposal > upper + EPS].index
        if not len(capped):
            weights.loc[active] = proposal
            break
        weights.loc[capped] = upper
        remaining -= upper * len(capped)
        active = active.difference(capped)
    # If all positive-scored factors hit the cap, distribute any remainder
    # evenly across zero-scored factors (or all factors as a numerical fallback).
    remainder = 1.0 - float(weights.sum())
    if remainder > EPS:
        available = weights[weights < upper - EPS].index
        if not len(available):
            raise ValueError("unable to distribute remaining factor weight")
        room = pd.Series(upper, index=available) - weights.loc[available]
        weights.loc[available] += room / room.sum() * remainder
    return weights

def rolling_ic_weights(frame: pd.DataFrame, horizon=6, lookback=720, min_obs=120,
                       max_weight=0.25):
    """
    Point-in-time IC weights. At bar t, only labels whose forward horizon ended
    by t are used. Each Spearman rank is calculated inside its trailing window,
    avoiding full-sample rank leakage. Weights are conservative and lagged.
    """
    x = frame.copy()
    if (not isinstance(horizon, Integral) or isinstance(horizon, bool)
            or not isinstance(lookback, Integral) or isinstance(lookback, bool)
            or not isinstance(min_obs, Integral) or isinstance(min_obs, bool)
            or horizon < 1 or lookback < 1 or min_obs < 2 or min_obs > lookback):
        raise ValueError("horizon/lookback must be positive and min_obs must be at least 2")
    if (isinstance(max_weight, bool) or not isinstance(max_weight, Real)
            or not np.isfinite(max_weight) or max_weight <= 0 or max_weight > 1):
        raise ValueError("max_weight must be in (0, 1]")
    required = {"open", *FACTOR_COLS}
    missing = required.difference(x.columns)
    if missing:
        raise ValueError(f"Missing factor columns: {sorted(missing)}")
    weights = pd.DataFrame(index=x.index, columns=FACTOR_COLS, dtype=float)
    ic_mean = pd.Series(index=x.index, dtype=float)
    alpha_ready = np.zeros(len(x), dtype=bool)
    fwd = execution_aligned_forward_return(x.open, horizon)
    for i in range(len(x)):
        label_end = i - horizon - 1
        start = max(0, label_end - lookback + 1)
        if label_end - start + 1 < min_obs:
            weights.iloc[i] = 1.0 / len(FACTOR_COLS)
            ic_mean.iloc[i] = 0.0
            continue
        vals = {}
        valid_counts = []
        for col in FACTOR_COLS:
            pair = pd.concat([x[col].iloc[start:label_end+1], fwd.iloc[start:label_end+1]], axis=1).dropna()
            valid_counts.append(len(pair))
            vals[col] = _spearman(pair.iloc[:,0], pair.iloc[:,1]) if len(pair) >= min_obs else np.nan
        alpha_ready[i] = all(count >= min_obs for count in valid_counts)
        ic = pd.Series(vals).fillna(0.0).clip(lower=0.0)
        w = _capped_simplex_weights(ic, upper=max_weight)
        weights.iloc[i] = w
        finite_ics = [value for value in vals.values() if np.isfinite(value)]
        ic_mean.iloc[i] = float(np.mean(finite_ics)) if finite_ics else 0.0
    weights = weights.fillna(1.0 / len(FACTOR_COLS))
    x["alpha_score"] = (x[FACTOR_COLS].fillna(0) * weights).sum(axis=1)
    x["alpha_confidence"] = ic_mean.fillna(0)
    x["alpha_ready"] = pd.Series(alpha_ready, index=x.index) & x[FACTOR_COLS].notna().all(axis=1)
    for col in FACTOR_COLS:
        x["w_"+col] = weights[col]
    return x

def make_alpha_frame(df, horizon=6, lookback=720, min_obs=120, max_weight=0.25,
                     expected_interval_ms=3_600_000):
    if (not isinstance(expected_interval_ms, Integral) or isinstance(expected_interval_ms, bool)
            or expected_interval_ms <= 0):
        raise ValueError("expected_interval_ms must be a positive integer")
    return rolling_ic_weights(
        build_factors(df, expected_interval_ms=expected_interval_ms), horizon=horizon, lookback=lookback,
        min_obs=min_obs, max_weight=max_weight,
    )
