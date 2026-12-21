"""Convert alpha scores into candidate directions; risk engine must approve sizing."""
from dataclasses import dataclass
import math
from numbers import Real

from .alpha_factors import make_alpha_frame

@dataclass
class Signal:
    instrument: str
    direction: int  # +1 long, -1 short, 0 flat
    score: float
    reason: str


def _validated_thresholds(long_threshold, short_threshold):
    if (isinstance(long_threshold, bool) or not isinstance(long_threshold, Real)
            or isinstance(short_threshold, bool) or not isinstance(short_threshold, Real)):
        raise ValueError("thresholds must be numeric")
    long_threshold, short_threshold = float(long_threshold), float(short_threshold)
    if (not math.isfinite(long_threshold) or not math.isfinite(short_threshold)
            or short_threshold >= long_threshold):
        raise ValueError("thresholds must be finite and short_threshold < long_threshold")
    return long_threshold, short_threshold

def generate_signal(instrument, alpha_score, long_threshold=0.35, short_threshold=-0.35,
                    alpha_ready=False):
    """Convert one alpha score into a {-1, 0, +1} signal.

    alpha_ready gates directional output and defaults to False (fail-closed).
    A caller must pass True only when the score comes from a pipeline whose
    factor and lagged-IC history has warmed up, matching the gate enforced by
    generate_factor_signals.
    """
    try:
        score = float(alpha_score)
    except (TypeError, ValueError) as exc:
        raise ValueError("alpha_score must be numeric") from exc
    if not math.isfinite(score):
        raise ValueError("alpha_score must be finite")
    long_threshold, short_threshold = _validated_thresholds(long_threshold, short_threshold)
    if not isinstance(alpha_ready, bool) or not alpha_ready:
        return Signal(instrument, 0, score, "factor_warmup")
    if score >= long_threshold:
        return Signal(instrument, 1, score, "factor_long")
    if score <= short_threshold:
        return Signal(instrument, -1, score, "factor_short")
    return Signal(instrument, 0, score, "factor_below_threshold")


def generate_factor_signals(frame, horizon=6, lookback=720, min_obs=120,
                            long_threshold=0.35, short_threshold=-0.35,
                            max_weight=0.25, expected_interval_ms=3_600_000):
    """Build point-in-time factor scores and {-1, 0, +1} close-time signals.

    The backtest must apply these signals starting on the following bar.
    Scores remain flat until both factor warmup and lagged IC history are ready.
    """
    long_threshold, short_threshold = _validated_thresholds(long_threshold, short_threshold)
    result = make_alpha_frame(
        frame, horizon=horizon, lookback=lookback, min_obs=min_obs,
        max_weight=max_weight, expected_interval_ms=expected_interval_ms,
    )
    ready = result["alpha_ready"] & result["alpha_score"].map(math.isfinite)
    result["signal"] = 0
    result.loc[ready & (result["alpha_score"] >= long_threshold), "signal"] = 1
    result.loc[ready & (result["alpha_score"] <= short_threshold), "signal"] = -1
    result["signal"] = result["signal"].astype("int64")
    result["signal_reason"] = "factor_warmup"
    result.loc[ready, "signal_reason"] = "factor_below_threshold"
    result.loc[ready & (result["signal"] == 1), "signal_reason"] = "factor_long"
    result.loc[ready & (result["signal"] == -1), "signal_reason"] = "factor_short"
    return result
