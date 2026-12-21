"""组合优化：alpha − 风险 − 换手 − 1.5 次幂冲击 − 资金费率。

契约入口 ``optimize_portfolio`` 返回 ``{weights, status, diagnostics}``。处理原则：

- 冲击成本按「每美元滑点 = coef·sqrt(参与率)」计：
  总成本 = ``coef·|trade_usd|·sqrt(participipation)``，权重口径为
  ``coef·|Δw|^1.5·sqrt(NAV/ADV)``（``impact_exponent=0.5`` 作用在参与率上），与回测成交记账一致。
  换手惩罚 κ|Δw|，资金费率按持有期线性计入。
- 硬约束：美元中性、BTC Beta 中性、|w_i| ≤ max_weight、板块净暴露 ≤ max_sector_net、
  gross ≤ max_leverage、参与率 ``|Δw_i|·NAV ≤ rate·ADV_i``、无永续不可做空、换手上限。
- 上一期持仓里已退出币池的标的必须保留（只允许减仓/平仓），不得因不在候选集而消失。
- 不可行时按阶梯安全降级，并保留硬风险约束；绝不静默超限，最终兜底为“持有上期并降杠杆”。
"""

from __future__ import annotations

import copy
import warnings
from typing import Any

import numpy as np
import pandas as pd

DEFAULTS: dict[str, Any] = {
    "risk_aversion": 5.0,
    "turnover_penalty": 0.001,
    "max_weight": 0.05,
    "max_sector_net": 0.10,
    "max_leverage": 1.5,
    "participation_rate": 0.10,
    "max_turnover": 0.60,
    "alpha_scale": 0.01,
    "impact_coef": 1.0,
    "impact_exponent": 0.5,
    "funding_days": 7,
    "funding_scale": 1.0,
    "risk_horizon_days": 7,
    "neutrality": "dollar_beta",
    "solver": "CLARABEL",
    "weight_epsilon": 1e-6,
    "exit_close_penalty": 100.0,
    "feasibility_tol": 1e-6,
}

SOLVER_ORDER = ("CLARABEL", "SCS", "OSQP")


def default_config() -> dict:
    """返回优化器默认参数（深拷贝）。"""

    return copy.deepcopy(DEFAULTS)


def _params(config: dict | None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    user = (config or {}).get("optimize", {}) if isinstance(config, dict) else {}
    if isinstance(user, dict):
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key] = {**cfg[key], **copy.deepcopy(value)}
            else:
                cfg[key] = copy.deepcopy(value)
    return cfg


def _positive_semidefinite(matrix: np.ndarray, floor: float = 1e-12) -> np.ndarray:
    matrix = 0.5 * (matrix + matrix.T)
    try:
        eigenvalues, eigenvectors = np.linalg.eigh(matrix)
    except np.linalg.LinAlgError:  # pragma: no cover
        return np.eye(matrix.shape[0]) * max(floor, 1e-6)
    return (eigenvectors * np.clip(eigenvalues, floor, None)) @ eigenvectors.T


def _aligned_inputs(
    alpha: pd.Series,
    risk: dict,
    previous_weights: pd.Series,
    adv: pd.Series,
    shortable: pd.Series,
    sectors: pd.Series,
    funding: pd.Series,
) -> dict:
    """对齐所有输入到统一的 symbol 列表（含待平仓的上一期持仓）。"""

    alpha = pd.Series(alpha, dtype="float64").dropna()
    previous = pd.Series(previous_weights, dtype="float64").fillna(0.0)
    held = previous.index[previous.abs() > 1e-12]
    symbols = sorted(
        {str(symbol) for symbol in alpha.index} | {str(symbol) for symbol in held}
    )
    if not symbols:
        return {"symbols": [], "alpha": pd.Series(dtype=float)}

    covariance = risk.get("covariance", pd.DataFrame())
    beta = pd.Series(risk.get("beta", pd.Series(dtype=float)), dtype="float64")
    covariance = covariance.reindex(index=symbols, columns=symbols).fillna(0.0)
    diagonal = np.diag(covariance.to_numpy(dtype=float)).copy()
    finite = diagonal[np.isfinite(diagonal) & (diagonal > 0)]
    fallback_var = float(np.median(finite)) if finite.size else 1e-4
    diagonal = np.where((diagonal > 0) & np.isfinite(diagonal), diagonal, fallback_var)
    covariance_array = np.array(covariance.to_numpy(dtype=float), copy=True)
    np.fill_diagonal(covariance_array, diagonal)
    covariance_array = _positive_semidefinite(covariance_array)

    return {
        "symbols": symbols,
        "alpha": alpha.reindex(symbols).fillna(0.0).astype(float),
        "previous": previous.reindex(symbols).fillna(0.0).astype(float),
        "covariance": covariance_array,
        "beta": beta.reindex(symbols).fillna(0.0).astype(float),
        "adv": pd.to_numeric(adv.reindex(symbols), errors="coerce").astype(float),
        "shortable": shortable.reindex(symbols).fillna(False).astype(bool),
        "sector": sectors.reindex(symbols).fillna("UNKNOWN").astype(str),
        "funding": funding.reindex(symbols).fillna(0.0).astype(float),
        "held": {str(symbol) for symbol in held},
        "selected": {str(symbol) for symbol in alpha.index},
    }


