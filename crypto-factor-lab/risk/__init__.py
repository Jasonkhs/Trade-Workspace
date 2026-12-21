"""结构化风险模型：Σ = B F Bᵀ + Δ。

因子取市场(BTC Beta)、板块、规模(log 流通市值)、动量(30 日)四类；因子收益用
逐日截面（WLS/岭回归）估计，F 与 Δ 用 EWMA 加权，F 再做 Ledoit-Wolf 收缩。
协方差最终做特征值裁剪保证对称半正定（PSD）。

时间纪律：所有输入都来自 ``loader.get_table(table, date)``，即标签 T 当时已发布的
数据；收益序列 ``close`` 只取 ``date <= T`` 的行。风险模型用于 T 收盘后的下一次
调仓，执行仍由回测按 ``open[T+1]`` 处理，不把 close 当成交价。
"""

from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import Any

import numpy as np
import pandas as pd

from data.pit import PITDataLoader, normalize_dates

DEFAULTS: dict[str, Any] = {
    "lookback_days": 90,
    "min_obs": 30,
    "halflife_days": 45,
    "beta_window": 60,
    "market_symbols": ["BTCUSDT", "BTC", "ETHUSDT", "ETH"],
    "ridge_alpha": 1e-6,
    "shrinkage": "ledoit_wolf",
    "specific_shrink": 0.5,
    "variance_floor": 1e-8,
    "psd_floor": 1e-10,
    "sector_min_symbols": 5,
    "momentum_window": 30,
}


def default_config() -> dict:
    """返回风险模型默认参数（深拷贝，避免调用方修改模块状态）。"""

    return copy.deepcopy(DEFAULTS)


def _params(config: dict | None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    user = (config or {}).get("risk", {}) if isinstance(config, dict) else {}
    if isinstance(user, dict):
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key] = {**cfg[key], **copy.deepcopy(value)}
            else:
                cfg[key] = copy.deepcopy(value)
    return cfg


def _load_panels(loader: PITDataLoader, date: pd.Timestamp, lookback: int):
    """取截至 ``date`` 的价格/成交额/市值/板块面板（PIT 过滤后重建）。"""

    prices = loader.get_table("prices", date)
    market = loader.get_table("market", date)
    if prices.empty:
        raise ValueError(f"{date} 没有可用的价格数据，无法估计风险模型")

    prices = prices.drop_duplicates(["date", "symbol"], keep="last")
    close = prices.pivot(index="date", columns="symbol", values="close").sort_index()
    close = close.tail(int(lookback) + 1)
    volume = prices.pivot(index="date", columns="symbol", values="volume_usd").reindex(
        close.index
    )

    if market.empty:
        mcap = pd.DataFrame(np.nan, index=close.index, columns=close.columns)
        sector = pd.Series(dtype=object)
    else:
        market = market.drop_duplicates(["date", "symbol"], keep="last")
        mcap_daily = market.pivot(
            index="date", columns="symbol", values="circ_mcap"
        ).sort_index()
        mcap = mcap_daily.reindex(close.index).ffill().reindex(columns=close.columns)
        latest = market.sort_values("date").drop_duplicates("symbol", keep="last")
        sector = latest.set_index("symbol")["sector"].astype(object)

    return close, volume, mcap, sector


def _market_proxy(
    returns: pd.DataFrame, market_symbols: Iterable[str]
) -> tuple[pd.Series, str]:
    """优先用 BTC/ETH 收益作市场因子，否则退回截面等权均值。"""

    for symbol in market_symbols:
        if symbol in returns.columns and returns[symbol].notna().sum() >= 10:
            series = returns[symbol].dropna()
            if series.std() > 0:
                return series, symbol
    proxy = returns.mean(axis=1, skipna=True)
    return proxy, "equal_weight"


def _cross_z(frame: pd.DataFrame) -> pd.DataFrame:
    """逐行截面标准化（z-score），全 NaN 行保持 NaN。"""

    mean = frame.mean(axis=1)
    std = frame.std(axis=1, ddof=0).replace(0.0, np.nan)
    return frame.sub(mean, axis=0).div(std, axis=0)


