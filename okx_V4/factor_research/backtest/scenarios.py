"""情景 helper：容量曲线、成本/延迟/币池敏感性、类比冲击压力测试。"""

from __future__ import annotations

import copy

import pandas as pd

from data.pit import PITDataLoader

from .engine import run_backtest
from .helpers import _params


def run_capacity_analysis(
    loader: PITDataLoader,
    scores: pd.DataFrame,
    config: dict,
    nav_grid: list[float] | None = None,
    portfolio_method: str = "optimized",
) -> dict:
    """不同资金规模下的容量曲线（冲击成本随 NAV 上升）。"""

    grid = nav_grid or [1e5, 1e6, 1e7]
    rows = []
    for nav in grid:
        run_config = copy.deepcopy(config)
        run_config.setdefault("backtest", {})["initial_nav"] = float(nav)
        result = run_backtest(loader, scores, run_config, portfolio_method)
        metrics = result["metrics"]
        rows.append(
            {
                "nav": float(nav),
                "total_return": metrics.get("total_return"),
                "sharpe": metrics.get("sharpe"),
                "max_drawdown": metrics.get("max_drawdown"),
                "impact_total": metrics.get("impact_total"),
                "turnover_annualized": metrics.get("turnover_annualized"),
            }
        )
    return {
        "table": pd.DataFrame(rows),
        "diagnostics": {"grid": [float(x) for x in grid], "method": portfolio_method},
    }


def run_sensitivity(
    loader: PITDataLoader,
    scores: pd.DataFrame,
    config: dict,
    portfolio_method: str = "optimized",
) -> dict:
    """成本翻倍 / 额外延迟 / 币池缩小的敏感性对比。"""

    base = _params(config)
    cases: dict[str, dict] = {"base": copy.deepcopy(config)}
    doubled = copy.deepcopy(config)
    doubled.setdefault("backtest", {}).update(
        fee_bps=float(base["fee_bps"]) * 2.0,
        slippage_bps=float(base["slippage_bps"]) * 2.0,
        impact_coef=float(base["impact_coef"]) * 2.0,
    )
    cases["cost_x2"] = doubled
    delayed = copy.deepcopy(config)
    delayed.setdefault("backtest", {})["execution_delay"] = (
        int(base["execution_delay"]) + 1
    )
    cases["delay_plus_1"] = delayed
    small = copy.deepcopy(config)
    small.setdefault("universe", {})["top_n"] = 60
    cases["universe_60"] = small

    rows = []
    for name, run_config in cases.items():
        result = run_backtest(loader, scores, run_config, portfolio_method)
        metrics = result["metrics"]
        rows.append(
            {
                "case": name,
                "total_return": metrics.get("total_return"),
                "sharpe": metrics.get("sharpe"),
                "max_drawdown": metrics.get("max_drawdown"),
                "fees_total": metrics.get("fees_total"),
                "impact_total": metrics.get("impact_total"),
            }
        )
    return {
        "table": pd.DataFrame(rows),
        "diagnostics": {"cases": list(cases), "method": portfolio_method},
    }


def run_stress_scenarios(
    loader: PITDataLoader,
    scores: pd.DataFrame,
    config: dict,
    portfolio_method: str = "optimized",
) -> dict:
    """类比极端冲击（-20%/-35% 单日），检验强平与权益归零处理。

    合成数据上的类比情景，不是历史事件回放。
    """

    scenarios = {"crash_20pct": -0.20, "crash_35pct": -0.35, "crash_50pct": -0.50}
    params = _params(config)
    rows = []
    outputs: dict[str, dict] = {}
    score_dates = sorted(set(pd.DatetimeIndex(scores.index)))
    for name, shock in scenarios.items():
        stressed = copy.deepcopy(loader.bundle)
        prices = stressed.prices
        unique_dates = pd.DatetimeIndex(sorted(prices["date"].unique()))
        window_dates = [d for d in score_dates if d in set(unique_dates)]
        if len(window_dates) >= 5:
            # 冲击必须落在回测窗口内（分数起始之后 30% 处），否则情景不生效
            target = window_dates[int(len(window_dates) * 0.3)]
        else:
            target = unique_dates[int(len(unique_dates) * 0.6)]
        # 对目标日及之后整体重定价，形成一次性跳空而不是「跌一天又弹回」
        mask = prices["date"] >= target
        for column in ("open", "high", "low", "close"):
            prices.loc[mask, column] = prices.loc[mask, column] * (1.0 + shock)
        result = run_backtest(PITDataLoader(stressed), scores, config, portfolio_method)
        outputs[name] = result
        rows.append(
            {
                "scenario": name,
                "shock": shock,
                "total_return": result["metrics"].get("total_return"),
                "max_drawdown": result["metrics"].get("max_drawdown"),
                "halted": result["metrics"].get("halted"),
                "liquidations": len(result["diagnostics"].get("liquidations", [])),
            }
        )
    return {
        "table": pd.DataFrame(rows),
        "results": outputs,
        "diagnostics": {
            "note": "类比冲击情景，不是历史回放",
            "shock_applied_at_frac": 0.6,
            "params": {"maintenance_margin_ratio": params["maintenance_margin_ratio"]},
        },
    }
