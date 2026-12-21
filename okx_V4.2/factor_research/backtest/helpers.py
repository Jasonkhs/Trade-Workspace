"""回测辅助：默认配置、面板、目标权重、成本与成交记账。"""

from __future__ import annotations

import copy
from typing import Any

import numpy as np
import pandas as pd

from data.pit import PITDataLoader, latest_known_panel, meta_panel

DEFAULTS: dict[str, Any] = {
    "rebalance_days": 7,
    "execution_delay": 1,
    "fee_bps": 5.0,
    "slippage_bps": 5.0,
    "impact_coef": 1.0,
    "impact_exponent": 0.5,
    "initial_nav": 1_000_000.0,
    "maintenance_margin_ratio": 0.10,
    "liquidation_fee_bps": 50.0,
    "delist_liquidation_cost_bps": 100.0,
    "delist_recovery": "last_close",  # last_close | zero（真实场景重跑用）
    "adv_window": 30,
    "quantile": 0.20,
    "leg_gross": 0.50,
    "long_gross": 1.00,
    "min_trade_usd": 1.0,
    "annualization_days": 365,
    "market_symbols": ["BTCUSDT", "BTC", "ETHUSDT", "ETH"],
    "hedge_symbol": None,
    "risk_free_rate": 0.0,
}

SUPPORTED_METHODS = ("optimized", "long_short", "long_hedged", "long_only")

TRADE_COLUMNS = [
    "date",
    "decision_date",
    "symbol",
    "prev_weight",
    "target_weight",
    "weight_delta",
    "units_delta",
    "price",
    "notional_usd",
    "fee_usd",
    "impact_usd",
    "reason",
]

LEDGER_COLUMNS = [
    "date",
    "nav",
    "cash",
    "gross_notional",
    "net_notional",
    "gross_leverage",
    "net_leverage",
    "pnl_price",
    "pnl_settlement",
    "funding_pnl",
    "fees",
    "slippage",
    "impact",
    "delist_cost",
    "turnover",
    "trades",
    "n_positions",
    "stale_marks",
    "halted",
    "event",
]


def default_config() -> dict:
    """返回回测默认参数（深拷贝）。"""

    return copy.deepcopy(DEFAULTS)


def _params(config: dict | None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    user = (config or {}).get("backtest", {}) if isinstance(config, dict) else {}
    if isinstance(user, dict):
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key] = {**cfg[key], **copy.deepcopy(value)}
            else:
                cfg[key] = copy.deepcopy(value)
    return cfg


def _optimize_limits(config: dict | None) -> dict:
    section = (config or {}).get("optimize", {}) if isinstance(config, dict) else {}
    limits = {
        "max_weight": 0.05,
        "max_sector_net": 0.10,
        "max_leverage": 1.5,
        "participation_rate": 0.10,
    }
    if isinstance(section, dict):
        limits.update(section)
    return limits


# --------------------------------------------------------------------------- #
# 数据准备
# --------------------------------------------------------------------------- #


def _naive_ns(values) -> np.ndarray:
    """带时区时间 -> UTC 朴素 datetime64 数组。"""

    series = pd.to_datetime(values, utc=True)
    if isinstance(series, pd.Series):
        series = series.dt.tz_convert("UTC").dt.tz_localize(None)
    else:
        series = series.tz_convert("UTC").tz_localize(None)
    return series.to_numpy(dtype="datetime64[ns]")