def _rolling_beta(
    returns: pd.DataFrame, market: pd.Series, window: int, min_obs: int
) -> pd.DataFrame:
    """滚动市场 Beta：cov(r_i, r_m)/var(r_m)，用滚动矩手算以减少协方差矩阵开销。"""

    window = max(int(window), 2)
    min_obs = max(min(int(min_obs), window), 2)
    market_mean = market.rolling(window, min_periods=min_obs).mean()
    market_var = market.rolling(window, min_periods=min_obs).var()
    joint = returns.mul(market, axis=0)
    joint_mean = joint.rolling(window, min_periods=min_obs).mean()
    returns_mean = returns.rolling(window, min_periods=min_obs).mean()
    covariance = joint_mean.sub(returns_mean.mul(market_mean, axis=0), axis=0)
    beta = covariance.div(market_var.replace(0.0, np.nan), axis=0)
    return beta.replace([np.inf, -np.inf], np.nan)


def _ewma_cov(values: pd.DataFrame, halflife: float) -> pd.DataFrame:
    """EWMA 加权协方差（按时间衰减，最近样本权重最大）。"""

    frame = values.dropna(how="any")
    if len(frame) < 2:
        return pd.DataFrame(
            np.diag(np.full(frame.shape[1], np.nan)),
            index=frame.columns,
            columns=frame.columns,
        )
    decays = 0.5 ** (np.arange(len(frame))[::-1] / max(float(halflife), 1e-6))
    weights = decays / decays.sum()
    matrix = frame.to_numpy(dtype=float)
    mean = weights @ matrix
    centered = matrix - mean
    cov = (centered * weights[:, None]).T @ centered
    return pd.DataFrame(cov, index=frame.columns, columns=frame.columns)


def _shrink(cov: pd.DataFrame, method: str) -> tuple[pd.DataFrame, float]:
    """Ledoit-Wolf 收缩到单位阵缩放；失败时退回对角收缩。"""

    values = np.asarray(cov, dtype=float)
    n = values.shape[0]
    if n <= 1:
        return cov, 0.0
    if method == "ledoit_wolf":
        try:
            from sklearn.covariance import LedoitWolf

            model = LedoitWolf(assume_centered=False).fit(values)
            return pd.DataFrame(
                model.covariance_, index=cov.index, columns=cov.columns
            ), float(model.shrinkage_)
        except (
            ValueError,
            np.linalg.LinAlgError,
        ):  # pragma: no cover - 仅在数值异常时降级
            method = "diagonal"
    diag = np.diag(np.diag(values))
    target = np.trace(values) / n * np.eye(n)
    blended = 0.5 * diag + 0.5 * target
    return pd.DataFrame(blended, index=cov.index, columns=cov.columns), 0.5


def _psd_project(cov: pd.DataFrame, floor: float) -> tuple[pd.DataFrame, dict]:
    """对称化并裁剪负特征值，保证 PSD。"""

    values = np.asarray(cov, dtype=float)
    values = 0.5 * (values + values.T)
    try:
        eigvals, eigvecs = np.linalg.eigh(values)
    except np.linalg.LinAlgError:  # pragma: no cover - 数值异常兜底
        values = np.eye(values.shape[0]) * max(floor, 1e-6)
        return pd.DataFrame(values, index=cov.index, columns=cov.columns), {
            "min_eig_before": float("nan"),
            "min_eig_after": float(np.diag(values).min()),
            "eigen_clipped": True,
        }
    clipped = np.clip(eigvals, floor, None)
    projected = (eigvecs * clipped) @ eigvecs.T
    projected = 0.5 * (projected + projected.T)
    return pd.DataFrame(projected, index=cov.index, columns=cov.columns), {
        "min_eig_before": float(eigvals.min()) if eigvals.size else float("nan"),
        "min_eig_after": float(clipped.min()) if clipped.size else float("nan"),
        "eigen_clipped": bool(np.any(eigvals < floor)),
    }


