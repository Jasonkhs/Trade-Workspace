"""M04 研究对照。只返回统计指标，不产生订单或审批。"""

from __future__ import annotations

from math import copysign, sqrt

from .common import SPOT, Wire, require, statistic


def robust_kelly(
    mean: float,
    standard_error: float,
    variance: float,
    *,
    confidence_penalty: float = 1.0,
) -> Wire:
    """单资产近似 g(w)=wμ−w²σ²/2。均值向零收缩 z 倍标准误，随后取半。"""
    mean = statistic(mean, "mean")
    error = statistic(standard_error, "standard_error")
    variance = statistic(variance, "variance")
    penalty = statistic(confidence_penalty, "confidence_penalty")
    require(error >= 0 and penalty >= 0 and variance > 0, "kelly.input")
    bound = copysign(max(0.0, abs(mean) - penalty * error), mean)
    return {
        "full_kelly_weight": statistic(mean / variance, "kelly.full"),
        "fractional_kelly_weight": statistic(
            bound / (2 * variance), "kelly.robust_half"
        ),
        "penalty": penalty,
    }


def compare_candidates(
    candidates: list[list[float]],
    *,
    instruments: list[str],
    current: list[float],
    forecast: Wire,
    risk: Wire,
    gross_limit: float,
    net_limit: float,
    transaction_cost: float,
    holding_cost: float,
    risk_aversion: float,
) -> Wire:
    """比较同期限候选。毛收益扣双边换手与持有成本，净收益拒绝重复计费。"""
    from .validation import forecast_check, risk_check

    require(
        forecast["horizon"] == risk["horizon"]
        and forecast["instrument_ids"] == instruments
        and risk["instrument_ids"] == instruments,
        "research.horizon_or_order",
    )
    from .common import time

    cutoff = max((forecast["available_at"], risk["available_at"]), key=time)
    forecast_check(forecast, instruments, cutoff, cutoff)
    risk_check(
        risk,
        instruments,
        cutoff,
        cutoff,
        {"rule_horizon": "1h", "min_effective_samples": 2, "max_missing_ratio": "0.1"},
    )
    for item in (gross_limit, net_limit, transaction_cost, holding_cost, risk_aversion):
        require(statistic(item, "research.cost") >= 0, "research.negative_parameter")
    if forecast["return_definition"] == "simple_net_decimal_1h":
        require(transaction_cost == holding_cost == 0, "research.double_cost")
    size = len(instruments)
    require(len(current) == size, "research.current_dimension")
    current = [statistic(v, "current_weight") for v in current]
    evaluated = []
    for index, candidate in enumerate(candidates):
        require(len(candidate) == size, "research.candidate_dimension")
        weights = [statistic(v, "candidate_weight") for v in candidate]
        reasons = []
        if SPOT in instruments and weights[instruments.index(SPOT)] < 0:
            reasons.append("spot.short")
        if sum(abs(w) for w in weights) > gross_limit:
            reasons.append("gross_limit")
        if abs(sum(weights)) > net_limit:
            reasons.append("net_limit")
        if reasons:
            evaluated.append({"index": index, "reasons": reasons})
            continue
        mean = sum(
            w * r for w, r in zip(weights, forecast["expected_return"], strict=True)
        )
        variance = sum(
            weights[i] * weights[j] * risk["covariance"][i][j]
            for i in range(size)
            for j in range(size)
        )
        turnover = sum(abs(w - old) for w, old in zip(weights, current, strict=True))
        costs = transaction_cost * turnover + holding_cost * sum(
            abs(w) for w in weights
        )
        utility = mean - costs - risk_aversion * max(variance, 0) / 2
        evaluated.append(
            {
                "index": index,
                "weights": weights,
                "costs": costs,
                "volatility": sqrt(max(variance, 0)),
                "score": statistic(utility, "score"),
            }
        )
    feasible = [row for row in evaluated if "score" in row]
    return {
        "status": "research_only" if feasible else "no_feasible_candidate",
        "best": max(feasible, key=lambda row: row["score"]) if feasible else None,
        "evaluated": evaluated,
    }
