"""Performance, risk, HHI concentration, Bailey-Lopez de Prado DSR, and F01-C gate evaluator."""

from __future__ import annotations

from decimal import Decimal
import math
from statistics import NormalDist
from typing import Any

from .backtest import BacktestResult
from .protocol import WALK_FORWARD_FOLDS

EULER_MASCHERONI = 0.5772156649015329
_STD_NORMAL = NormalDist(0.0, 1.0)


def compute_core_metrics(
    *,
    hourly_equity_dec: list[Decimal],
    daily_returns: list[float],
    daily_gross_turnover: list[float],
    daily_one_way_turnover: list[float],
    initial_capital: Decimal,
    total_cost_dec: Decimal,
    trade_count: int,
    margin_touch_count: int,
    max_gross_weight_observed: float,
    double_ledger_max_rel_err: float,
    double_ledger_passed: bool,
) -> dict[str, Any]:
    """Compute exact full-account net performance and risk metrics."""
    n_days = len(daily_returns)
    if n_days == 0 or not hourly_equity_dec:
        raise ValueError("empty return or equity series")

    init_f = float(initial_capital)
    final_eq_d = hourly_equity_dec[-1]
    final_eq_f = float(final_eq_d)
    total_ret = final_eq_f / init_f - 1.0
    years = n_days / 365.0
    cagr = (final_eq_f / init_f) ** (1.0 / years) - 1.0 if final_eq_f > 0.0 else -1.0

    # Hourly peak-to-trough max drawdown (strictly finer & more conservative than daily!)
    peak_h = init_f
    max_dd_hourly = 0.0
    for eq_d in hourly_equity_dec:
        v = float(eq_d)
        if v > peak_h:
            peak_h = v
        dd = (peak_h - v) / peak_h if peak_h > 0.0 else 0.0
        if dd > max_dd_hourly:
            max_dd_hourly = dd

    # Daily return statistics
    mean_d = sum(daily_returns) / n_days
    if n_days > 1:
        var_d = sum((r - mean_d) ** 2 for r in daily_returns) / (n_days - 1)
        std_d = math.sqrt(max(0.0, var_d))
    else:
        std_d = 0.0
    ann_vol = std_d * math.sqrt(365.0)
    sharpe_daily = mean_d / std_d if std_d > 0.0 else 0.0
    sharpe_ann = sharpe_daily * math.sqrt(365.0)

    downside_sq = [min(0.0, r) ** 2 for r in daily_returns]
    downside_dev = math.sqrt(sum(downside_sq) / n_days) * math.sqrt(365.0)
    sortino_ann = (mean_d * 365.0) / downside_dev if downside_dev > 0.0 else 0.0

    calmar = cagr / max_dd_hourly if max_dd_hourly > 0.0 else 0.0

    # Higher moments for DSR
    if std_d > 0.0 and n_days >= 4:
        m3 = sum(((r - mean_d) / std_d) ** 3 for r in daily_returns) / n_days
        m4 = sum(((r - mean_d) / std_d) ** 4 for r in daily_returns) / n_days
    else:
        m3 = 0.0
        m4 = 3.0

    avg_gross_to = (
        sum(daily_gross_turnover) / len(daily_gross_turnover)
        if daily_gross_turnover
        else 0.0
    )
    avg_one_way_to = (
        sum(daily_one_way_turnover) / len(daily_one_way_turnover)
        if daily_one_way_turnover
        else 0.0
    )

    return {
        "eval_days": n_days,
        "eval_years": round(years, 6),
        "initial_capital_usdt": f"{initial_capital:.8f}",
        "final_equity_usdt": f"{final_eq_d:.8f}",
        "net_pnl_usdt": f"{(final_eq_d - initial_capital):.8f}",
        "total_cost_usdt": f"{total_cost_dec:.8f}",
        "total_return_pct": round(total_ret * 100.0, 6),
        "net_annualized_return_pct": round(cagr * 100.0, 6),
        "max_drawdown_hourly_pct": round(max_dd_hourly * 100.0, 6),
        "annualized_volatility_pct": round(ann_vol * 100.0, 6),
        "sharpe_daily": round(sharpe_daily, 8),
        "sharpe_annualized": round(sharpe_ann, 6),
        "sortino_annualized": round(sortino_ann, 6),
        "calmar_ratio": round(calmar, 6),
        "skewness": round(m3, 6),
        "kurtosis_non_excess": round(m4, 6),
        "daily_avg_gross_turnover_pct": round(avg_gross_to * 100.0, 6),
        "daily_avg_one_way_turnover_pct": round(avg_one_way_to * 100.0, 6),
        "trade_count": trade_count,
        "margin_touch_count": margin_touch_count,
        "max_gross_weight_observed": round(max_gross_weight_observed, 6),
        "double_ledger_max_rel_err": double_ledger_max_rel_err,
        "double_ledger_passed": double_ledger_passed,
    }