def _prepare_panels(loader: PITDataLoader, params: dict) -> dict:
    """构造回测面板，并保证每个视图日只用当时已发布的版本。

    - 价格/成交额：同一 ``(date, symbol)`` 有多个发布版本时，按 ``available_at``
      到达顺序应用；面板第 d 行记录的是 d 时点已知的 d 日 bar，因此“T+8 才发布的
      T 日修订”不会回写历史成交，也不会进入当时尚未发布时的 ADV。
    - 板块：逐日取截至该日已发布的最新 market 记录（``available_at <= d``）。
    - 资金费率：按真实 00/08/16 事件归集，且只统计 ``available_at <= 标签`` 的事件。
    """

    bundle = loader.bundle
    prices = bundle.prices
    dates = pd.DatetimeIndex(sorted(prices["date"].unique()))
    symbols = sorted(prices["symbol"].unique().tolist())
    fields = ("open", "high", "low", "close", "volume_usd")
    shape = (len(dates), len(symbols))

    # 首次发布和后续修订使用相同的事件队列，不能提前装载尚未发布的初版。
    revisions = prices.sort_values("available_at", kind="stable")

    date_pos = {stamp: i for i, stamp in enumerate(dates)}
    symbol_pos = {symbol: i for i, symbol in enumerate(symbols)}
    current = {field: np.full(shape, np.nan, dtype=float) for field in fields}

    revision_date = revisions["date"].map(date_pos).to_numpy()
    revision_symbol = revisions["symbol"].map(symbol_pos).to_numpy()
    revision_avail = _naive_ns(revisions["available_at"])
    revision_values = {
        field: revisions[field].to_numpy(dtype=float) for field in fields
    }

    panels = {field: np.full(shape, np.nan, dtype=float) for field in fields}
    adv_values = np.full(shape, np.nan, dtype=float)
    date_ns = _naive_ns(dates)
    window = max(int(params["adv_window"]), 1)
    min_periods = min(5, window)
    pointer = 0
    total_revisions = len(revisions)

    for i in range(len(dates)):
        while pointer < total_revisions and revision_avail[pointer] <= date_ns[i]:
            position = int(revision_date[pointer])
            symbol = int(revision_symbol[pointer])
            for field in fields:
                current[field][position, symbol] = revision_values[field][pointer]
            pointer += 1
        for field in fields:
            panels[field][i] = current[field][i]
        start = max(0, i - window + 1)
        block = current["volume_usd"][start : i + 1]
        counts = np.sum(np.isfinite(block), axis=0)
        sums = np.nansum(block, axis=0)
        with np.errstate(invalid="ignore", divide="ignore"):
            mean = sums / counts
        adv_values[i] = np.where(counts >= min_periods, mean, np.nan)

    wide = {
        field: pd.DataFrame(panels[field], index=dates, columns=symbols)
        for field in fields
    }
    adv = pd.DataFrame(adv_values, index=dates, columns=symbols)
    funding = _funding_matrix(bundle, dates, symbols)

    # PIT 退市面板：同一 symbol 可能有多段（断档/改名），必须按日期取当时可见版本，
    # 不能用“最终版本”的 delisting_date 一次性判断。
    delist = meta_panel(
        bundle.meta,
        dates,
        symbols,
        ["delisting_date"],
        datetime_columns=("delisting_date",),
    )["delisting_date"]
    sector = latest_known_panel(
        bundle.market, ["sector"], dates, symbols, as_object=True
    )["sector"]

    return {
        "dates": dates,
        "symbols": symbols,
        "open": wide["open"],
        "high": wide["high"],
        "low": wide["low"],
        "close": wide["close"],
        "volume": wide["volume_usd"],
        "adv": adv,
        "funding": funding,
        "delist": delist,
        "sector": sector,
    }


def _funding_matrix(
    bundle, dates: pd.DatetimeIndex, symbols: list[str]
) -> pd.DataFrame:
    """把 8 小时结算事件按 bar_end 标签归集为当日费率之和。"""

    empty = pd.DataFrame(0.0, index=dates, columns=symbols)
    derivs = bundle.derivs
    if derivs.empty:
        return empty
    events = derivs.copy()
    events["label"] = events["date"].dt.ceil("1D")
    events = events.loc[events["label"].isin(dates)]
    events = events.loc[events["available_at"] <= events["label"]]
    if events.empty:
        return empty
    # 同一 settlement 事件的重复记录只结算一次（保留最新可见版本）。
    events = events.sort_values("available_at", kind="stable").drop_duplicates(
        ["date", "symbol"], keep="last"
    )
    grouped = events.groupby(["label", "symbol"])["funding_rate_8h"].sum()
    return grouped.unstack("symbol").reindex(index=dates, columns=symbols).fillna(0.0)


def _market_returns(close: pd.DataFrame, params: dict) -> pd.Series:
    returns = close.pct_change(fill_method=None)
    for symbol in params["market_symbols"]:
        if symbol in returns.columns and returns[symbol].notna().sum() > 5:
            return returns[symbol].dropna()
    return returns.mean(axis=1, skipna=True).dropna()


# --------------------------------------------------------------------------- #
# 目标权重
# --------------------------------------------------------------------------- #


