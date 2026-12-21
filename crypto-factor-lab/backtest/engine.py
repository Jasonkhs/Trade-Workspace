"""回测主循环：按持仓数量自融资记账，周调仓、T 信号 next open 执行。"""

from __future__ import annotations

from collections import Counter
from typing import Any

import numpy as np
import pandas as pd

from data.pit import PITDataLoader, normalize_dates
from data.universe import build_universe_panel
from optimize import optimize_portfolio
from risk import estimate_risk

from .helpers import (
    LEDGER_COLUMNS,
    SUPPORTED_METHODS,
    TRADE_COLUMNS,
    _baseline_targets,
    _constraint_violations,
    _execute_targets,
    _index_of,
    _optimize_limits,
    _params,
    _prepare_panels,
)
from .metrics import _attribution, _attribution_gap, _metrics, _reconcile, _risk_summary


def _decision_targets(
    loader: PITDataLoader,
    date: pd.Timestamp,
    method: str,
    scores_row: pd.Series,
    eligible: pd.Series,
    audit_row: pd.DataFrame,
    current_weights: pd.Series,
    nav: float,
    panels: dict,
    config: dict,
) -> tuple[pd.Series, dict]:
    """决策日 T 收盘后构造目标权重；执行由调用方放到 open[T+delay]。"""

    diagnostics: dict[str, Any] = {"method": method}
    symbols = [symbol for symbol, flag in eligible.items() if bool(flag)]
    alpha = scores_row.reindex(symbols).dropna()
    held = current_weights.index[current_weights.abs() > 1e-12].tolist()
    if (len(alpha) < 3 and not held) or audit_row.empty:
        diagnostics.update(skipped=True, reason="too_few_symbols")
        return pd.Series(dtype=float), diagnostics

    # alpha只来自候选币池，但退出币池的旧仓仍需要真实风险和交易条件。
    portfolio_symbols = sorted(set(symbols) | set(held))
    audit = audit_row.set_index("symbol").reindex(portfolio_symbols)
    risk = estimate_risk(loader, date, portfolio_symbols, config)
    diagnostics["risk"] = risk["diagnostics"]
    diagnostics["beta"] = risk["beta"]
    diagnostics["exposures"] = risk["exposures"]

    if method == "optimized":
        position = _index_of(panels["dates"], date)
        start = max(0, position - 6)
        funding_window = panels["funding"].iloc[start : position + 1].mean()
        result = optimize_portfolio(
            alpha=alpha,
            risk=risk,
            previous_weights=current_weights.fillna(0.0),
            adv=audit["adv_usd"].astype(float),
            shortable=audit["shortable"].fillna(False).astype(bool),
            sectors=audit["sector"].fillna("UNKNOWN").astype(str),
            funding=funding_window,
            nav=nav,
            config=config,
        )
        diagnostics.update(
            optimizer_status=result["status"], optimizer=result["diagnostics"]
        )
        return result["weights"], diagnostics

    weights, base_diag = _baseline_targets(
        method,
        alpha,
        risk,
        audit["shortable"].fillna(False).astype(bool),
        _params(config),
    )
    diagnostics.update(base_diag)
    return weights, diagnostics


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #


def run_backtest(
    loader: PITDataLoader,
    scores: pd.DataFrame,
    config: dict,
    portfolio_method: str = "optimized",
) -> dict:
    """按 ``scores``（index=决策标签、columns=symbol）运行回测并返回契约字典。"""

    if portfolio_method not in SUPPORTED_METHODS:
        raise ValueError(
            f"未知 portfolio_method {portfolio_method!r}，可选 {SUPPORTED_METHODS}"
        )
    if scores is None or scores.empty:
        raise ValueError("scores 为空，无法回测")

    params = _params(config)
    limits = _optimize_limits(config)
    panels = _prepare_panels(loader, params)
    dates = panels["dates"]
    symbols = panels["symbols"]
    scores = scores.copy()
    scores.index = normalize_dates(scores.index)
    scores = scores.loc[~scores.index.duplicated(keep="last")]
    scores = scores.reindex(columns=symbols)

    start = int(np.searchsorted(dates.to_numpy(), scores.index.min()))
    start = min(max(start, 0), len(dates) - 2)
    step = max(int(params["rebalance_days"]), 1)
    decision_dates = dates[start::step]
    eligible_panel, audit_panel = build_universe_panel(loader, decision_dates, config)
    audit_by_date = {stamp: group for stamp, group in audit_panel.groupby("date")}

    open_values = panels["open"].to_numpy(dtype=float)
    high_values = panels["high"].to_numpy(dtype=float)
    low_values = panels["low"].to_numpy(dtype=float)
    close_values = panels["close"].to_numpy(dtype=float)
    adv_values = panels["adv"].to_numpy(dtype=float)
    volume_values = panels["volume"].to_numpy(dtype=float)
    funding_values = panels["funding"].to_numpy(dtype=float)
    delist_values = pd.DataFrame(panels["delist"]).to_numpy(dtype="datetime64[ns]")

    units = np.zeros(len(symbols), dtype=float)
    last_price = np.full(len(symbols), np.nan)
    cash = float(params["initial_nav"])
    nav = cash
    halted = False
    pending: tuple[int, pd.Series, pd.Timestamp] | None = None
    ledger: list[dict] = []
    trades: list[dict] = []
    position_rows: list[dict] = []
    risk_cache: dict[pd.Timestamp, dict] = {}
    diagnostics: dict[str, Any] = {
        "portfolio_method": portfolio_method,
        "solver_status": Counter(),
        "optimizer_degraded": [],
        "untraded": [],
        "skipped_rebalances": [],
        "violations": [],
        "risk_diagnostics": [],
        "delist_settlements": [],
        "liquidations": [],
        "periods": [],
        "execution_policy": [],
        "infeasible_rebalances": [],
    }
    delay = max(int(params["execution_delay"]), 0)
    decision_set = set(decision_dates)

    for i in range(start, len(dates)):
        date = dates[i]
        fees = slippage = impact = 0.0
        funding_pnl = 0.0
        delist_cost = 0.0
        turnover = 0.0
        trade_count = 0
        stale_marks = 0
        nav_before = nav
        units_before = units.copy()
        prev_marks = last_price.copy()

        # 1) 执行：open[T+delay]
        if pending is not None and pending[0] == i and not halted:
            _, target, decision_date = pending
            adv_row = adv_values[i - 1] if i > 0 else adv_values[i]
            finite_adv = adv_row[np.isfinite(adv_row) & (adv_row > 0)]
            median_adv = float(np.median(finite_adv)) if finite_adv.size else 1e7
            adv_row = np.where(
                np.isfinite(adv_row) & (adv_row > 0), adv_row, median_adv
            )
            # 零成交 bar 不允许开/平仓（价格不可执行）：把目标权重拉回当前权重。
            # 价格缺失（未发布/停牌）仍交给 _execute_targets 记入 untraded，不在此拦截。
            blocked = ~(
                np.isfinite(volume_values[i]) & (volume_values[i] > 0)
            ) & np.isfinite(open_values[i])
            if blocked.any() and nav_before > 0:
                open_row = open_values[i]
                current_w = pd.Series(
                    np.where(np.isfinite(open_row), units * open_row / nav_before, 0.0),
                    index=symbols,
                )
                blocked_symbols = [
                    symbol for symbol, flag in zip(symbols, blocked) if flag
                ]
                blocked_present = [
                    symbol for symbol in blocked_symbols if symbol in target.index
                ]
                target = target.copy()
                if blocked_present:
                    target.loc[blocked_present] = current_w.reindex(
                        blocked_present
                    ).to_numpy()
                diagnostics.setdefault("zero_volume_blocked", []).append(
                    {"date": str(date.date()), "symbols": blocked_symbols}
                )
            units, cash, executed, stats = _execute_targets(
                units,
                cash,
                nav_before,
                target,
                open_values[i],
                adv_row,
                symbols,
                date,
                decision_date,
                params,
            )
            trades.extend(executed)
            fees += stats["fees"]
            slippage += stats["slippage"]
            impact += stats["impact"]
            turnover += stats["turnover"]
            trade_count += len(executed)
            if stats["untraded"]:
                diagnostics["untraded"].append(
                    {"date": str(date.date()), "symbols": stats["untraded"]}
                )
            pending = None

        # 2) 资金费率（bar 内 00/08/16 事件求和；正费率多头付、空头收）
        price_basis = np.where(np.isfinite(open_values[i]), open_values[i], prev_marks)
        price_basis = np.where(np.isfinite(price_basis), price_basis, close_values[i])
        rate_sum = np.nan_to_num(funding_values[i], nan=0.0)
        # 当日无价格（停牌/断档）时该 symbol 不计资金费，避免用陈旧价格虚增现金流；
        # 但必须显式记录，才能区分“费率确实为 0”与“因缺价跳过”。
        no_price = ~np.isfinite(close_values[i])
        if np.any(no_price & (np.abs(rate_sum) > 0)):
            for position in np.flatnonzero(no_price & (np.abs(rate_sum) > 0)):
                diagnostics.setdefault("funding_skipped_no_price", []).append(
                    {
                        "date": str(date.date()),
                        "symbol": symbols[position],
                        "funding_rate": float(rate_sum[position]),
                        "reason": "missing_price; funding not charged",
                    }
                )
        rate_sum = np.where(no_price, 0.0, rate_sum)
        if np.any(units != 0):
            funding_pnl = float(
                -np.nansum(units * np.nan_to_num(price_basis) * rate_sum)
            )
            cash += funding_pnl

        # 3) 盯市 + 退市结算（持仓不会凭空消失）
        close_row = close_values[i]
        valid = np.isfinite(close_row)
        marks = np.where(valid, close_row, last_price)
        missing_held = (~valid) & (units != 0)
        settled_today = False
        if missing_held.any():
            day_ns = np.datetime64(date.tz_convert("UTC").tz_localize(None))
            for position in np.flatnonzero(missing_held):
                last = last_price[position]
                delist_date = delist_values[i, position]
                delisted = bool(pd.notna(delist_date)) and bool(delist_date <= day_ns)
                if delisted and np.isfinite(last) and last >= 0:
                    recovery = str(params.get("delist_recovery", "last_close"))
                    settle_price = 0.0 if recovery == "zero" else float(last)
                    gross = float(units[position] * settle_price)
                    cost = (
                        abs(gross) * float(params["delist_liquidation_cost_bps"]) / 1e4
                    )
                    cash += gross - cost
                    delist_cost += cost
                    diagnostics["delist_settlements"].append(
                        {
                            "date": str(date.date()),
                            "symbol": symbols[position],
                            "units": float(units[position]),
                            "last_close": float(last),
                            "price": float(settle_price),
                            "recovery_mode": recovery,
                            "cost_usd": float(cost),
                            "settlement_pnl_usd": float(
                                units[position] * (settle_price - last)
                            ),
                        }
                    )
                    trades.append(
                        {
                            "date": date,
                            "decision_date": date,
                            "symbol": symbols[position],
                            "prev_weight": np.nan,
                            "target_weight": 0.0,
                            "weight_delta": np.nan,
                            "units_delta": -float(units[position]),
                            "price": float(last),
                            "notional_usd": float(gross),
                            "fee_usd": float(cost),
                            "impact_usd": 0.0,
                            "reason": "delist_settlement",
                        }
                    )
                    units[position] = 0.0
                    trade_count += 1
                    settled_today = True
                else:
                    stale_marks += 1
        last_price = np.where(valid, close_row, last_price)
        marks = np.where(np.isfinite(marks), marks, 0.0)
        equity = float(cash + np.nansum(units * marks))
        event = bool(settled_today or stale_marks > 0)

        # 4) 价格盈亏（执行前旧持仓的跳空 + 执行后新持仓的日内）
        gap = np.where(
            np.isfinite(open_values[i]) & np.isfinite(prev_marks),
            open_values[i] - prev_marks,
            0.0,
        )
        pnl_gap = float(np.nansum(units_before * gap))
        intra = np.where(
            np.isfinite(close_row) & np.isfinite(open_values[i]),
            close_row - open_values[i],
            0.0,
        )
        pnl_intra = float(np.nansum(units * intra))
        pnl_price = pnl_gap + pnl_intra

        # 5) 强平：用 high/low 逆向极端价检验维持保证金
        if np.any(units != 0) and not halted:
            adverse = np.where(units > 0, low_values[i], high_values[i])
            adverse = np.where(np.isfinite(adverse), adverse, marks)
            gross_notional = float(np.nansum(np.abs(units) * marks))
            worst_equity = float(cash + np.nansum(units * adverse))
            exit_notional = float(np.nansum(np.abs(units * adverse)))
            maintenance = float(params["maintenance_margin_ratio"]) * gross_notional
            if worst_equity < maintenance or worst_equity <= 0:
                fee = float(params["liquidation_fee_bps"]) / 1e4 * exit_notional
                cash = worst_equity - fee
                units = np.zeros(len(symbols))
                halted = True
                equity = cash
                event = True
                diagnostics["liquidations"].append(
                    {
                        "date": str(date.date()),
                        "worst_equity": worst_equity,
                        "maintenance": maintenance,
                        "exit_notional": exit_notional,
                        "fee_usd": fee,
                        "remaining_equity": cash,
                    }
                )

        # 6) 权益 <= 0：永久停止
        if equity <= 0:
            cash = max(equity, 0.0)
            units = np.zeros(len(symbols))
            halted = True
            equity = cash
            event = True

        pnl_settlement = (
            equity
            - nav_before
            - pnl_price
            - funding_pnl
            + fees
            + slippage
            + impact
            + delist_cost
        )

        # 7) 收盘决策（下一期在 open[T+delay] 执行）
        if date in decision_set and not halted and i + delay < len(dates):
            if equity > 0:
                nav_weights = pd.Series(units * marks / equity, index=symbols)
            else:
                nav_weights = pd.Series(0.0, index=symbols)
            eligible_row = (
                eligible_panel.loc[date]
                if date in eligible_panel.index
                else pd.Series(False, index=symbols)
            )
            audit_row = audit_by_date.get(date, pd.DataFrame())
            scores_row = (
                scores.loc[date] if date in scores.index else pd.Series(dtype=float)
            )
            try:
                target, decision_diag = _decision_targets(
                    loader,
                    date,
                    portfolio_method,
                    scores_row,
                    eligible_row.reindex(symbols).fillna(False).astype(bool),
                    audit_row,
                    nav_weights,
                    equity,
                    panels,
                    config,
                )
            except Exception as error:  # noqa: BLE001 - 单期失败降级为持有，不隐瞒降级记录
                diagnostics["skipped_rebalances"].append(
                    {"date": str(date.date()), "error": repr(error)}
                )
                target, decision_diag = (
                    pd.Series(dtype=float),
                    {"skipped": True, "error": repr(error)},
                )

            if not target.empty:
                held = nav_weights[nav_weights.abs() > 1e-9].index
                target = target.reindex(target.index.union(held)).fillna(0.0)
                beta = decision_diag.pop("beta", pd.Series(dtype=float))
                exposures = decision_diag.pop("exposures", None)
                risk_cache[date] = {"beta": beta, "exposures": exposures}
                adv_series = (
                    audit_row.set_index("symbol")["adv_usd"].astype(float)
                    if not audit_row.empty and "adv_usd" in audit_row.columns
                    else pd.Series(dtype=float)
                )
                violations = _constraint_violations(
                    target,
                    panels["sector"].loc[date],
                    beta,
                    limits,
                    previous=nav_weights,
                    adv=adv_series,
                    nav=equity,
                )
                if any(value > 1e-6 for value in violations.values()):
                    diagnostics["violations"].append(
                        {"date": str(date.date()), **violations}
                    )
                exec_idx = i + delay
                pending = (exec_idx, target, date)
                diagnostics["periods"].append(
                    {
                        "date": str(date.date()),
                        "exec_date": str(dates[exec_idx].date()),
                        **decision_diag,
                    }
                )
                if portfolio_method == "optimized":
                    diagnostics["solver_status"][
                        decision_diag.get("optimizer_status", "unknown")
                    ] += 1
                    optimizer_diag = decision_diag.get("optimizer", {})
                    diagnostics["execution_policy"].append(
                        {
                            "date": str(date.date()),
                            "status": decision_diag.get("optimizer_status"),
                            "feasible": optimizer_diag.get("feasible"),
                            "policy": optimizer_diag.get("execution_policy"),
                            "constraint_residuals": optimizer_diag.get(
                                "constraint_residuals"
                            ),
                        }
                    )
                    if optimizer_diag.get("feasible") is False:
                        diagnostics["infeasible_rebalances"].append(
                            {
                                "date": str(date.date()),
                                "status": decision_diag.get("optimizer_status"),
                            }
                        )
                if decision_diag.get("risk"):
                    diagnostics["risk_diagnostics"].append(decision_diag["risk"])
                if decision_diag.get("optimizer", {}).get("degradation_steps"):
                    diagnostics["optimizer_degraded"].append(
                        {
                            "date": str(date.date()),
                            "steps": decision_diag["optimizer"]["degradation_steps"],
                        }
                    )
            else:
                diagnostics["periods"].append(
                    {"date": str(date.date()), "skipped": True, **decision_diag}
                )

        # 8) 账本与持仓
        if equity > 0:
            weights_row = units * marks / equity
        else:
            weights_row = np.zeros(len(symbols), dtype=float)
        ledger.append(
            {
                "date": date,
                "nav": equity,
                "cash": cash,
                "gross_notional": float(np.nansum(np.abs(units) * marks)),
                "net_notional": float(np.nansum(units * marks)),
                "gross_leverage": float(np.nansum(np.abs(units) * marks) / equity)
                if equity > 0
                else 0.0,
                "net_leverage": float(np.nansum(units * marks) / equity)
                if equity > 0
                else 0.0,
                "pnl_price": pnl_price,
                "pnl_settlement": float(pnl_settlement),
                "funding_pnl": funding_pnl,
                "fees": fees,
                "slippage": slippage,
                "impact": impact,
                "delist_cost": delist_cost,
                "turnover": turnover,
                "trades": trade_count,
                "n_positions": int(np.count_nonzero(units)),
                "stale_marks": stale_marks,
                "halted": halted,
                "event": event,
            }
        )
        position_rows.append(
            {"date": date, **dict(zip(symbols, (float(w) for w in weights_row)))}
        )
        nav = equity

    ledger_frame = pd.DataFrame(ledger, columns=LEDGER_COLUMNS).set_index("date")
    positions = pd.DataFrame(position_rows).set_index("date")
    positions = positions.reindex(columns=symbols).fillna(0.0)
    trades_frame = (
        pd.DataFrame(trades, columns=TRADE_COLUMNS)
        if trades
        else pd.DataFrame(columns=TRADE_COLUMNS)
    )

    diagnostics["violations"] = pd.DataFrame(diagnostics["violations"])
    diagnostics["end_halted"] = bool(halted)
    diagnostics["start_date"] = str(dates[start].date())
    diagnostics["end_date"] = str(dates[-1].date())
    diagnostics["n_rebalances"] = len(
        [p for p in diagnostics["periods"] if not p.get("skipped")]
    )
    diagnostics["funding_event_days"] = int((panels["funding"] != 0.0).to_numpy().sum())
    diagnostics["risk_summary"] = _risk_summary(diagnostics["risk_diagnostics"])
    diagnostics["reconciliation"] = _reconcile(ledger_frame)
    metrics = _metrics(ledger_frame, positions, panels, params)
    attribution = _attribution(
        ledger_frame, positions, panels, diagnostics["periods"], risk_cache
    )
    diagnostics["attribution_reconciliation"] = _attribution_gap(
        attribution, metrics.get("total_return", 0.0)
    )

    return {
        "ledger": ledger_frame,
        "positions": positions,
        "trades": trades_frame,
        "metrics": metrics,
        "attribution": attribution,
        "diagnostics": diagnostics,
    }


# --------------------------------------------------------------------------- #
# 指标 / 归因 / 对账
# --------------------------------------------------------------------------- #