def _degenerate(
    symbols: list[str], close: pd.DataFrame, params: dict, reason: str
) -> dict:
    """回归退化样本：对角协方差 + 零暴露，明确写诊断。"""

    returns = close.pct_change(fill_method=None).tail(max(int(params["min_obs"]), 5))
    variance = returns.var().reindex(symbols)
    fallback = float(pd.to_numeric(variance, errors="coerce").median())
    if not np.isfinite(fallback) or fallback <= 0:
        fallback = 1e-4
    variance = (
        pd.to_numeric(variance, errors="coerce")
        .fillna(fallback)
        .clip(lower=params["variance_floor"])
    )
    cov = pd.DataFrame(
        np.diag(variance.to_numpy(dtype=float)), index=symbols, columns=symbols
    )
    beta = pd.Series(1.0, index=symbols, name="beta")
    exposure = pd.DataFrame(0.0, index=symbols, columns=["market"])
    exposure["market"] = beta
    return {
        "covariance": cov,
        "exposures": exposure,
        "factor_covariance": pd.DataFrame(1e-4, index=["market"], columns=["market"]),
        "specific_variance": variance.rename("specific_variance"),
        "beta": beta,
        "factor_returns": pd.DataFrame(columns=["market"]),
        "market_returns": pd.Series(dtype=float),
        "diagnostics": {
            "degraded": True,
            "reason": reason,
            "n_obs": int(returns.shape[0]),
            "n_symbols": len(symbols),
            "market_proxy": "n/a",
            "shrinkage": 0.0,
            "min_eigenvalue": float(variance.min()),
            "psd": True,
        },
    }


