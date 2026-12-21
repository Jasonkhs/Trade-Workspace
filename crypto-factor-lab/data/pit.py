"""Point-in-Time（PIT）读取器与 as-of 面板工具。

时间语义（与 ``data/schema.py`` 一致）：

- ``date`` 是已完成日线的 bar_end 决策标签（UTC 00:00），默认 ``available_at = date``。
- ``label_cutoff(T) = T``（闭区间）：``snapshot(T)`` 能看到 ``close[T]`` 与 T 时点的资金费率结算，
  但看不到 ``available_at > T`` 的晚发布记录与修订版本；signal_asof 绝不平移成 T+1。
- 传入带具体时刻的时间戳时按“瞬时知识截止”解释，便于回测逐个事件时间点取数；
  资金费率事件保留真实 00/08/16 时刻，由调用方按事件先后处理。

所有读取路径都遵循“先按 ``available_at`` 筛发布时间、再对同键取最新版本”，
不会出现“先取最终修订版再过滤”的泄漏。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np
import pandas as pd

from .schema import TABLES, UTC, DataBundle, validate_bundle


def to_utc_timestamp(value: Any) -> pd.Timestamp:
    """把单个时间输入转成带 UTC 时区的 Timestamp（拒绝 NaT）。"""

    stamp = pd.Timestamp(value)
    if stamp is pd.NaT:
        raise ValueError(f"无法把 {value!r} 转成有效时间戳")
    if stamp.tzinfo is None:
        return stamp.tz_localize(UTC)
    return stamp.tz_convert(UTC)


def label_cutoff(value: Any) -> pd.Timestamp:
    """决策标签（bar_end）-> 知识截止时刻。

    标签 T 自身就是 bar_end 时刻，因此截止即 T（闭区间），不额外加一天。
    """

    return to_utc_timestamp(value).normalize()


def cutoff_for(as_of_date: Any) -> pd.Timestamp:
    """把 ``as_of_date`` 解释成知识截止时刻。

    午夜时间戳视为“bar_end 决策标签”，截止取标签本身；其余时间戳按瞬时截止处理。
    """

    stamp = to_utc_timestamp(as_of_date)
    if stamp == stamp.normalize():
        return label_cutoff(stamp)
    return stamp


def normalize_dates(values: Any) -> pd.DatetimeIndex:
    """把日期输入规整为唯一、升序、UTC、零点对齐的 DatetimeIndex。"""

    if isinstance(values, pd.DatetimeIndex):
        index = values
        if index.tz is not None:
            converted = index.tz_convert(UTC)
            if (
                converted.is_unique
                and converted.is_monotonic_increasing
                and bool((converted == converted.normalize()).all())
            ):
                return converted
    elif isinstance(values, (pd.Timestamp, str, np.datetime64)):
        index = pd.DatetimeIndex([values])
    else:
        index = pd.DatetimeIndex(pd.to_datetime(list(values), utc=True))
    if index.tz is None:
        index = index.tz_localize(UTC)
    index = index.tz_convert(UTC).normalize()
    return index.unique().sort_values()


def _ns(values: Any) -> np.ndarray:
    """转成 UTC 朴素 ``datetime64[ns]`` 数组，用于 numpy 比较与搜索。"""

    series = pd.to_datetime(values, utc=True)
    if isinstance(series, pd.Series):
        series = series.dt.tz_convert(UTC).dt.tz_localize(None)
    else:
        series = series.tz_convert(UTC).tz_localize(None)
    return series.to_numpy(dtype="datetime64[ns]")


def _empty_panel(labels: pd.DatetimeIndex, columns: Sequence[str]) -> pd.DataFrame:
    return pd.DataFrame(np.nan, index=labels, columns=list(columns), dtype="float64")


def _asof_filter(name: str, frame: pd.DataFrame, cutoff: pd.Timestamp) -> pd.DataFrame:
    """单表 as-of 过滤：先筛发布时间，再按 (date, symbol) 取最新版本。"""

    if frame.empty:
        return frame.copy()

    mask = frame["available_at"] <= cutoff
    if name in {"prices", "market", "derivs"}:
        # unlocks 的 date 是未来解锁事件日，允许晚于截止；meta 没有 date 列。
        mask &= frame["date"] <= cutoff
    rows = frame.loc[mask]

    if name == "meta":
        rows = rows.sort_values(["symbol", "available_at"], kind="stable")
        return rows.drop_duplicates("symbol", keep="last").reset_index(drop=True)

    rows = rows.sort_values(["date", "symbol", "available_at"], kind="stable")
    return rows.drop_duplicates(["date", "symbol"], keep="last").reset_index(drop=True)


class PITDataLoader:
    """对时间安全的只读取数器：只暴露 ``as_of_date`` 当时已经可得的数据。"""

    TABLE_NAMES = TABLES

    def __init__(self, bundle: DataBundle) -> None:
        if not isinstance(bundle, DataBundle):
            raise TypeError("PITDataLoader 需要 DataBundle")
        validate_bundle(bundle)
        self._bundle = bundle
        self._price_dates_cache: pd.DatetimeIndex | None = None

    @property
    def bundle(self) -> DataBundle:
        """原始（全历史）bundle；仅供合成器/诊断使用，因子不得直接读。"""

        return self._bundle

    def symbols(self) -> list[str]:
        """meta 与价格表里出现过的全部标的（含已退市）。"""

        names: set[str] = set(self._bundle.meta["symbol"].tolist())
        names.update(self._bundle.prices["symbol"].tolist())
        return sorted(names)

    def price_dates(self) -> pd.DatetimeIndex:
        """价格表里出现过的全部决策标签日（bundle 只读，结果缓存）。"""

        if self._price_dates_cache is None:
            self._price_dates_cache = normalize_dates(self._bundle.prices["date"])
        return self._price_dates_cache

    def trading_dates(self) -> pd.DatetimeIndex:
        """``price_dates`` 的别名，语义更贴近回测口径。"""

        return self.price_dates()

    def get_table(self, name: str, as_of_date: Any) -> pd.DataFrame:
        """取单张表的 PIT 视图。"""

        if name not in TABLES:
            raise KeyError(f"未知数据表 {name!r}，可选：{list(TABLES)}")
        cutoff = cutoff_for(as_of_date)
        return _asof_filter(name, getattr(self._bundle, name), cutoff)

    def snapshot(self, as_of_date: Any) -> DataBundle:
        """取五张表在 ``as_of_date`` 时刻的 PIT 快照。"""

        cutoff = cutoff_for(as_of_date)
        tables = {
            name: _asof_filter(name, getattr(self._bundle, name), cutoff)
            for name in TABLES
        }
        return DataBundle(**tables)

    def meta_asof(self, as_of_date: Any) -> pd.DataFrame:
        """每个标的在截止时刻可见的最新 meta 版本（含退市公告）。"""

        return self.get_table("meta", as_of_date)

    def __repr__(self) -> str:  # pragma: no cover - 仅调试可读性
        start, end = self._bundle.date_range()
        return (
            f"PITDataLoader(symbols={len(self.symbols())}, "
            f"prices={len(self._bundle.prices)}, {start.date()}..{end.date()})"
        )


def asof_panel(
    long: pd.DataFrame,
    value_cols: Sequence[str],
    labels: Iterable[Any],
    symbols: Iterable[str],
    *,
    date_col: str = "date",
    avail_col: str = "available_at",
) -> dict[str, pd.DataFrame]:
    """把长表转成若干 ``index=labels, columns=symbols`` 宽表。

    每个观测日只使用 ``available_at <= label_cutoff(观测日)`` 的最新版本，
    因此后续修订不会改写历史标签上的取值。
    """

    label_index = normalize_dates(labels)
    columns = list(symbols)
    if long.empty or label_index.empty or not columns:
        return {col: _empty_panel(label_index, columns) for col in value_cols}

    cutoffs = pd.Series(label_index, index=label_index)
    row_cutoffs = long[date_col].map(cutoffs)
    mask = row_cutoffs.notna() & (long[avail_col] <= row_cutoffs)
    rows = long.loc[mask]
    if rows.empty:
        return {col: _empty_panel(label_index, columns) for col in value_cols}

    rows = rows.sort_values([date_col, "symbol", avail_col], kind="stable")
    rows = rows.drop_duplicates([date_col, "symbol"], keep="last")

    panels: dict[str, pd.DataFrame] = {}
    for col in value_cols:
        wide = rows.pivot(index=date_col, columns="symbol", values=col)
        panels[col] = wide.reindex(index=label_index, columns=columns)
    return panels


def latest_known_panel(
    long: pd.DataFrame,
    value_cols: Sequence[str],
    labels: Iterable[Any],
    symbols: Iterable[str],
    *,
    date_col: str = "date",
    avail_col: str = "available_at",
    as_object: bool = False,
) -> dict[str, pd.DataFrame]:
    """构造“标签日最新已知值”面板（用于市值这类 T+1 才发布的字段）。

    按 ``available_at`` 递增地把记录灌入状态，再在每个标签的截止时刻读取
    每个标的的最新一条记录，等价于 PIT 前向填充，不会引入未来信息。
    """

    label_index = normalize_dates(labels)
    columns = list(symbols)
    dtype = object if as_object else "float64"
    fill = np.nan
    shape = (len(label_index), len(columns))
    output = {col: np.full(shape, fill, dtype=dtype) for col in value_cols}

    if long.empty or not label_index.size or not columns:
        return {
            col: pd.DataFrame(values, index=label_index, columns=columns)
            for col, values in output.items()
        }

    positions = long["symbol"].map({sym: i for i, sym in enumerate(columns)})
    keep = positions.notna().to_numpy()
    rows = long.loc[keep]
    if rows.empty:
        return {
            col: pd.DataFrame(values, index=label_index, columns=columns)
            for col, values in output.items()
        }

    order = np.argsort(_ns(rows[avail_col]), kind="stable")
    rows = rows.iloc[order]
    sym_pos = positions.loc[keep].to_numpy(dtype=int)[order]
    avail = _ns(rows[avail_col])
    obs = _ns(rows[date_col])
    cutoffs = _ns(label_index)
    label_ns = _ns(label_index)
    columns_values = {col: rows[col].to_numpy(dtype=object) for col in value_cols}

    state: dict[int, int] = {}
    pointer = 0
    total = len(rows)
    for i in range(len(label_index)):
        while pointer < total and avail[pointer] <= cutoffs[i]:
            state[int(sym_pos[pointer])] = pointer
            pointer += 1
        for pos, row_idx in state.items():
            if obs[row_idx] > label_ns[i]:
                continue
            for col in value_cols:
                output[col][i, pos] = columns_values[col][row_idx]

    return {
        col: pd.DataFrame(values, index=label_index, columns=columns)
        for col, values in output.items()
    }


def meta_panel(
    meta: pd.DataFrame,
    labels: Iterable[Any],
    symbols: Iterable[str],
    columns: Sequence[str],
    datetime_columns: Sequence[str] = (),
) -> dict[str, pd.DataFrame]:
    """每个标签日可见的最新 meta 版本（多版本按 ``available_at`` 取最新）。

    ``datetime_columns`` 中的列返回原生 ``datetime64[ns]``（UTC 朴素），其余列返回 object。
    实现用「版本矩阵 + searchsorted」向量化，单日币池查询不随 symbol 数线性变慢。
    """

    label_index = normalize_dates(labels)
    columns_list = list(symbols)
    datetime_set = set(datetime_columns)
    shape = (len(label_index), len(columns_list))
    fills = {
        col: (np.datetime64("NaT", "ns") if col in datetime_set else np.nan)
        for col in columns
    }
    if meta.empty or not label_index.size or not columns_list:
        return {
            col: pd.DataFrame(
                np.full(
                    shape,
                    fills[col],
                    dtype="datetime64[ns]" if col in datetime_set else object,
                ),
                index=label_index,
                columns=columns_list,
            )
            for col in columns
        }

    frames = meta.loc[meta["symbol"].isin(columns_list)].copy()
    if frames.empty:
        return {
            col: pd.DataFrame(
                np.full(
                    shape,
                    fills[col],
                    dtype="datetime64[ns]" if col in datetime_set else object,
                ),
                index=label_index,
                columns=columns_list,
            )
            for col in columns
        }

    frames = frames.sort_values(["symbol", "available_at"], kind="stable")
    rank = frames.groupby("symbol", sort=False).cumcount().to_numpy()
    position = (
        frames["symbol"].map({s: i for i, s in enumerate(columns_list)}).to_numpy()
    )
    max_versions = int(rank.max()) + 1
    avail = np.full(
        (max_versions, len(columns_list)),
        np.datetime64("NaT", "ns"),
        dtype="datetime64[ns]",
    )
    avail[rank, position] = (
        frames["available_at"]
        .dt.tz_convert(UTC)
        .dt.tz_localize(None)
        .to_numpy(dtype="datetime64[ns]")
    )
    cutoffs = _ns(label_index)

    output = {}
    for col in columns:
        if col in datetime_set:
            values = np.full(
                (max_versions, len(columns_list)),
                np.datetime64("NaT", "ns"),
                dtype="datetime64[ns]",
            )
            values[rank, position] = (
                frames[col]
                .dt.tz_convert(UTC)
                .dt.tz_localize(None)
                .to_numpy(dtype="datetime64[ns]")
            )
        else:
            values = np.full((max_versions, len(columns_list)), None, dtype=object)
            values[rank, position] = frames[col].to_numpy(dtype=object)
        filled = np.full(shape, fills[col], dtype=values.dtype)
        for i, cutoff in enumerate(cutoffs):
            visible = avail <= cutoff
            has_any = visible.any(axis=0)
            last = max_versions - 1 - np.argmax(visible[::-1], axis=0)
            chosen = values[last, np.arange(len(columns_list))]
            filled[i] = np.where(has_any, chosen, fills[col])
        output[col] = pd.DataFrame(filled, index=label_index, columns=columns_list)
    return output
