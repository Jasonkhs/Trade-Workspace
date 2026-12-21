"""回测指标、归因与对账。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .helpers import _market_returns


def segment_performance(
    nav: pd.Series,
    segments: dict[str, tuple],
    *,
    annual_days: int = 365,
) -> pd.DataFrame:
    """按“收益所属区间”切分业绩，保留段前 NAV 锚点，避免漏掉段内首日收益。

    参数 ``segments`` 用**bar 日期区间**表示（含首尾 bar）：
    ``r(T) = nav(T)/nav(T-1) - 1`` 属于 bar ``T-1`` 的持有区间，故取
    ``r.index > bar_start`` 且 ``r.index <= bar_end + 1 天``。
    例：OOS bar 区间 ``2025-01-01..2025-12-31`` → 收益日 ``2025-01-02..2026-01-01``，
    恰 365 个；2024 闰年 → 366 个。不重不漏。

    ``vol = std(daily, ddof=0)*sqrt(annual_days)``；
    ``sharpe = mean(daily)/std(daily)*sqrt(annual_days)``（不是 ann_return/vol）；
    ``annualized_return = (1+total)^(annual_days/n_returns)-1`` 另列。
    """

    nav = nav.astype(float).sort_index()
    if nav.empty:
        return pd.DataFrame()
    tz = nav.index.tz
    returns = nav.pct_change()
    rows: dict[str, dict] = {}
    for name, (start, end) in segments.items():
        start_ts = (
            pd.Timestamp(start, tz="UTC") if tz is not None else pd.Timestamp(start)
        )
        end_ts = pd.Timestamp(end, tz="UTC") if tz is not None else pd.Timestamp(end)
        anchor_index = nav.index[nav.index <= start_ts]
        anchor = (
            float(nav.loc[anchor_index[-1]])
            if len(anchor_index)
            else float(nav.iloc[0])
        )
        mask = (returns.index > start_ts) & (
            returns.index <= end_ts + pd.Timedelta(days=1)
        )
        window = returns[mask].dropna()
        if window.empty or anchor <= 0:
            continue
        anchor_when = anchor_index[-1] if len(anchor_index) else nav.index[0]
        # 把段前锚点并入净值曲线，high-watermark 才包含初始 100，避免漏掉首日回撤。
        curve = pd.concat(
            [
                pd.Series([anchor], index=pd.DatetimeIndex([anchor_when])),
                anchor * (1.0 + window).cumprod(),
            ]
        )
        total = float(curve.iloc[-1] / anchor - 1.0)
        std = float(window.std(ddof=0))
        mean = float(window.mean())
        vol = std * float(np.sqrt(annual_days))
        sharpe = mean / std * float(np.sqrt(annual_days)) if std > 0 else np.nan
        annualized = (
            (1.0 + total) ** (annual_days / len(window)) - 1.0 if total > -1 else np.nan
        )
        rows[name] = {
            "total_return": total,
            "annualized_return": annualized,
            "vol": vol,
            "sharpe": sharpe,
            "max_drawdown": float((curve / curve.cummax() - 1.0).min()),
            "n_returns": len(window),
            "start_anchor": str(anchor_index[-1].date()) if len(anchor_index) else None,
        }
    return pd.DataFrame(rows).T


def _risk_summary(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    eigs = [
        row.get("min_eigenvalue_after")
        for row in rows
        if row.get("min_eigenvalue_after") is not None
    ]
    return {
        "n": len(rows),
        "degraded": int(sum(1 for row in rows if row.get("degraded"))),
        "min_eigenvalue": float(min(eigs)) if eigs else None,
        "clipped": int(sum(1 for row in rows if row.get("eigen_clipped"))),
    }


def _metrics(
    ledger: pd.DataFrame, positions: pd.DataFrame, panels: dict, params: dict
) -> dict:
    nav = ledger["nav"].astype(float)
    if nav.empty or nav.iloc[0] <= 0:
        return {
            "total_return": 0.0,
            "nav_final": float(nav.iloc[-1]) if len(nav) else 0.0,
        }
    returns = nav.pct_change().dropna()
    days = max((nav.index[-1] - nav.index[0]).days, 1)
    total_return = float(nav.iloc[-1] / nav.iloc[0] - 1.0)
    annual_days = float(params["annualization_days"])
    annual_return = float((1.0 + total_return) ** (annual_days / days) - 1.0)
    volatility = float(returns.std(ddof=0) * np.sqrt(annual_days))
    sharpe = (
        float((annual_return - float(params["risk_free_rate"])) / volatility)
        if volatility > 0
        else 0.0
    )
    drawdown = nav / nav.cummax() - 1.0
    max_drawdown = float(drawdown.min())
    calmar = float(annual_return / abs(max_drawdown)) if max_drawdown < 0 else 0.0
    weekly = nav.resample("7D").last().pct_change().dropna()
    market = _market_returns(panels["close"], params).reindex(returns.index).fillna(0.0)
    market_var = float(np.var(market))
    beta = float(np.cov(returns, market)[0, 1] / market_var) if market_var > 0 else 0.0
    correlation = float(returns.corr(market)) if len(returns) > 2 else 0.0
    years = max(days / annual_days, 1e-9)
    return {
        "total_return": total_return,
        "annualized_return": annual_return,
        "annualized_volatility": volatility,
        "sharpe": sharpe,
        "max_drawdown": max_drawdown,
        "calmar": calmar,
        "weekly_win_rate": float((weekly > 0).mean()) if len(weekly) else 0.0,
        "turnover_annualized": float(ledger["turnover"].sum() / years),
        "avg_gross_leverage": float(ledger["gross_leverage"].mean()),
        "beta_to_market": beta,
        "correlation_to_market": correlation,
        "fees_total": float(ledger["fees"].sum()),
        "slippage_total": float(ledger["slippage"].sum()),
        "impact_total": float(ledger["impact"].sum()),
        "funding_pnl_total": float(ledger["funding_pnl"].sum()),
        "delist_cost_total": float(ledger["delist_cost"].sum()),
        "nav_final": float(nav.iloc[-1]),
        "n_days": len(nav),
        "avg_positions": float(positions.ne(0).sum(axis=1).mean()),
        "n_trades": int((ledger["trades"] > 0).sum()),
        "halted": bool(ledger["halted"].iloc[-1]),
    }


def _period_costs(
    ledger: pd.DataFrame, left: pd.Timestamp, right: pd.Timestamp
) -> dict:
    """取出 [left, right) 期间的交易/资金费率/退市成本（不含 right 行的下一期成交）。"""

    window = ledger.loc[left:right]
    if len(window) > 1:
        window = window.iloc[:-1]
    nav_start = float(ledger.loc[left, "nav"])
    return {
        "fees": float(window["fees"].sum()) / nav_start,
        "slippage": float(window["slippage"].sum()) / nav_start,
        "impact": float(window["impact"].sum()) / nav_start,
        "funding": float(window["funding_pnl"].sum()) / nav_start,
        "delist": float(window["delist_cost"].sum()) / nav_start,
    }


def _attribution(
    ledger: pd.DataFrame,
    positions: pd.DataFrame,
    panels: dict,
    periods: list[dict],
    risk_cache: dict,
) -> pd.DataFrame:
    """因子归因（市场/规模/板块/动量/alpha/成本/资金费率）并与净值对账。"""

    keys = [
        "market",
        "size",
        "sector",
        "momentum",
        "alpha",
        "fees",
        "slippage",
        "impact",
        "funding",
        "delist",
        "drift_residual",
    ]
    components = {key: 0.0 for key in keys}
    calendar = [p for p in periods if not p.get("skipped") and p.get("exec_date")]
    if len(calendar) < 2:
        components["total"] = float(
            ledger["nav"].iloc[-1] / ledger["nav"].iloc[0] - 1.0
        )
        return pd.DataFrame(
            [
                {"component": key, "contribution": float(value)}
                for key, value in components.items()
            ]
        )

    execution = [pd.Timestamp(p["exec_date"], tz="UTC") for p in calendar]
    decisions = [pd.Timestamp(p["date"], tz="UTC") for p in calendar]
    close = panels["close"].ffill()
    symbols = panels["symbols"]
    ridge = 1e-6

    for index in range(len(execution) - 1):
        left, right = execution[index], execution[index + 1]
        decision = decisions[index]
        if left not in positions.index or right not in positions.index:
            continue
        weights = positions.loc[left].reindex(symbols).fillna(0.0)
        asset_returns = (close.loc[right] / close.loc[left] - 1.0).reindex(symbols)
        valid = asset_returns.replace([np.inf, -np.inf], np.nan).notna()
        if int(valid.sum()) < 5:
            continue
        gross_return = float((weights * asset_returns.fillna(0.0)).sum())

        period = {key: 0.0 for key in keys}
        factor_total = 0.0
        risk = risk_cache.get(decision, {})
        exposures = risk.get("exposures")
        if exposures is not None and not exposures.empty:
            usable = [
                column
                for column in exposures.index
                if column in valid.index and bool(valid[column])
            ]
            if usable:
                matrix = exposures.loc[usable].to_numpy(dtype=float)
                vector = asset_returns.loc[usable].to_numpy(dtype=float)
                gram = matrix.T @ matrix + ridge * np.eye(matrix.shape[1])
                factor_returns = np.linalg.solve(gram, matrix.T @ vector)

                weight_vector = (
                    weights.reindex(usable).fillna(0.0).to_numpy(dtype=float)
                )
                exposure_total = weight_vector @ matrix
                for factor_position, name in enumerate(exposures.columns):
                    value = float(
                        exposure_total[factor_position]
                        * factor_returns[factor_position]
                    )
                    if name == "market":
                        period["market"] += value
                    elif name == "size":
                        period["size"] += value
                    elif name == "momentum":
                        period["momentum"] += value
                    elif str(name).startswith("sector:"):
                        period["sector"] += value
                factor_total = sum(
                    period[key] for key in ("market", "size", "sector", "momentum")
                )
        period["alpha"] = gross_return - factor_total

        costs = _period_costs(ledger, left, right)
        period["fees"] -= costs["fees"]
        period["slippage"] -= costs["slippage"]
        period["impact"] -= costs["impact"]
        period["funding"] += costs["funding"]
        period["delist"] -= costs["delist"]
        period_net = float(ledger.loc[right, "nav"] / ledger.loc[left, "nav"] - 1.0)
        explained = sum(
            value for key, value in period.items() if key != "drift_residual"
        )
        period["drift_residual"] = period_net - explained
        for key in keys:
            components[key] += period[key]

    total = float(ledger["nav"].iloc[-1] / ledger["nav"].iloc[0] - 1.0)
    accounted_total = sum(value for key, value in components.items() if key != "total")
    components["drift_residual"] += total - accounted_total
    components["total"] = total
    return pd.DataFrame(
        [
            {"component": key, "contribution": float(value)}
            for key, value in components.items()
        ]
    )


def _attribution_gap(attribution: pd.DataFrame, total_return: float) -> dict:
    total = attribution.loc[attribution["component"] == "total", "contribution"]
    parts = attribution.loc[attribution["component"] != "total", "contribution"]
    gap = float(total.iloc[0] - parts.sum()) if len(total) else float("nan")
    return {
        "gap": gap,
        "ok": bool(abs(gap) < 1e-9),
        "total_return": float(total_return),
    }


def _reconcile(ledger: pd.DataFrame) -> dict:
    """非事件日的 ``pnl_settlement`` 应为 0：检验独立价格盈亏与现金/持仓记账一致。"""

    settled = ledger.loc[~ledger["event"], "pnl_settlement"].abs()
    events = ledger.loc[ledger["event"]]
    return {
        "max_abs_gap": float(settled.max()) if len(settled) else 0.0,
        "ok": bool(len(settled) == 0 or settled.max() < 1e-6),
        "n_days": len(ledger),
        "n_event_days": len(events),
        "event_pnl": float(events["pnl_settlement"].sum()) if len(events) else 0.0,
    }


# --------------------------------------------------------------------------- #
# 情景 helper：容量 / 敏感性 / 压力
# --------------------------------------------------------------------------- #
