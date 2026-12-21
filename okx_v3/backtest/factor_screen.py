"""固定候选因子的时间切分筛查；只输出研究证据，不产生交易信号。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.data_loader import load_ohlcv_csv
from indicators.factors import zscore
from indicators.technical import atr, rsi
from strategies.alpha_factors import build_factors, execution_aligned_forward_return


# 方向在查看验证集前固定，避免按验证结果翻转符号。
CANDIDATES = {
    "z_mom_6h": 1,
    "z_mom_24h": 1,
    "z_mom_72h": 1,
    "z_trend_ema": 1,
    "z_reversal_3h": 1,
    "z_vol_adj_mom": 1,
    "z_close_location": 1,
    "z_candle_body": 1,
    "z_volume_surprise": 1,
    "z_range_expansion": 1,
    "z_rsi_reversal_14": 1,
    "z_low_atr_pct_14": 1,
}


def _segment_metrics(factor, forward_return, mask, *, direction, round_trip_cost,
                     signal_threshold, min_observations):
    """计算非重叠事件的 RankIC 和扣手续费、滑点后的收益摘要。"""
    values = pd.DataFrame({"factor": factor[mask], "return": forward_return[mask]}).dropna()
    if (len(values) < min_observations or values.factor.nunique() < 2
            or values["return"].nunique() < 2):
        return {"status": "insufficient_observations", "observations": len(values)}
    signed_factor = values.factor * direction
    rank_ic = float(signed_factor.corr(values["return"], method="spearman"))
    active = values.loc[signed_factor.abs() >= signal_threshold]
    if active.empty:
        return {"status": "no_active_events", "observations": len(values),
                "rank_ic": rank_ic, "trades": 0}
    exposure = np.sign(active.factor * direction)
    after_execution = exposure * active["return"] - round_trip_cost
    return {
        "status": "descriptive_only",
        "observations": len(values),
        "rank_ic": rank_ic,
        "trades": len(active),
        "mean_after_fee_slippage_per_trade": float(after_execution.mean()),
        "fraction_positive_after_fee_slippage": float((after_execution > 0).mean()),
    }


def screen_factors(frame, *, train_end_ms, valid_end_ms, horizon=6,
                   interval_ms=3_600_000, fee_per_side=0.0005,
                   slippage_per_side=0.0002, signal_threshold=0.35,
                   min_observations=30):
    """按固定训练/验证边界评估单标的候选，完全不读取验证结束后的标签。

    因子在收盘 t 可见，收益为开盘 t+1 至开盘 t+h+1。每隔 h+1 根抽样，
    避免同一标的的持有窗口重叠。输出不包含资金费与冲击成本，不能直接准入。
    """
    if (type(horizon) is not int or horizon < 1 or type(interval_ms) is not int
            or interval_ms < 1 or type(min_observations) is not int
            or min_observations < 2):
        raise ValueError("horizon, interval_ms and min_observations must be positive integers")
    if (type(train_end_ms) is not int or type(valid_end_ms) is not int
            or train_end_ms >= valid_end_ms):
        raise ValueError("train_end_ms must be before valid_end_ms")
    costs = (fee_per_side, slippage_per_side, signal_threshold)
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not np.isfinite(value) or value < 0 for value in costs):
        raise ValueError("fees, slippage and threshold must be finite and nonnegative")

    factors = build_factors(frame, expected_interval_ms=interval_ms).reset_index(drop=True)
    # 两个新假设只进入研究筛查，不改变现有策略的十因子权重。
    factors["z_rsi_reversal_14"] = zscore(
        50.0 - rsi(factors.close, period=14), window=240,
    )
    factors["z_low_atr_pct_14"] = zscore(
        -atr(factors.high, factors.low, factors.close, period=14) / factors.close,
        window=240,
    )
    timestamps = factors.ts.to_numpy(dtype="int64")
    forward_return = execution_aligned_forward_return(factors.open, horizon)
    # 精确排除标签跨越分段边界的样本；验证期后的行情只用于计算成熟标签。
    label_end = timestamps + (horizon + 1) * interval_ms
    nonoverlap = np.arange(len(factors)) % (horizon + 1) == 0
    train = nonoverlap & (timestamps < train_end_ms) & (label_end < train_end_ms)
    valid = nonoverlap & (timestamps >= train_end_ms) & (label_end < valid_end_ms)
    round_trip_cost = 2 * (fee_per_side + slippage_per_side)
    results = {}
    for name, direction in CANDIDATES.items():
        results[name] = {
            "declared_direction": direction,
            "train": _segment_metrics(
                factors[name], forward_return, train, direction=direction,
                round_trip_cost=round_trip_cost, signal_threshold=signal_threshold,
                min_observations=min_observations,
            ),
            "valid": _segment_metrics(
                factors[name], forward_return, valid, direction=direction,
                round_trip_cost=round_trip_cost, signal_threshold=signal_threshold,
                min_observations=min_observations,
            ),
        }
    return {
        "status": "research_only_no_order_approval",
        "candidate_trials": len(CANDIDATES),
        "train_end_ms": train_end_ms,
        "valid_end_ms": valid_end_ms,
        "horizon_bars": horizon,
        "nonoverlap_stride_bars": horizon + 1,
        "round_trip_fee_slippage_fraction": round_trip_cost,
        "limitations": ["funding_not_included", "market_impact_not_included",
                        "single_instrument_time_series_not_cross_sectional",
                        "universe_survivorship_not_resolved"],
        "factors": results,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="单标的已确认且连续的 1H OHLCV CSV")
    parser.add_argument("--train-end", default="2025-01-01", help="训练结束 UTC 日期")
    parser.add_argument("--valid-end", default="2026-01-01", help="验证结束 UTC 日期")
    parser.add_argument("--horizon", type=int, default=6)
    args = parser.parse_args(argv)
    train_end = int(pd.Timestamp(args.train_end, tz="UTC").timestamp() * 1000)
    valid_end = int(pd.Timestamp(args.valid_end, tz="UTC").timestamp() * 1000)
    frame = load_ohlcv_csv(args.csv, expected_interval_ms=3_600_000,
                           require_contiguous=True)
    report = screen_factors(frame, train_end_ms=train_end,
                            valid_end_ms=valid_end, horizon=args.horizon)
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
