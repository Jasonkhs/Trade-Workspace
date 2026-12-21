"""Three-year long-only spot holdout study without swap funding assumptions."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.backtest_engine import run_signal_backtest
from backtest.data_loader import load_ohlcv_csv
from backtest.performance import summarize
from backtest.research_report import _btc_ahr_gate, _daily_block_bootstrap, _verify_artifact
from risk.risk_sizing import size_position
from strategies.trend_following import generate_signals


def _training_weights(returns, instruments, cut, *, with_audit=False):
    """Freeze weights at the tightest training-only Kelly/risk ceiling."""
    weights = {}
    audit = {}
    for inst in instruments:
        sample = returns[inst].iloc[:cut].to_numpy()
        decision = size_position(sample, 1.0, 0.5,
                                 float(np.std(sample, ddof=1) * np.sqrt(8760)),
                                 0.02, 0.0014, max_instrument_pct=0.15, runtime_cap=1)
        weights[inst] = decision.notional
        risk_cap = decision.risk_budget / (0.02 + 0.0014)
        ceilings = {"hypothetical_stop_risk_budget": risk_cap,
                    "half_kelly": decision.half_kelly_fraction,
                    "instrument_cap": 0.15,
                    "leverage_cap": float(decision.leverage)}
        audit[inst] = {"half_kelly_fraction": decision.half_kelly_fraction,
                       "risk_cap_fraction": risk_cap,
                       "binding_ceiling": min(ceilings, key=ceilings.get),
                       "sizing_reason": decision.reason}
    gross = sum(weights.values())
    if gross > 0.6:
        weights = {inst: value * 0.6 / gross for inst, value in weights.items()}
    return (weights, audit) if with_audit else weights


def _expanding_walk_forward(returns, instruments):
    """Three predeclared, disjoint 20% evaluation folds after expanding prefixes."""
    n = len(returns)
    boundaries = [int(n * fraction) for fraction in (0.4, 0.6, 0.8)] + [n]
    folds = []
    for start, end in zip(boundaries, boundaries[1:]):
        weights = _training_weights(returns, instruments, start)
        scored = sum(returns[inst].iloc[start:end] * weights[inst] for inst in instruments)
        folds.append({
            "train_bars": start,
            "start_utc": pd.to_datetime(returns.index[start], unit="ms", utc=True).isoformat(),
            "end_utc": pd.to_datetime(returns.index[end - 1], unit="ms", utc=True).isoformat(),
            "weights": weights,
            "metrics": summarize(scored.to_numpy(), periods_per_year=8760),
        })
    return folds


def build_spot_report(data_dir, instruments=("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT"),
                      holdout_fraction=0.4, strategy="ema"):
    if not instruments or len(set(instruments)) != len(instruments):
        raise ValueError("instruments must be a nonempty unique list")
    if strategy not in {"ema", "daily_regime", "daily_regime_only"}:
        raise ValueError("strategy must be ema, daily_regime or daily_regime_only")
    if not 0 < holdout_fraction < 1:
        raise ValueError("holdout_fraction must be in (0, 1)")
    root = Path(data_dir)
    manifest = json.loads((root / "metadata_1H.json").read_text(encoding="utf-8"))
    if manifest.get("bar") != "1H" or manifest.get("interval_ms") != 3_600_000:
        raise ValueError("requires verified 1H snapshot")
    if manifest.get("source") != "OKX V5 public API":
        raise ValueError("data provenance is not verified OKX public API")
    legs = {}
    ahr = None
    for inst in instruments:
        if not inst.endswith("-USDT") or inst.endswith("-SWAP"):
            raise ValueError("spot USDT instruments only")
        path = root / f"{inst}_1H.csv"
        _verify_artifact(path, manifest)
        bars = load_ohlcv_csv(path, expected_interval_ms=3_600_000, require_contiguous=True)
        if strategy in {"daily_regime", "daily_regime_only"}:
            from strategies.trend_following import generate_daily_regime_signals
            bars = generate_daily_regime_signals(bars, fast=12, slow=48, regime_days=200)
            if strategy == "daily_regime_only":
                bars["signal"] = bars["daily_regime_long"].astype(int)
        else:
            bars = generate_signals(bars, fast=12, slow=48)
        bars["signal"] = bars.signal.clip(lower=0)
        if inst == "BTC-USDT":
            # The first 200 complete UTC days are indicator warmup only.
            cutoff = int(bars.ts.iloc[0]) + 202 * 86_400_000
            early = bars.loc[bars.ts < cutoff].copy()
            early["signal"] = 0
            later, ahr = _btc_ahr_gate(bars.loc[bars.ts >= cutoff].copy(), root)
            bars = pd.concat([early, later], ignore_index=True).sort_values("ts")
        result = run_signal_backtest(bars, fee_pct=0.0005,
                                     entry_slippage_pct=0.0002,
                                     exit_slippage_pct=0.0002)
        legs[inst] = result.set_index("ts")
    common = sorted(set.intersection(*(set(x.index) for x in legs.values())))
    if len(common) < 3 * 365 * 24 or any(np.diff(common) != 3_600_000):
        raise ValueError("common complete spot history must exceed three years")
    returns = pd.DataFrame({inst: legs[inst].loc[common, "net_return"] for inst in instruments})
    cut = int(len(returns) * (1 - holdout_fraction))
    if cut < 150 or len(returns) - cut < 30 * 24:
        raise ValueError("training or holdout period is too short")
    weights, sizing_audit = _training_weights(returns, instruments, cut,
                                             with_audit=True)
    portfolio = sum(returns[inst] * weights[inst] for inst in instruments)
    holdout = portfolio.iloc[cut:]
    daily = (1 + holdout).groupby(holdout.index // 86_400_000).prod() - 1
    uncertainty = _daily_block_bootstrap(daily.to_numpy())
    extra_execution_cost = sum(legs[inst].loc[common, "execution_cost"] * weights[inst]
                               for inst in instruments)
    stressed = portfolio - extra_execution_cost
    remove_one = {inst: summarize((holdout - returns[inst].iloc[cut:] * weights[inst]).to_numpy(),
                                  periods_per_year=8760)["total_return"] for inst in instruments}
    holdout_stats = summarize(holdout.to_numpy(), periods_per_year=8760)
    half = len(holdout) // 2
    holdout_halves = {
        "first": summarize(holdout.iloc[:half].to_numpy(), periods_per_year=8760),
        "second": summarize(holdout.iloc[half:].to_numpy(), periods_per_year=8760),
    }
    holdout_per_asset = {
        inst: {
            "standalone_total_return": summarize(
                returns[inst].iloc[cut:].to_numpy(), periods_per_year=8760
            )["total_return"],
            "weight": weights[inst],
            "exposure_fraction": float(
                legs[inst].loc[common[cut:], "position"].abs().mean()
            ),
            "execution_cost_sum": float(
                legs[inst].loc[common[cut:], "execution_cost"].sum()
            ),
        } for inst in instruments
    }
    stress_stats = summarize(stressed.iloc[cut:].to_numpy(), periods_per_year=8760)
    holdout_execution_cost = sum(
        float(legs[inst].loc[common[cut:], "execution_cost"].sum()) * weights[inst]
        for inst in instruments
    )
    holdout_turnover = sum(
        float(legs[inst].loc[common, "position"].diff().abs().iloc[cut:].sum())
        * weights[inst] for inst in instruments
    )
    validation_criteria = {
        "holdout_return_positive": holdout_stats["total_return"] > 0,
        "block_bootstrap_lower_bound_positive": (
            uncertainty.get("status") == "descriptive_only"
            and uncertainty["mean_daily_return_ci95"][0] > 0
        ),
        "double_cost_return_positive": stress_stats["total_return"] > 0,
        "each_leave_one_asset_return_positive": min(remove_one.values()) > 0,
    }
    return {
        "kind": ("long_only_spot_fixed_ema_half_kelly_holdout" if strategy == "ema"
                 else "long_only_spot_fixed_strategy_half_kelly_holdout"),
        "strategy": strategy,
        "signal_rule": (
            "EMA 12/48 long and prior complete UTC daily close above trailing 200-day SMA"
            if strategy == "daily_regime" else
            "Prior complete UTC daily close above trailing 200-day SMA"
            if strategy == "daily_regime_only" else "EMA 12/48 long"
        ),
        "data_sha256": hashlib.sha256((root / "metadata_1H.json").read_bytes()).hexdigest(),
        "first_bar_utc": pd.to_datetime(common[0], unit="ms", utc=True).isoformat(),
        "last_bar_utc": pd.to_datetime(common[-1], unit="ms", utc=True).isoformat(),
        "holdout_start_utc": pd.to_datetime(holdout.index[0], unit="ms", utc=True).isoformat(),
        "bars": len(common), "instruments": list(instruments), "weights": weights,
        "sizing_audit": sizing_audit,
        "btc_ahr999_gate": ahr,
        "train": summarize(portfolio.iloc[:cut].to_numpy(), periods_per_year=8760),
        "holdout": holdout_stats,
        "holdout_halves": holdout_halves,
        "holdout_per_asset": holdout_per_asset,
        "holdout_execution_cost_weighted_sum": holdout_execution_cost,
        "holdout_turnover_weighted_sum": holdout_turnover,
        "holdout_double_execution_cost": stress_stats,
        "holdout_remove_one_asset_total_return": remove_one,
        "holdout_uncertainty": uncertainty,
        "expanding_walk_forward_40_60_80_pct": _expanding_walk_forward(
            returns, instruments
        ),
        "validation_criteria": validation_criteria,
        "confidence_assessment": {
            "historical_checks_passed": sum(validation_criteria.values()),
            "historical_checks_total": len(validation_criteria),
            "calibrated_live_success_probability": None,
            "independent_final_holdout_available": False,
            "interpretation": (
                "Descriptive historical evidence only; selection, execution and regime "
                "uncertainty prevent a calibrated live-system confidence score."
            ),
        },
        "research_evidence_status": (
            "exploratory_reused_holdout" if strategy != "ema" else
            "passes_limited_historical_checks" if all(validation_criteria.values()) else
            "insufficient_or_failed"
        ),
        "selection_warning": (
            "The historical holdout had been inspected before these strategy changes. "
            "Results are exploratory and cannot serve as independent final acceptance."
            if strategy != "ema" else None
        ),
        "survivorship_warning": (
            "The four instruments were selected from currently listed assets; "
            "delisted assets and point-in-time universe membership are not reconstructed."
        ),
        "limitations": "Full fills at next open, fixed costs, no order book or terminal liquidation cost; historical holdout is not live profitability probability.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--strategy", choices=("ema", "daily_regime", "daily_regime_only"), default="ema")
    args = parser.parse_args()
    report = build_spot_report(args.data_dir, strategy=args.strategy)
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(target)


if __name__ == "__main__":
    main()
