"""因子计算的 PIT 输入面板。

时间口径（与 data 层一致）：``date`` 是 bar_end 决策标签，默认 ``available_at = date``，
所以标签 T 的面板包含 ``close[T]``；晚发布的市值在 T 只能看到更早一期。
所有面板都从 ``PITDataLoader`` 的全历史 bundle 按 as-of 规则重建，不做全样本统计。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from data.pit import (
    PITDataLoader,
    asof_panel,
    latest_known_panel,
    normalize_dates,
)
from data.universe import build_universe_panel


@dataclass
class FactorContext:
    """一次 ``compute_factors`` 调用共享的只读面板集合。"""

    dates: pd.DatetimeIndex
    history_dates: pd.DatetimeIndex
    symbols: list[str]
    close: pd.DataFrame
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    volume: pd.DataFrame
    mcap: pd.DataFrame
    sector: pd.DataFrame
    funding_daily: pd.DataFrame
    funding_event_count: pd.DataFrame
    oi_daily: pd.DataFrame
    unlock_ratio: pd.DataFrame
    unlock_known: pd.DataFrame
    universe: pd.DataFrame
    config: dict

    def masked(self, values: pd.DataFrame) -> pd.DataFrame:
        """按当天币池掩码并清理 inf；缺失保持 NaN，绝不回填。"""

        frame = values.reindex(index=self.dates, columns=self.symbols).astype("float64")
        mask = (
            self.universe.reindex(index=frame.index, columns=frame.columns)
            .fillna(False)
            .astype(bool)
        )
        return frame.where(mask).replace([np.inf, -np.inf], np.nan)


def factor_params(config: dict | None, name: str) -> dict:
    """读取 ``config['factors'][name]`` 的参数，缺省为空 dict。"""

    section = (config or {}).get("factors", {}) or {}
    value = section.get(name, {})
    return dict(value) if isinstance(value, dict) else {}


def _history_dates(
    loader: PITDataLoader, dates: pd.DatetimeIndex, buffer_days: int
) -> pd.DatetimeIndex:
    price_dates = loader.price_dates()
    start = dates.min() - pd.Timedelta(days=max(int(buffer_days), 1))
    history = price_dates[(price_dates >= start) & (price_dates <= dates.max())]
    return history.union(dates).sort_values()


def _empty_frame(index: pd.DatetimeIndex, columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame(np.nan, index=index, columns=columns, dtype="float64")


def _derivs_daily(
    loader: PITDataLoader, history: pd.DatetimeIndex, symbols: list[str]
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """把 8 小时资金费率事件聚合成“属于 bar_end 标签 T 的当日事件”。

    事件保留真实 00/08/16 UTC 时刻；bar_end 标签用 ``ceil('1D')`` 归属，
    即 ``(T-1, T]`` 内的三个事件计入标签 T。可见性仍按 ``available_at <= 标签`` 判断。
    """

    funding = _empty_frame(history, symbols)
    counts = pd.DataFrame(0.0, index=history, columns=symbols)
    open_interest = _empty_frame(history, symbols)

    derivs = loader.bundle.derivs
    if derivs.empty:
        return funding, counts, open_interest

    lower = history.min() - pd.Timedelta(days=1)
    upper = history.max() + pd.Timedelta(days=1)
    events = derivs.loc[(derivs["date"] >= lower) & (derivs["date"] <= upper)].copy()
    if events.empty:
        return funding, counts, open_interest

    label = events["date"].dt.ceil("1D")
    visible = events["available_at"] <= label
    events = events.loc[visible].assign(label=label.loc[visible])
    if events.empty:
        return funding, counts, open_interest

    # 同一 settlement 事件（date,symbol）的重复记录/修订只保留当时可见的最新版本，
    # 每个真实事件只结算一次；晚于标签才发布的修订不参与历史统计。
    events = events.sort_values("available_at", kind="stable").drop_duplicates(
        ["date", "symbol"], keep="last"
    )
    grouped = events.groupby(["label", "symbol"])
    # 因子口径：优先用 8h 归一费率；现金流仍由回测使用原始每事件费率。
    rate_col = "rate_per_8h" if "rate_per_8h" in events.columns else "funding_rate_8h"
    funding = grouped[rate_col].sum(min_count=1).unstack("symbol")
    counts = grouped["funding_rate_8h"].count().unstack("symbol")
    open_interest = grouped["open_interest_usd"].last().unstack("symbol")

    funding = funding.reindex(index=history, columns=symbols).astype("float64")
    counts = (
        counts.reindex(index=history, columns=symbols).fillna(0.0).astype("float64")
    )
    open_interest = open_interest.reindex(index=history, columns=symbols).astype(
        "float64"
    )
    return funding, counts, open_interest


def _naive_ns(series: pd.Series) -> np.ndarray:
    """带时区时间列 -> UTC 朴素 datetime64 数组。"""

    return (
        series.dt.tz_convert("UTC")
        .dt.tz_localize(None)
        .to_numpy(dtype="datetime64[ns]")
    )


def _unlock_panels(
    unlocks: pd.DataFrame,
    labels: pd.DatetimeIndex,
    symbols: list[str],
    horizon_days: int,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """未来 ``horizon_days`` 已公布解锁量 / 流通量，以及“是否已有日程”标记。

    只使用 ``available_at <= 标签`` 的公告；解锁事件日本身可以在未来。
    """

    rows_count, column_count = len(labels), len(symbols)
    ratio = np.full((rows_count, column_count), np.nan, dtype="float64")
    known = np.zeros((rows_count, column_count), dtype=bool)
    if unlocks.empty or rows_count == 0 or column_count == 0:
        return (
            pd.DataFrame(ratio, index=labels, columns=symbols),
            pd.DataFrame(known, index=labels, columns=symbols),
        )

    label_ns = labels.tz_convert("UTC").tz_localize(None).to_numpy()
    horizon = np.timedelta64(max(int(horizon_days), 1), "D")
    window_end = label_ns + horizon

    for column, symbol in enumerate(symbols):
        rows = unlocks.loc[unlocks["symbol"] == symbol]
        if rows.empty:
            continue
        event_dates = _naive_ns(rows["date"])
        order = np.argsort(event_dates, kind="stable")
        event_date = event_dates[order]
        event_avail = _naive_ns(rows["available_at"])[order]
        event_amount = rows["unlock_amount_next_30d"].to_numpy(dtype="float64")[order]
        event_supply = rows["circ_supply"].to_numpy(dtype="float64")[order]
        low = np.searchsorted(event_date, label_ns, side="right")
        high = np.searchsorted(event_date, window_end, side="right")

        for row in range(rows_count):
            visible = event_avail <= label_ns[row]
            if not visible.any():
                continue
            known[row, column] = True
            visible_index = np.flatnonzero(visible)
            latest = visible_index[np.argmax(event_avail[visible_index])]
            supply = event_supply[latest]
            amount = 0.0
            if high[row] > low[row]:
                window = np.arange(low[row], high[row])
                window = window[visible[window]]
                if window.size:
                    amount = float(event_amount[window].sum())
            if np.isfinite(supply) and supply > 0:
                ratio[row, column] = amount / supply

    return (
        pd.DataFrame(ratio, index=labels, columns=symbols),
        pd.DataFrame(known, index=labels, columns=symbols),
    )


def build_context(
    loader: PITDataLoader, dates: pd.DatetimeIndex, config: dict | None
) -> FactorContext:
    """一次性构建因子所需的全部 PIT 面板。"""

    date_index = normalize_dates(dates)
    if date_index.empty:
        raise ValueError("compute_factors 需要至少一个决策标签日")

    factors_cfg = (config or {}).get("factors", {}) or {}
    buffer_days = int(factors_cfg.get("lookback_buffer_days", 60))
    symbols = loader.symbols()
    history = _history_dates(loader, date_index, buffer_days)

    prices = asof_panel(
        loader.bundle.prices,
        ["open", "high", "low", "close", "volume_usd"],
        history,
        symbols,
    )
    market = latest_known_panel(loader.bundle.market, ["circ_mcap"], history, symbols)
    sector = latest_known_panel(
        loader.bundle.market, ["sector"], history, symbols, as_object=True
    )["sector"]
    funding, counts, open_interest = _derivs_daily(loader, history, symbols)

    unlock_cfg = factors_cfg.get("unlock_30d_ratio") or {}
    horizon_days = int(unlock_cfg.get("horizon_days", 30))
    unlock_ratio, unlock_known = _unlock_panels(
        loader.bundle.unlocks, history, symbols, horizon_days
    )

    universe, _ = build_universe_panel(loader, date_index, config)

    return FactorContext(
        dates=date_index,
        history_dates=history,
        symbols=symbols,
        close=prices["close"],
        open=prices["open"],
        high=prices["high"],
        low=prices["low"],
        volume=prices["volume_usd"],
        mcap=market["circ_mcap"],
        sector=sector,
        funding_daily=funding,
        funding_event_count=counts,
        oi_daily=open_interest,
        unlock_ratio=unlock_ratio,
        unlock_known=unlock_known,
        universe=universe.reindex(columns=symbols, fill_value=False).astype(bool),
        config=dict(config or {}),
    )