def _liquidity_caps(
    adv_usd: pd.Series, nav: float, params: dict
) -> tuple[np.ndarray, np.ndarray]:
    """参与率上限（权重）与参与率系数 ``NAV/ADV``。"""

    ratio = params["participation_rate"] * adv_usd / max(float(nav), 1e-9)
    caps = ratio.fillna(0.0).clip(lower=0.0).to_numpy(dtype=float)
    scale = (
        adv_usd.replace(0.0, np.nan)
        .rdiv(float(nav))
        .replace([np.inf, -np.inf], np.nan)
        .fillna(0.0)
        .clip(lower=0.0, upper=1e3)
    )
    return caps, scale.to_numpy(dtype=float)


def _build_problem(
    data: dict,
    nav: float,
    params: dict,
    *,
    zero_alpha: bool = False,
):
    import cvxpy as cp

    symbols = data["symbols"]
    count = len(symbols)
    previous = data["previous"].to_numpy(dtype=float)
    weights = cp.Variable(count)
    delta = weights - previous

    covariance = data["covariance"] * float(params["risk_horizon_days"])
    alpha = data["alpha"].to_numpy(dtype=float) * float(params["alpha_scale"])
    if zero_alpha:
        alpha = np.zeros_like(alpha)
    beta = data["beta"].to_numpy(dtype=float)
    funding = data["funding"].to_numpy(dtype=float) * float(params["funding_days"])
    caps, participation_scale = _liquidity_caps(data["adv"], nav, params)
    exit_only = np.array(
        [
            symbol in data["held"] and symbol not in data["selected"]
            for symbol in symbols
        ],
        dtype=bool,
    )

    risk_term = 0.5 * float(params["risk_aversion"]) * cp.quad_form(weights, covariance)
    turnover_term = float(params["turnover_penalty"]) * cp.sum(cp.abs(delta))
    exponent = float(params["impact_exponent"])
    # 每美元滑点 = coef·参与率^{exp}，总成本 = coef·|Δw|·NAV·参与率^{exp}
    # 权重口径 = coef·|Δw|^{1+exp}·(NAV/ADV)^{exp}；默认 exp=0.5 即 sqrt(参与率)。
    impact_weight = np.power(participation_scale, exponent)
    impact_term = float(params["impact_coef"]) * cp.sum(
        cp.multiply(impact_weight, cp.power(cp.abs(delta), exponent + 1.0))
    )
    funding_term = cp.sum(cp.multiply(funding, weights)) * float(
        params["funding_scale"]
    )
    exit_penalty = 0.0
    if exit_only.any():
        # 退出币池的残余持仓没有 alpha，软惩罚促使其回到 0（不替代硬边界）。
        exit_penalty = float(params["exit_close_penalty"]) * cp.sum_squares(
            weights[exit_only]
        )

    objective = cp.Minimize(
        -alpha @ weights
        + risk_term
        + turnover_term
        + impact_term
        + funding_term
        + exit_penalty
    )

    constraints = [
        cp.abs(weights) <= float(params["max_weight"]),
        cp.sum(cp.abs(weights)) <= float(params["max_leverage"]),
        cp.abs(delta) <= caps,
    ]
    if params["neutrality"] in {"dollar_beta", "dollar"}:
        constraints.append(cp.sum(weights) == 0.0)
    if params["neutrality"] == "dollar_beta" and np.abs(beta).sum() > 0:
        constraints.append(beta @ weights == 0.0)

    sector_series = data["sector"]
    for name in sorted(sector_series.unique()):
        mask = (sector_series == name).to_numpy(dtype=float)
        sector_weights = cp.sum(cp.multiply(mask, weights))
        constraints.append(sector_weights <= float(params["max_sector_net"]))
        constraints.append(sector_weights >= -float(params["max_sector_net"]))

    not_shortable = (~data["shortable"]).to_numpy(dtype=bool)
    if not_shortable.any():
        constraints.append(weights[not_shortable] >= 0.0)

    # 退出币池的持仓只允许向 0 收缩，不能反向加仓；允许空头买回（不能固定 delta<=0）。
    for position in np.flatnonzero(exit_only):
        previous_value = float(previous[position])
        if previous_value >= 0:
            constraints.append(weights[position] >= 0.0)
            constraints.append(weights[position] <= previous_value)
        else:
            constraints.append(weights[position] <= 0.0)
            constraints.append(weights[position] >= previous_value)

    if params["max_turnover"] is not None:
        constraints.append(cp.sum(cp.abs(delta)) <= float(params["max_turnover"]))

    return cp.Problem(objective, constraints), weights, caps