def estimate_risk(
    loader: PITDataLoader,
    date: pd.Timestamp,
    symbols: list[str],
    config: dict | None,
) -> dict:
    """估计结构化风险模型，返回协方差、暴露、因子协方差、特质方差与诊断。"""

    params = _params(config)
    date = normalize_dates([date])[0]
    symbols = list(dict.fromkeys([str(symbol) for symbol in symbols]))
    if not symbols:
        raise ValueError("estimate_risk 需要至少一个 symbol")

    lookback = max(int(params["lookback_days"]), 10)
    close, _volume, mcap, sector = _load_panels(loader, date, lookback)
    returns = close.pct_change(fill_method=None).iloc[1:]
    available = [symbol for symbol in symbols if symbol in returns.columns]
    if len(available) == 0:
        return _degenerate(symbols, close, params, "no_return_history")

    returns = returns.reindex(columns=available)
    market_returns, proxy_name = _market_proxy(returns, params["market_symbols"])
    market_returns = market_returns.reindex(returns.index)
    window = int(params["beta_window"])
    min_obs = min(int(params["min_obs"]), max(len(returns) - 1, 1))

    beta_panel = _rolling_beta(returns, market_returns, window, min_obs)

    log_mcap = np.log(mcap.reindex(columns=available).where(mcap > 0))
    size_panel = _cross_z(log_mcap)
    momentum = close.reindex(columns=available).pct_change(
        int(params["momentum_window"])
    )
    momentum_panel = _cross_z(momentum)

    sector = sector.reindex(available).fillna("UNKNOWN").astype(str)
    sector_counts = sector.value_counts()
    sectors = [
        name
        for name, count in sector_counts.items()
        if count >= int(params["sector_min_symbols"])
    ]
    if not sectors:
        sectors = list(sector_counts.index[:1])
    sector_dummies = pd.DataFrame(
        {f"sector:{name}": (sector == name).astype(float) for name in sectors},
        index=available,
    )

    if beta_panel.dropna(how="all").empty:
        return _degenerate(symbols, close, params, "no_beta_history")

    factor_names = ["market", *sector_dummies.columns]
    # 无 PIT 市值（公开数据基线）时 size 暴露无法定义：显式移除，不用零列伪装。
    use_size = bool(np.isfinite(size_panel.to_numpy(dtype=float)).any())
    if use_size:
        factor_names.append("size")
    factor_names.append("momentum")
    dropped_factors = [] if use_size else ["size"]
    grid = returns.index
    beta_array = beta_panel.reindex(index=grid, columns=available).to_numpy(dtype=float)
    size_array = size_panel.reindex(index=grid, columns=available).to_numpy(dtype=float)
    momentum_array = momentum_panel.reindex(index=grid, columns=available).to_numpy(
        dtype=float
    )
    returns_array = returns.to_numpy(dtype=float)
    sector_array = sector_dummies.to_numpy(dtype=float)

    factor_returns, residual_frame = _factor_returns_and_residuals(
        returns_array,
        grid,
        available,
        beta_array,
        sector_array,
        size_array,
        momentum_array,
        factor_names,
        float(params["ridge_alpha"]),
        use_size=use_size,
    )
    if factor_returns.dropna(how="all").shape[0] < 3:
        return _degenerate(symbols, close, params, "insufficient_factor_history")

    # 最后一天的暴露用于组合风险；因子收益只用 T-1 及之前估计，避免同日自解释。
    exposures = pd.DataFrame(
        _design_matrix(
            beta_array,
            sector_array,
            size_array,
            momentum_array,
            len(grid) - 1,
            use_size=use_size,
        ),
        index=available,
        columns=factor_names,
    ).fillna(0.0)
    if float(exposures["market"].abs().sum()) == 0:
        return _degenerate(symbols, close, params, "zero_market_exposure")

    factor_cov, shrinkage = _shrink(
        _ewma_cov(factor_returns, params["halflife_days"]), params["shrinkage"]
    )

    betas = exposures["market"]
    design = exposures.to_numpy(dtype=float)
    structure = design @ factor_cov.to_numpy(dtype=float) @ design.T
    specific = (
        (residual_frame**2)
        .ewm(halflife=float(params["halflife_days"]))
        .mean()
        .ffill()
        .iloc[-1]
        .reindex(available)
    )
    median_specific = float(specific.median()) if specific.notna().any() else 1e-4
    shrink = float(params["specific_shrink"])
    specific = (
        specific.fillna(median_specific) * (1.0 - shrink) + median_specific * shrink
    )
    specific = specific.clip(lower=params["variance_floor"])

    covariance = pd.DataFrame(
        structure + np.diag(specific.to_numpy(dtype=float)),
        index=available,
        columns=available,
    )
    covariance, psd_info = _psd_project(covariance, float(params["psd_floor"]))

    full_cov = pd.DataFrame(
        np.diag(
            np.full(
                len(symbols), max(float(specific.median()), params["variance_floor"])
            )
        ),
        index=symbols,
        columns=symbols,
    )
    full_cov.loc[available, available] = covariance
    full_beta = pd.Series(0.0, index=symbols, name="beta")
    full_beta.loc[available] = betas.to_numpy(dtype=float)
    full_specific = pd.Series(
        max(float(specific.median()), params["variance_floor"]),
        index=symbols,
        name="specific_variance",
    )
    full_specific.loc[available] = specific.to_numpy(dtype=float)
    full_exposures = pd.DataFrame(0.0, index=symbols, columns=factor_names)
    full_exposures.loc[available, :] = exposures.to_numpy(dtype=float)

    diagnostics = {
        "degraded": False,
        "date": str(date.date()),
        "n_obs": int(factor_returns.shape[0]),
        "n_symbols": len(symbols),
        "n_factors": len(factor_names),
        "dropped_factors": list(dropped_factors),
        "market_proxy": proxy_name,
        "sectors": sectors,
        "shrinkage": float(shrinkage),
        "min_eigenvalue": float(psd_info["min_eig_before"]),
        "min_eigenvalue_after": float(psd_info["min_eig_after"]),
        "eigen_clipped": bool(psd_info["eigen_clipped"]),
        "psd": True,
        "specific_median": float(specific.median()),
        "beta_median": float(betas.median()),
        "beta_abs_max": float(betas.abs().max()),
    }

    return {
        "covariance": full_cov,
        "exposures": full_exposures,
        "factor_covariance": factor_cov,
        "specific_variance": full_specific,
        "beta": full_beta,
        "factor_returns": factor_returns,
        "market_returns": market_returns,
        "diagnostics": diagnostics,
    }