def metrics_from_result(result: BacktestResult) -> dict[str, Any]:
    """Compute core metrics directly from a BacktestResult."""
    return compute_core_metrics(
        hourly_equity_dec=result.hourly_equity_dec,
        daily_returns=result.daily_returns,
        daily_gross_turnover=result.daily_gross_turnover,
        daily_one_way_turnover=result.daily_one_way_turnover,
        initial_capital=result.config.initial_capital,
        total_cost_dec=result.total_cost_dec,
        trade_count=result.trade_count,
        margin_touch_count=result.margin_touch_count,
        max_gross_weight_observed=result.max_gross_weight_observed,
        double_ledger_max_rel_err=result.double_ledger_max_rel_err,
        double_ledger_passed=result.double_ledger_passed,
    )


def compute_fold_metrics(result: BacktestResult) -> list[dict[str, Any]]:
    """Compute per-fold OOS metrics with 24h boundary embargo check."""
    out: list[dict[str, Any]] = []
    ts_to_hidx = {ts: idx for idx, ts in enumerate(result.hourly_ts)}
    dts_to_didx = {ts: idx for idx, ts in enumerate(result.daily_ts)}

    for fold in WALK_FORWARD_FOLDS:
        h_indices = [
            idx for ts, idx in ts_to_hidx.items() if fold.start_ms <= ts < fold.end_ms
        ]
        d_indices = [
            idx for ts, idx in dts_to_didx.items() if fold.start_ms <= ts < fold.end_ms
        ]
        if not h_indices or not d_indices:
            continue
        start_eq = (
            float(result.hourly_equity_dec[h_indices[0] - 1])
            if h_indices[0] > 0
            else float(result.config.initial_capital)
        )
        end_eq = float(result.hourly_equity_dec[h_indices[-1]])
        n_days = len(d_indices)
        years = n_days / 365.0
        tot_ret = end_eq / start_eq - 1.0
        cagr = (end_eq / start_eq) ** (1.0 / years) - 1.0 if end_eq > 0.0 else -1.0

        peak = start_eq
        mdd = 0.0
        for hi in h_indices:
            v = float(result.hourly_equity_dec[hi])
            if v > peak:
                peak = v
            dd = (peak - v) / peak if peak > 0.0 else 0.0
            if dd > mdd:
                mdd = dd

        fold_rets = [result.daily_returns[di] for di in d_indices]
        mean_r = sum(fold_rets) / n_days
        std_r = (
            math.sqrt(sum((r - mean_r) ** 2 for r in fold_rets) / (n_days - 1))
            if n_days > 1
            else 0.0
        )
        sharpe = (mean_r / std_r) * math.sqrt(365.0) if std_r > 0.0 else 0.0

        # Also report embargoed fold return excluding first 24h after fold boundary
        embargo_d_indices = d_indices[1:] if len(d_indices) > 1 else d_indices
        embargo_cum = 1.0
        for di in embargo_d_indices:
            embargo_cum *= 1.0 + result.daily_returns[di]

        out.append(
            {
                "fold_id": fold.fold_id,
                "start_utc": fold.start_utc,
                "end_utc": fold.end_utc,
                "days": n_days,
                "embargo_hours": fold.embargo_hours,
                "total_return_pct": round(tot_ret * 100.0, 6),
                "embargoed_return_pct": round((embargo_cum - 1.0) * 100.0, 6),
                "annualized_return_pct": round(cagr * 100.0, 6),
                "max_drawdown_hourly_pct": round(mdd * 100.0, 6),
                "sharpe_annualized": round(sharpe, 6),
            }
        )
    return out


