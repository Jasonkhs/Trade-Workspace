"""Reproducible, cost-aware multi-instrument research report.

This is a fixed-rule holdout evaluation, not an estimate of the probability
that a strategy will be profitable in live trading.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from backtest.backtest_engine import run_signal_backtest
from backtest.data_loader import align_funding_events_to_bars, load_ohlcv_csv
from backtest.data_paths import dated_data_dir, latest_dataset
from backtest.performance import summarize
from risk.risk_sizing import size_position
from strategies.ahr999 import compute_ahr999
from strategies.trend_following import generate_signals


def _verify_artifact(path: Path, manifest: dict) -> None:
    record = next((row for row in manifest.get("artifacts", []) if row.get("file") == path.name), None)
    if record is None or hashlib.sha256(path.read_bytes()).hexdigest() != record.get("sha256"):
        raise ValueError(f"missing or modified data artifact: {path}")


def _daily_block_bootstrap(returns: np.ndarray, *, seed: int = 42,
                           draws: int = 2000, block_days: int = 7) -> dict:
    """Bootstrap contiguous daily blocks to preserve short-range dependence."""
    if len(returns) < 30:
        return {"status": "insufficient_daily_observations", "daily_observations": len(returns)}
    rng = np.random.default_rng(seed)
    n = len(returns)
    samples = np.empty(draws)
    for k in range(draws):
        starts = rng.integers(0, n, size=(n + block_days - 1) // block_days)
        indices = np.concatenate([(s + np.arange(block_days)) % n for s in starts])[:n]
        samples[k] = returns[indices].mean()
    return {
        "status": "descriptive_only",
        "daily_observations": n,
        "block_days": block_days,
        "bootstrap_draws": draws,
        "mean_daily_return_ci95": [float(np.quantile(samples, 0.025)),
                                   float(np.quantile(samples, 0.975))],
        "bootstrap_fraction_mean_positive": float(np.mean(samples > 0)),
        "interpretation": "Conditional uncertainty for this fixed historical sample; not live-system success probability. Selection and regime uncertainty are not covered.",
    }


def _btc_ahr_gate(hourly_bars: pd.DataFrame, ahr_dir: Path) -> tuple[pd.DataFrame, dict]:
    manifest = json.loads((ahr_dir / "metadata_1H.json").read_text(encoding="utf-8"))
    path = ahr_dir / "BTC-USDT_1H.csv"
    _verify_artifact(path, manifest)
    history = load_ohlcv_csv(path, expected_interval_ms=3_600_000,
                             require_contiguous=True)
    history["day"] = history.ts // 86_400_000
    daily = history.groupby("day", sort=True).agg(
        ts=("ts", "min"), close=("close", "last"), count=("ts", "size"))
    daily = daily.loc[daily["count"] == 24, ["ts", "close"]].reset_index(drop=True)
    if len(daily) < 200 or not np.all(np.diff(daily.ts) == 86_400_000):
        raise ValueError("BTC spot daily Ahr999 warmup is incomplete")
    indicator = compute_ahr999(daily, "BTC-USDT", bars_per_day=1)
    indicator["effective_ts"] = indicator.ts + 86_400_000
    lookup = indicator[["effective_ts", "ahr999", "anti_ahr999", "ahr999_ready"]]
    out = pd.merge_asof(hourly_bars.sort_values("ts"), lookup,
                        left_on="ts", right_on="effective_ts", direction="backward")
    if not out.ahr999_ready.fillna(False).all():
        raise ValueError("BTC Ahr999 history does not cover every research bar")
    long_veto = (out.signal > 0) & (out.anti_ahr999 < 1 / 1.2)
    short_veto = (out.signal < 0) & (out.anti_ahr999 > 1 / 0.45)
    out.loc[long_veto | short_veto, "signal"] = 0
    return out, {"source": "BTC-USDT spot 1H resampled to complete UTC days",
                 "history_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                 "long_veto_bars": int(long_veto.sum()),
                 "short_veto_bars": int(short_veto.sum()),
                 "rule": "Ahr999 > 1.2 vetoes BTC longs; Ahr999 < 0.45 vetoes BTC shorts. Anti-Ahr999 is its reciprocal."}


def build_report(data_dir: str | Path, instruments: list[str], *, bar: str = "1H",
                 fast: int = 12, slow: int = 48, fee: float = 0.0005,
                 slippage: float = 0.0002, holdout_fraction: float = 0.40,
                 expected_funding_interval_hours: int | dict[str, int] = 8,
                 btc_ahr_dir: str | Path | None = None) -> dict:
    if not instruments or len(set(instruments)) != len(instruments):
        raise ValueError("instruments must be a nonempty unique list")
    if bar != "1H" or not 0 < holdout_fraction < 1:
        raise ValueError("report currently requires 1H bars and a valid holdout fraction")
    if not 0 <= fee < 1 or not 0 <= slippage < 1:
        raise ValueError("fee and slippage must be nonnegative fractions below one")
    intervals = (expected_funding_interval_hours if isinstance(expected_funding_interval_hours, dict)
                 else {inst: expected_funding_interval_hours for inst in instruments})
    if set(intervals) != set(instruments) or any(
        type(value) is not int or value not in (1, 2, 4, 6, 8) for value in intervals.values()
    ):
        raise ValueError("one verified funding interval is required per instrument")
    root = Path(data_dir)
    manifest = json.loads((root / f"metadata_{bar}.json").read_text(encoding="utf-8"))
    if manifest.get("bar") != bar or manifest.get("interval_ms") != 3_600_000:
        raise ValueError("data manifest interval mismatch")
    if manifest.get("source") != "OKX V5 public API":
        raise ValueError("data provenance is not verified OKX public API")
    legs = {}
    coverage = {}
    ahr_audit = None
    for inst in instruments:
        if not inst.endswith("-SWAP"):
            raise ValueError(f"funding-aware report currently supports SWAP only: {inst}")
        candle_path = root / f"{inst}_{bar}.csv"
        funding_path = root / f"funding_{inst}.csv"
        _verify_artifact(candle_path, manifest)
        _verify_artifact(funding_path, manifest)
        bars = load_ohlcv_csv(candle_path, expected_interval_ms=3_600_000,
                              require_contiguous=True)
        funding = pd.read_csv(funding_path)
        if funding.empty or len(funding) < 2:
            raise ValueError(f"insufficient actual funding history: {inst}")
        funding_times = pd.to_numeric(funding["fundingTime"], errors="raise").to_numpy(dtype="int64")
        if not np.all(np.diff(funding_times) == intervals[inst] * 3_600_000):
            raise ValueError(f"missing or variable funding settlement schedule: {inst}")
        bars = align_funding_events_to_bars(bars, funding)
        bars = bars.loc[bars.funding_rate.notna()].copy()
        if len(bars) < max(30 * 24, slow + 2):
            raise ValueError(f"insufficient funding-covered candles: {inst}")
        bars = generate_signals(bars, fast=fast, slow=slow)
        if inst == "BTC-USDT-SWAP" and btc_ahr_dir is not None:
            bars, ahr_audit = _btc_ahr_gate(bars, Path(btc_ahr_dir))
        result = run_signal_backtest(bars, fee_pct=fee,
                                     entry_slippage_pct=slippage,
                                     exit_slippage_pct=slippage,
                                     funding_rate_col="funding_rate")
        legs[inst] = result.set_index("ts")
        coverage[inst] = {"funding_events": len(funding),
                          "funding_covered_bars": len(result)}
    common = sorted(set.intersection(*(set(leg.index) for leg in legs.values())))
    if len(common) < 30 * 24:
        raise ValueError("insufficient common funding-covered history")
    if any(np.diff(common) != 3_600_000):
        raise ValueError("common timestamps contain gaps")
    leg_returns = pd.DataFrame({inst: leg.loc[common, "net_return"] for inst, leg in legs.items()})
    cut = int(len(leg_returns) * (1 - holdout_fraction))
    if cut < 1 or len(leg_returns) - cut < 30 * 24:
        raise ValueError("holdout needs at least 30 days")
    # The net-of-cost Kelly estimator sees only the training window. A
    # hypothetical 2% stop supplies a conservative notional ceiling; stop
    # execution is NOT simulated in this bar-based report.
    sizing = {}
    weights = {}
    for inst in instruments:
        train_returns = leg_returns[inst].iloc[:cut].to_numpy()
        vol = float(np.std(train_returns, ddof=1) * np.sqrt(8760))
        decision = size_position(
            train_returns, equity=1.0, trend_strength=0.5,
            annualized_volatility=vol, stop_distance_pct=0.02,
            round_trip_cost_pct=2 * (fee + slippage),
            max_instrument_pct=0.15, runtime_cap=1,
        )
        weights[inst] = decision.notional
        sizing[inst] = {"weight": decision.notional, "half_kelly_fraction":
                        decision.half_kelly_fraction, "reason": decision.reason,
                        "leverage_cap": decision.leverage}
    total_weight = sum(weights.values())
    if total_weight > 0.60:
        scale = 0.60 / total_weight
        weights = {inst: value * scale for inst, value in weights.items()}
        for inst in instruments:
            sizing[inst]["weight"] = weights[inst]
    portfolio = sum(leg_returns[inst] * weights[inst] for inst in instruments)
    if (portfolio <= -1).any():
        raise ValueError("portfolio equity would cross zero")
    train = portfolio.iloc[:cut]
    test = portfolio.iloc[cut:]
    daily_equity = (1 + test).groupby(test.index // 86_400_000).prod() - 1
    uncertainty = _daily_block_bootstrap(daily_equity.to_numpy())
    gross = pd.DataFrame({inst: legs[inst].loc[common, "position"].abs() * weights[inst]
                          for inst in instruments}).sum(axis=1)
    turnover = sum(legs[inst].loc[common, "position"].diff().abs().fillna(
        legs[inst].loc[common, "position"].abs()).sum() * weights[inst] for inst in instruments)
    execution_cost = sum(legs[inst].loc[common, "execution_cost"].sum() * weights[inst]
                         for inst in instruments)
    funding_cost = sum(legs[inst].loc[common, "funding_cost"].sum() * weights[inst]
                       for inst in instruments)
    per_instrument = {inst: summarize(legs[inst].loc[common, "net_return"].to_numpy(),
                                     periods_per_year=8760) for inst in instruments}
    execution_by_bar = sum(legs[inst].loc[common, "execution_cost"] * weights[inst]
                           for inst in instruments)
    stressed = portfolio - execution_by_bar  # doubles assumed fees and slippage
    holdout_without_best = {}
    for omitted in instruments:
        candidate = test - leg_returns[omitted].iloc[cut:] * weights[omitted]
        holdout_without_best[omitted] = summarize(candidate.to_numpy(), periods_per_year=8760)[
            "total_return"]
    stress_total = summarize(stressed.iloc[cut:].to_numpy(), periods_per_year=8760)[
        "total_return"]
    lower_bound_positive = (uncertainty.get("status") == "descriptive_only"
                            and uncertainty["mean_daily_return_ci95"][0] > 0)
    remove_one_positive = min(holdout_without_best.values()) > 0
    stress_positive = stress_total > 0
    return {
        "method": "fixed EMA 12/48 unless overridden; signal at close, fill next open; full-fill assumption",
        "data_source": manifest["source"],
        "manifest_fetched_at_utc": manifest.get("fetched_at_utc"),
        "instruments": instruments,
        "coverage": coverage,
        "fees_per_side": fee,
        "slippage_per_side": slippage,
        "actual_funding_used": True,
        "btc_ahr999_gate": ahr_audit,
        "funding_interval_hours_verified_in_file": intervals,
        "allocation": "half Kelly estimated on training net returns; 0.25 shrink; 2% hypothetical stop sizing cap; 1x leverage",
        "weights_frozen_at_holdout": sizing,
        "max_observed_gross_exposure": float(gross.max()),
        "total_notional_turnover_per_initial_equity": float(turnover),
        "execution_cost_sum_per_initial_equity": float(execution_cost),
        "signed_funding_cost_sum_per_initial_equity": float(funding_cost),
        "per_instrument_full_window_unweighted": per_instrument,
        "train": summarize(train.to_numpy(), periods_per_year=8760),
        "holdout": summarize(test.to_numpy(), periods_per_year=8760),
        "holdout_double_execution_cost": summarize(stressed.iloc[cut:].to_numpy(),
                                                     periods_per_year=8760),
        "holdout_remove_one_asset_total_return": holdout_without_best,
        "holdout_uncertainty": uncertainty,
        "evidence_checks": {
            "holdout_mean_daily_return_ci_lower_above_zero": lower_bound_positive,
            "double_execution_cost_holdout_positive": stress_positive,
            "every_remove_one_asset_holdout_positive": remove_one_positive,
        },
        "research_evidence_status": ("passes_limited_historical_checks" if
                                     lower_bound_positive and remove_one_positive and stress_positive
                                     else "insufficient"),
        "first_common_bar_utc": pd.to_datetime(common[0], unit="ms", utc=True).isoformat(),
        "last_common_bar_utc": pd.to_datetime(common[-1], unit="ms", utc=True).isoformat(),
        "holdout_start_utc": pd.to_datetime(test.index[0], unit="ms", utc=True).isoformat(),
        "confidence_assessment": "Unvalidated for live trading: one historical holdout, fixed universe, no trial-count correction, execution/impact/liquidation not modeled. No defensible single system confidence percentage.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", help="input snapshot; default latest data/YYYY-MM-DD/okx_1H")
    parser.add_argument("--instruments", nargs="+", default=[
        "BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP", "XRP-USDT-SWAP"])
    parser.add_argument("--output", help="report JSON; default data/YYYY-MM-DD/research_report.json")
    parser.add_argument("--funding-interval", action="append", default=[],
                        help="INST=hours for non-8h products; verify schedule from OKX")
    parser.add_argument("--btc-ahr-dir", help="hash-verified BTC-USDT spot 1H warmup directory")
    args = parser.parse_args()
    intervals = {inst: 8 for inst in args.instruments}
    for item in args.funding_interval:
        inst, sep, hours = item.partition("=")
        if not sep or inst not in intervals:
            parser.error("--funding-interval must be INST=hours for a selected instrument")
        intervals[inst] = int(hours)
    report = build_report(args.data_dir or latest_dataset("okx_1H"), args.instruments,
                          expected_funding_interval_hours=intervals,
                          btc_ahr_dir=args.btc_ahr_dir)
    output = Path(args.output) if args.output else dated_data_dir() / "research_report.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