def _solve(problem, params: dict) -> tuple[float, str]:
    """按候选求解器顺序求解，返回 (目标值, 状态)。"""

    solvers = [params["solver"], *SOLVER_ORDER]
    seen: set[str] = set()
    import cvxpy as cp

    installed = set(cp.installed_solvers())
    for solver in solvers:
        if solver in seen or solver not in installed:
            continue
        seen.add(solver)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                problem.solve(solver=solver, verbose=False)
        except (ValueError, RuntimeError, ArithmeticError):
            # 单个求解器失败不影响后续候选求解器
            continue
        if problem.status in {cp.OPTIMAL, cp.OPTIMAL_INACCURATE}:
            return float(problem.value), f"{solver}:{problem.status}"
    return float("nan"), f"failed:{problem.status}"


def _residuals(
    weights: np.ndarray,
    data: dict,
    nav: float,
    params: dict,
    caps: np.ndarray,
) -> dict:
    """求解后的硬约束残差（用于诊断与降级判定）。"""

    previous = data["previous"].to_numpy(dtype=float)
    delta = weights - previous
    sector = data["sector"]
    sector_residual = 0.0
    for name in sector.unique():
        exposure = float(weights[(sector == name).to_numpy(dtype=bool)].sum())
        limit = float(params["max_sector_net"])
        sector_residual = max(sector_residual, exposure - limit, -exposure - limit)
    not_shortable = (~data["shortable"]).to_numpy(dtype=bool)
    short_violation = (
        float(max(0.0, -weights[not_shortable].min())) if not_shortable.any() else 0.0
    )
    exit_only = np.array(
        [
            symbol in data["held"] and symbol not in data["selected"]
            for symbol in data["symbols"]
        ],
        dtype=bool,
    )
    exit_violation = 0.0
    for position in np.flatnonzero(exit_only):
        previous_value = float(previous[position])
        value = float(weights[position])
        if previous_value >= 0:
            exit_violation = max(exit_violation, -value, value - previous_value)
        else:
            exit_violation = max(exit_violation, value, previous_value - value)
    return {
        "dollar_neutral": float(abs(weights.sum())),
        "beta_neutral": float(
            abs(float(np.dot(data["beta"].to_numpy(dtype=float), weights)))
        ),
        "max_weight": float(max(0.0, np.abs(weights).max() - params["max_weight"])),
        "gross": float(max(0.0, np.abs(weights).sum() - params["max_leverage"])),
        "sector_net": float(max(0.0, sector_residual)),
        "participation": float(max(0.0, (np.abs(delta) - caps).max())),
        "turnover": float(
            max(0.0, np.abs(delta).sum() - (params["max_turnover"] or np.inf))
        ),
        "shortability": short_violation,
        "exit_only": float(max(0.0, exit_violation)),
        "finite": bool(np.isfinite(weights).all()),
    }


def _fallback_weights(data: dict, params: dict, reason: str) -> tuple[pd.Series, str]:
    """兜底：原样持有上期持仓（零成交），不缩放以避免新增违规交易。

    零成交天然满足参与率、换手与可做空约束；若上期本身偏离中性/杠杆上限，
    残差会在诊断中逐项列出，status 明确标为不可行，绝不冒充可行。
    """

    return data["previous"].copy().astype(float), reason


def _violated(residuals: dict, tolerance: float) -> bool:
    keys = (
        "dollar_neutral",
        "beta_neutral",
        "max_weight",
        "gross",
        "sector_net",
        "participation",
        "turnover",
        "shortability",
        "exit_only",
    )
    return any(residuals[key] > tolerance for key in keys) or not residuals["finite"]