def _baseline_targets(
    method: str,
    alpha: pd.Series,
    risk: dict,
    shortable: pd.Series,
    params: dict,
) -> tuple[pd.Series, dict]:
    """前后分位等权 / 纯多头 / 多头 + Beta 对冲三种基线。"""

    alpha = alpha.dropna()
    diagnostics: dict[str, Any] = {"skipped_not_shortable": []}
    if alpha.empty:
        return pd.Series(dtype=float), diagnostics
    count = max(1, int(np.floor(len(alpha) * float(params["quantile"]))))
    ranked = alpha.sort_values(ascending=False, kind="stable")
    top = list(ranked.index[:count])
    bottom = list(ranked.index[-count:])
    weights = pd.Series(0.0, index=alpha.index, dtype=float)

    if method == "long_short":
        leg = float(params["leg_gross"]) / count
        weights.loc[top] = leg
        weights.loc[bottom] = -leg
    elif method == "long_only":
        weights.loc[top] = float(params["long_gross"]) / count
    elif method == "long_hedged":
        weights.loc[top] = float(params["long_gross"]) / count
        beta = risk.get("beta", pd.Series(dtype=float)).reindex(alpha.index).fillna(0.0)
        portfolio_beta = float(weights @ beta)
        diagnostics["portfolio_beta_before_hedge"] = portfolio_beta
        hedge_symbol = _hedge_symbol(alpha.index, beta, params)
        if hedge_symbol is not None:
            hedge_beta = float(beta.get(hedge_symbol, 0.0))
            hedge_weight = -portfolio_beta / hedge_beta
            weights.loc[hedge_symbol] += hedge_weight
            diagnostics.update(
                hedge_mode="single_asset",
                hedge_symbol=hedge_symbol,
                hedge_weight=hedge_weight,
            )
        else:
            # 无 BTC 时用 beta 加权篮子：Σ h_i·β_i = -β_p，h_i = -β_p·β_i/Σβ²
            denominator = float((beta**2).sum())
            if denominator > 1e-12:
                weights = weights - portfolio_beta * beta / denominator
            diagnostics.update(
                hedge_mode="beta_weighted_basket",
                hedge_symbol=None,
                hedge_weight=float(
                    weights.loc[alpha.index].sum() - float(params["long_gross"])
                ),
            )
    else:  # pragma: no cover - 调用前已校验
        raise ValueError(f"未知基线方法 {method}")

    shorts = weights < 0
    if shorts.any():
        blocked = [
            symbol
            for symbol in weights.index[shorts]
            if not bool(shortable.get(symbol, False))
        ]
        if blocked:
            weights.loc[blocked] = 0.0
            diagnostics["skipped_not_shortable"] = blocked
    if method == "long_hedged":
        diagnostics["portfolio_beta_after_hedge"] = float(weights @ beta)
        diagnostics["hedge_effective"] = abs(
            diagnostics["portfolio_beta_after_hedge"]
        ) <= float(0.02 * max(abs(diagnostics["portfolio_beta_before_hedge"]), 1e-6))
    return weights, diagnostics


def _constraint_violations(
    weights: pd.Series,
    sectors: pd.Series,
    beta: pd.Series,
    limits: dict,
    previous: pd.Series | None = None,
    adv: pd.Series | None = None,
    nav: float | None = None,
) -> dict:
    """按 optimize 的硬约束逐项检查真实违规（基线也照报）。"""

    if weights.empty:
        return {
            "max_weight": 0.0,
            "gross": 0.0,
            "dollar_net": 0.0,
            "beta": 0.0,
            "sector_net": 0.0,
            "turnover": 0.0,
            "participation": 0.0,
        }
    sector_exposure = weights.groupby(
        sectors.reindex(weights.index).fillna("UNKNOWN")
    ).sum()
    violations = {
        "max_weight": float(max(0.0, weights.abs().max() - limits["max_weight"])),
        "gross": float(max(0.0, weights.abs().sum() - limits["max_leverage"])),
        "dollar_net": float(abs(weights.sum())),
        "beta": float(abs(float(weights @ beta.reindex(weights.index).fillna(0.0)))),
        "sector_net": float(
            max(0.0, sector_exposure.abs().max() - limits["max_sector_net"])
        ),
        "turnover": 0.0,
        "participation": 0.0,
    }
    if previous is not None:
        delta = (weights - previous.reindex(weights.index).fillna(0.0)).abs()
        max_turnover = limits.get("max_turnover")
        if max_turnover is not None:
            violations["turnover"] = float(max(0.0, delta.sum() - float(max_turnover)))
        if adv is not None and nav and float(nav) > 0:
            caps = (
                limits["participation_rate"] * adv.reindex(weights.index) / float(nav)
            )
            caps = caps.fillna(0.0).clip(lower=0.0)
            violations["participation"] = float(max(0.0, (delta - caps).max()))
    return violations