def compute_pnl_attribution_and_hhi(
    symbol_pnl_dec: dict[str, Decimal],
) -> dict[str, Any]:
    """Rank symbols by realized net PnL and compute positive-PnL HHI concentration."""
    ranked = sorted(symbol_pnl_dec.items(), key=lambda kv: (-kv[1], kv[0]))
    pos_vals = [float(v) for _, v in ranked if v > Decimal("0")]
    pos_sum = sum(pos_vals)
    if pos_sum > 0.0:
        shares = [v / pos_sum for v in pos_vals]
        hhi = sum(s * s for s in shares)
        top1_share = shares[0]
        top3_share = sum(shares[:3])
        top5_share = sum(shares[:5])
    else:
        hhi = 0.0
        top1_share = 0.0
        top3_share = 0.0
        top5_share = 0.0

    return {
        "ranked_symbols": [
            {"inst_id": sym, "net_pnl_usdt": f"{val:.8f}"} for sym, val in ranked
        ],
        "positive_pnl_sum_usdt": round(pos_sum, 6),
        "positive_pnl_hhi": round(hhi, 6),
        "top1_positive_pnl_share": round(top1_share, 6),
        "top3_positive_pnl_share": round(top3_share, 6),
        "top5_positive_pnl_share": round(top5_share, 6),
        "top1_symbols": [sym for sym, _ in ranked[:1]],
        "top3_symbols": [sym for sym, _ in ranked[:3]],
        "top5_symbols": [sym for sym, _ in ranked[:5]],
    }