def _design_matrix(
    beta: np.ndarray,
    sector: np.ndarray,
    size: np.ndarray,
    momentum: np.ndarray,
    row: int,
    *,
    use_size: bool = True,
) -> np.ndarray:
    """第 ``row`` 天的暴露矩阵：[market, 板块哑变量..., (size), momentum]。"""

    columns = [beta[row], sector]
    if use_size:
        columns.append(size[row])
    columns.append(momentum[row])
    return np.column_stack(columns)


def _factor_returns_and_residuals(
    returns: np.ndarray,
    grid: pd.DatetimeIndex,
    symbols: list[str],
    beta: np.ndarray,
    sector: np.ndarray,
    size: np.ndarray,
    momentum: np.ndarray,
    factor_names: list[str],
    ridge: float,
    *,
    use_size: bool = True,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """逐日截面岭回归：r_t ≈ B_{t-1} f_t + ε_t，返回因子收益与残差面板。"""

    count, symbols_n = returns.shape
    factors_n = len(factor_names)
    coefficients: dict[pd.Timestamp, np.ndarray] = {}
    residuals = np.full((count, symbols_n), np.nan, dtype=float)
    ridge_eye = float(ridge) * np.eye(factors_n)

    for k in range(1, count):
        design = _design_matrix(beta, sector, size, momentum, k - 1, use_size=use_size)
        target = returns[k]
        valid = np.isfinite(target) & np.isfinite(design).all(axis=1)
        if int(valid.sum()) < factors_n + 2:
            continue
        matrix = design[valid]
        vector = target[valid]
        gram = matrix.T @ matrix + ridge_eye
        try:
            coeffs = np.linalg.solve(gram, matrix.T @ vector)
        except np.linalg.LinAlgError:  # pragma: no cover - 数值兜底
            coeffs = np.linalg.lstsq(matrix, vector, rcond=None)[0]
        coefficients[grid[k]] = coeffs
        residuals[k] = target - design @ coeffs

    factor_frame = pd.DataFrame.from_dict(
        coefficients, orient="index", columns=factor_names
    ).sort_index()
    residual_frame = pd.DataFrame(residuals, index=grid, columns=symbols)
    return factor_frame, residual_frame


def factor_exposures(
    loader: PITDataLoader, date: pd.Timestamp, symbols: list[str], config: dict | None
) -> pd.DataFrame:
    """只取因子暴露矩阵（供归因/报告复用，不重复估计协方差）。"""

    risk = estimate_risk(loader, date, symbols, config)
    return risk["exposures"]


def risk_contributions(weights: pd.Series, risk: dict) -> pd.DataFrame:
    """组合风险分解：边际风险贡献与占比（Σ 为日频协方差）。"""

    covariance = risk["covariance"]
    symbols = [symbol for symbol in weights.index if symbol in covariance.index]
    w = weights.reindex(symbols).fillna(0.0).to_numpy(dtype=float)
    cov = covariance.loc[symbols, symbols].to_numpy(dtype=float)
    variance = float(w @ cov @ w)
    if variance <= 0:
        return pd.DataFrame(
            {"weight": w, "marginal_risk": 0.0, "contribution": 0.0, "share": 0.0},
            index=symbols,
        )
    marginal = cov @ w
    contribution = w * marginal
    return pd.DataFrame(
        {
            "weight": w,
            "marginal_risk": marginal,
            "contribution": contribution,
            "share": contribution / variance,
        },
        index=symbols,
    )