# --------------------------------------------------------------------------- #
# 成交成本
# --------------------------------------------------------------------------- #


def _hedge_symbol(symbols, beta: pd.Series, params: dict) -> str | None:
    """选择真实 BTC 类标的作对冲腿；没有可用标的时返回 None。"""

    configured = params.get("hedge_symbol")
    candidates = [configured] if configured else list(params.get("market_symbols", ()))
    for symbol in candidates:
        if symbol and symbol in symbols and abs(float(beta.get(symbol, 0.0))) > 1e-9:
            return str(symbol)
    return None


def _impact_cost(
    delta_weight: float, nav: float, adv_usd: float, params: dict
) -> float:
    """冲击成本（美元）：coef·|trade_usd|·sqrt(参与率)，参与率=|trade_usd|/ADV。

    与优化器同一公式：权重口径 ``coef·|Δw|^1.5·sqrt(NAV/ADV)``（exp=0.5 作用在参与率）。
    """

    if adv_usd is None or not np.isfinite(adv_usd) or adv_usd <= 0 or nav <= 0:
        return 0.0
    exponent = float(params["impact_exponent"])
    participation = min(abs(delta_weight) * nav / adv_usd, 1e3)
    return (
        float(params["impact_coef"]) * abs(delta_weight) * nav * participation**exponent
    )


def _execute_targets(
    units: np.ndarray,
    cash: float,
    nav: float,
    target: pd.Series,
    prices: np.ndarray,
    adv: np.ndarray,
    symbols: list[str],
    date: pd.Timestamp,
    decision_date: pd.Timestamp,
    params: dict,
) -> tuple[np.ndarray, float, list[dict], dict]:
    """在 open 价格把组合调到目标权重，按实际成交名义本金记费用与冲击。"""

    units = units.copy()
    index = {symbol: i for i, symbol in enumerate(symbols)}
    current_weights = np.zeros(len(prices), dtype=float)
    if nav > 0:
        with np.errstate(invalid="ignore", divide="ignore"):
            current_weights = np.divide(
                units * prices,
                nav,
                out=np.zeros(len(prices), dtype=float),
                where=np.isfinite(units * prices),
            )
    current_weights = np.where(np.isfinite(current_weights), current_weights, 0.0)
    fees = slippage = impact = turnover = 0.0
    rows: list[dict] = []
    untraded: list[str] = []
    fee_rate = float(params["fee_bps"]) / 1e4
    slip_rate = float(params["slippage_bps"]) / 1e4

    for symbol, weight in target.items():
        position = index.get(str(symbol))
        if position is None:
            continue
        price = prices[position]
        if not np.isfinite(price) or price <= 0:
            if abs(float(weight)) > 1e-9:
                untraded.append(str(symbol))
            continue
        target_units = float(weight) * nav / price
        delta_units = target_units - units[position]
        notional = delta_units * price
        if abs(notional) < float(params["min_trade_usd"]):
            continue
        delta_weight = float(weight) - float(current_weights[position])
        fee = (fee_rate + slip_rate) * abs(notional)
        cost = _impact_cost(delta_weight, nav, adv[position], params)
        cash -= notional + fee + cost
        units[position] += delta_units
        fees += abs(notional) * fee_rate
        slippage += abs(notional) * slip_rate
        impact += cost
        turnover += abs(delta_weight)
        rows.append(
            {
                "date": date,
                "decision_date": decision_date,
                "symbol": str(symbol),
                "prev_weight": float(current_weights[position]),
                "target_weight": float(weight),
                "weight_delta": delta_weight,
                "units_delta": float(delta_units),
                "price": float(price),
                "notional_usd": float(notional),
                "fee_usd": float(fee),
                "impact_usd": float(cost),
                "reason": "rebalance",
            }
        )
    stats = {
        "fees": fees,
        "slippage": slippage,
        "impact": impact,
        "turnover": turnover,
        "trades": len(rows),
        "untraded": untraded,
    }
    return units, cash, rows, stats


# --------------------------------------------------------------------------- #
# 决策
# --------------------------------------------------------------------------- #


def _index_of(dates: pd.DatetimeIndex, stamp: pd.Timestamp) -> int:
    return int(dates.get_indexer([stamp])[0])