def compute_deflated_sharpe_ratio(
    candidate_daily_returns: dict[str, list[float]],
    *,
    annual_hurdle_rate: float = 0.0,
) -> dict[str, Any]:
    """Compute Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio across N >= 2 trials."""
    if len(candidate_daily_returns) < 2:
        return {
            "judgable": False,
            "reason": "requires >= 2 synchronous non-degenerate candidate daily return series",
            "n_trials": len(candidate_daily_returns),
            "results": {},
        }

    lengths = {len(v) for v in candidate_daily_returns.values()}
    if len(lengths) != 1 or next(iter(lengths)) < 4:
        return {
            "judgable": False,
            "reason": "candidate daily return series must have identical length >= 4",
            "n_trials": len(candidate_daily_returns),
            "results": {},
        }

    t_obs = next(iter(lengths))
    daily_hurdle = (1.0 + annual_hurdle_rate) ** (1.0 / 365.0) - 1.0

    stats: dict[str, tuple[float, float, float]] = {}
    for cid, rets in candidate_daily_returns.items():
        excess = [r - daily_hurdle for r in rets]
        mean_r = sum(excess) / t_obs
        var_r = sum((r - mean_r) ** 2 for r in excess) / (t_obs - 1)
        std_r = math.sqrt(max(0.0, var_r))
        if std_r <= 0.0:
            return {
                "judgable": False,
                "reason": f"degenerate zero-variance return series for {cid}",
                "n_trials": len(candidate_daily_returns),
                "results": {},
            }
        sr_d = mean_r / std_r
        skew = sum(((r - mean_r) / std_r) ** 3 for r in excess) / t_obs
        kurt = sum(((r - mean_r) / std_r) ** 4 for r in excess) / t_obs
        stats[cid] = (sr_d, skew, kurt)

    n_trials = len(stats)
    sr_vals = [v[0] for v in stats.values()]
    sr_mean = sum(sr_vals) / n_trials
    sr_var = sum((x - sr_mean) ** 2 for x in sr_vals) / (n_trials - 1)
    if sr_var <= 0.0:
        return {
            "judgable": False,
            "reason": "zero cross-trial Sharpe variance across candidates",
            "n_trials": n_trials,
            "results": {},
        }

    # Expected maximum daily Sharpe under N independent trials (BLdP 2014 Eq. 8)
    z1 = _STD_NORMAL.inv_cdf(1.0 - 1.0 / n_trials)
    z2 = _STD_NORMAL.inv_cdf(1.0 - 1.0 / (n_trials * math.e))
    sr_star_daily = math.sqrt(sr_var) * (
        (1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2
    )

    per_candidate: dict[str, dict[str, Any]] = {}
    for cid, (sr_d, skew, kurt) in stats.items():
        denom_inner = 1.0 - skew * sr_d + ((kurt - 1.0) / 4.0) * (sr_d * sr_d)
        if denom_inner <= 0.0:
            per_candidate[cid] = {
                "judgable": False,
                "sr_daily": round(sr_d, 8),
                "sr_star_daily": round(sr_star_daily, 8),
                "dsr": None,
            }
            continue
        se_sr = math.sqrt(denom_inner / (t_obs - 1))
        z_stat = (sr_d - sr_star_daily) / se_sr
        dsr = _STD_NORMAL.cdf(z_stat)
        per_candidate[cid] = {
            "judgable": True,
            "sr_daily": round(sr_d, 8),
            "sr_annualized": round(sr_d * math.sqrt(365.0), 6),
            "sr_star_daily": round(sr_star_daily, 8),
            "sr_star_annualized": round(sr_star_daily * math.sqrt(365.0), 6),
            "se_sr_daily": round(se_sr, 8),
            "z_stat": round(z_stat, 6),
            "dsr": round(dsr, 6),
        }

    return {
        "judgable": True,
        "n_trials": n_trials,
        "t_obs": t_obs,
        "annual_hurdle_rate": annual_hurdle_rate,
        "cross_trial_sr_daily_var": sr_var,
        "sr_star_daily": round(sr_star_daily, 8),
        "sr_star_annualized": round(sr_star_daily * math.sqrt(365.0), 6),
        "results": per_candidate,
    }


def evaluate_f01_c_gates(
    *,
    metrics_1x: dict[str, Any],
    metrics_2x: dict[str, Any],
    drop_top1_1x: dict[str, Any],
    drop_top1_2x: dict[str, Any],
    prefix_check: dict[str, Any],
    dsr_1x_entry: dict[str, Any] | None,
    dsr_2x_entry: dict[str, Any] | None,
) -> dict[str, Any]:
    """Evaluate all F01-C hard economic, risk, survivor-bias, and statistical gates."""
    checks = {
        "net_ann_1x_gt_4pct": metrics_1x["net_annualized_return_pct"] > 4.0,
        "net_ann_2x_gt_4pct": metrics_2x["net_annualized_return_pct"] > 4.0,
        "max_dd_1x_le_15pct": metrics_1x["max_drawdown_hourly_pct"] <= 15.0,
        "max_dd_2x_le_15pct": metrics_2x["max_drawdown_hourly_pct"] <= 15.0,
        "turnover_1x_le_20pct": metrics_1x["daily_avg_gross_turnover_pct"] <= 20.0,
        "turnover_2x_le_20pct": metrics_2x["daily_avg_gross_turnover_pct"] <= 20.0,
        "zero_margin_touch_1x": metrics_1x["margin_touch_count"] == 0,
        "zero_margin_touch_2x": metrics_2x["margin_touch_count"] == 0,
        "double_ledger_1x": bool(metrics_1x["double_ledger_passed"]),
        "double_ledger_2x": bool(metrics_2x["double_ledger_passed"]),
        "prefix_zero_diff": bool(prefix_check["passed"]),
        "drop_top1_1x_gt_4pct": drop_top1_1x["net_annualized_return_pct"] > 4.0,
        "drop_top1_2x_gt_4pct": drop_top1_2x["net_annualized_return_pct"] > 4.0,
        "dsr_1x_ge_095": bool(
            dsr_1x_entry
            and dsr_1x_entry.get("judgable")
            and dsr_1x_entry.get("dsr", 0.0) >= 0.95
        ),
        "dsr_2x_ge_095": bool(
            dsr_2x_entry
            and dsr_2x_entry.get("judgable")
            and dsr_2x_entry.get("dsr", 0.0) >= 0.95
        ),
    }
    failed = [k for k, v in checks.items() if not v]
    return {
        "all_passed": len(failed) == 0,
        "failed_gates": failed,
        "checks": checks,
    }