def optimize_portfolio(
    alpha: pd.Series,
    risk: dict,
    previous_weights: pd.Series,
    adv: pd.Series,
    shortable: pd.Series,
    sectors: pd.Series,
    funding: pd.Series,
    nav: float,
    config: dict | None,
) -> dict:
    """求解带成本与约束的组合权重，返回 ``weights`` / ``status`` / ``diagnostics``。"""

    params = _params(config)
    data = _aligned_inputs(
        alpha, risk, previous_weights, adv, shortable, sectors, funding
    )
    symbols = data["symbols"]
    diagnostics: dict[str, Any] = {
        "solver": None,
        "objective": None,
        "degradation_steps": [],
        "n_symbols": len(symbols),
        "n_held": len(data.get("held", ())),
        "n_selected": len(data.get("selected", ())),
        "nav": float(nav),
        "params": {
            key: params[key]
            for key in (
                "risk_aversion",
                "max_weight",
                "max_sector_net",
                "max_leverage",
                "participation_rate",
                "max_turnover",
                "neutrality",
            )
        },
    }
    if not symbols:
        return {
            "weights": pd.Series(dtype=float),
            "status": "empty",
            "diagnostics": {**diagnostics, "reason": "no_symbols"},
        }
    if not np.isfinite(nav) or nav <= 0:
        weights = pd.Series(0.0, index=symbols, name="weight")
        return {
            "weights": weights,
            "status": "fallback_zero",
            "diagnostics": {**diagnostics, "reason": "invalid_nav"},
        }

    caps = np.zeros(len(symbols))
    # 只允许两种显式求解模式：完整目标 / 零 alpha 的纯降风险；
    # 两者都保留全部硬约束（含换手上限）。不会为了让求解通过而删约束。
    attempts = (("full", False), ("derisk_only", True))
    for attempt, (mode, zero_alpha) in enumerate(attempts):
        try:
            problem, variable, caps = _build_problem(
                data, float(nav), params, zero_alpha=zero_alpha
            )
            objective, status = _solve(problem, params)
        except Exception as error:  # noqa: BLE001 - 求解器异常兜底，单期失败只记录降级
            diagnostics["degradation_steps"].append(
                {"attempt": attempt, "mode": mode, "error": repr(error)}
            )
            continue
        if variable.value is None:
            diagnostics["degradation_steps"].append(
                {
                    "attempt": attempt,
                    "mode": mode,
                    "status": status,
                    "reason": "no_solution",
                }
            )
            continue
        candidate = np.asarray(variable.value, dtype=float).reshape(-1)
        residuals = _residuals(candidate, data, float(nav), params, caps)
        diagnostics["solver"] = status
        diagnostics["objective"] = objective
        if not _violated(residuals, float(params["feasibility_tol"])):
            series = pd.Series(candidate, index=symbols, name="weight")
            series = series.where(series.abs() >= float(params["weight_epsilon"]), 0.0)
            diagnostics.update(
                feasible=True,
                execution_policy=mode,
                alpha_mode="full" if not zero_alpha else "zero",
                constraint_residuals=residuals,
                active_turnover_cap=params["max_turnover"] is not None,
            )
            if zero_alpha:
                diagnostics["degradation_steps"].append(
                    {"attempt": attempt, "mode": mode, "reason": "zero_alpha_derisk"}
                )
            return {
                "weights": series.astype(float),
                "status": "optimal" if not zero_alpha else "feasible_derisk_only",
                "diagnostics": diagnostics,
            }
        diagnostics["degradation_steps"].append(
            {
                "attempt": attempt,
                "mode": mode,
                "status": status,
                "reason": "hard_constraint_violation",
                "residuals": residuals,
            }
        )

    # 最终兜底：零成交、原样持有上期持仓。它满足参与率/换手/可做空（无新交易），
    # 但若上期本身偏离中性或杠杆上限，残差逐项保留并以 infeasible 状态返回。
    weights, reason = _fallback_weights(data, params, "fallback_hold_previous")
    residuals = _residuals(
        weights.to_numpy(dtype=float), data, float(nav), params, caps
    )
    diagnostics.update(
        feasible=not _violated(residuals, float(params["feasibility_tol"])),
        execution_policy="hold_no_trade",
        alpha_mode="zero",
        constraint_residuals=residuals,
    )
    diagnostics["degradation_steps"].append(
        {
            "attempt": "fallback",
            "mode": "hold_no_trade",
            "reason": reason,
            "residuals": residuals,
        }
    )
    return {
        "weights": weights.astype(float),
        "status": "infeasible_hold_previous",
        "diagnostics": diagnostics,
    }
