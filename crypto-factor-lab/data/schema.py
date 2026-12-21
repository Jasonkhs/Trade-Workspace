"""数据表 schema、``DataBundle`` 定义与通用校验工具。

时间约定（跨模块硬约束）：

- 所有时间均为带 UTC 时区的 ``pandas.Timestamp``。
- ``date`` 是已完成日线的 **bar_end 决策标签**（UTC 00:00）：标签 T 代表一根已经收完的日线。
- 默认 ``available_at = date``，即标签 T 时刻就能看到 ``close[T]``；只有晚发布/修订数据例外
  （市值 ``date + H`` 小时、修订 ``date + 数天``）。禁止把 signal_asof 写成 T+1。
- 信号在 T 使用完整收盘信息，执行引用下一标签 ``open[T+1]``；``close[T]`` 与 ``open[T+1]``
  不是同一次可无延迟成交的事件，框架不声称已解决这段真实交易边界延迟。
- 同一 ``(date, symbol)`` 允许存在多条修订记录，由 ``available_at`` 区分先后；
  读取时先按发布时间筛选，再在剩余记录中取最新，禁止先取最终版再过滤。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

UTC = "UTC"

TABLES: tuple[str, ...] = ("prices", "market", "derivs", "meta", "unlocks")

#: 每张表的必需列；实现方可在必需列之外附加列（例如 ``bar_end``）。
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "prices": (
        "date",
        "symbol",
        "open",
        "high",
        "low",
        "close",
        "volume_usd",
        "available_at",
    ),
    "market": ("date", "symbol", "circ_mcap", "sector", "available_at"),
    "derivs": (
        "date",
        "symbol",
        "funding_rate_8h",
        "open_interest_usd",
        "available_at",
    ),
    "meta": (
        "symbol",
        "listing_date",
        "perp_listing_date",
        "delisting_date",
        "is_stablecoin",
        "is_wrapped",
        "available_at",
    ),
    "unlocks": (
        "date",
        "symbol",
        "unlock_amount_next_30d",
        "circ_supply",
        "available_at",
    ),
}

DATETIME_COLUMNS: dict[str, tuple[str, ...]] = {
    "prices": ("date", "available_at"),
    "market": ("date", "available_at"),
    "derivs": ("date", "available_at"),
    "meta": ("listing_date", "perp_listing_date", "delisting_date", "available_at"),
    "unlocks": ("date", "available_at"),
}

NUMERIC_COLUMNS: dict[str, tuple[str, ...]] = {
    "prices": ("open", "high", "low", "close", "volume_usd"),
    "market": ("circ_mcap",),
    "derivs": ("funding_rate_8h", "open_interest_usd"),
    "meta": (),
    "unlocks": ("unlock_amount_next_30d", "circ_supply"),
}

BOOL_COLUMNS: dict[str, tuple[str, ...]] = {"meta": ("is_stablecoin", "is_wrapped")}

#: 归一化排序键：保证同输入同输出，便于固定种子复现。
SORT_KEYS: dict[str, tuple[str, ...]] = {
    "prices": ("date", "symbol", "available_at"),
    "market": ("date", "symbol", "available_at"),
    "derivs": ("date", "symbol", "available_at"),
    "meta": ("symbol", "available_at"),
    "unlocks": ("date", "symbol", "available_at"),
}


def ensure_utc(values: Any) -> pd.Series:
    """把任意时间输入转成 ``datetime64[ns, UTC]`` 的 Series（空输入也不丢时区）。"""

    if isinstance(values, pd.Series):
        series = pd.to_datetime(values, utc=True, errors="coerce")
    else:
        series = pd.Series(pd.to_datetime(list(values), utc=True, errors="coerce"))
    if series.dt.tz is None:
        series = series.dt.tz_localize(UTC)
    return series.dt.tz_convert(UTC).astype("datetime64[ns, UTC]")


def normalize_table(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    """按 schema 归一化单张表：补时区、转数值、转布尔、稳定排序。"""

    if name not in TABLE_COLUMNS:
        raise KeyError(f"未知数据表 {name!r}，可选：{list(TABLE_COLUMNS)}")
    if not isinstance(frame, pd.DataFrame):
        raise TypeError(f"表 {name} 必须是 DataFrame，实际 {type(frame).__name__}")

    missing = [col for col in TABLE_COLUMNS[name] if col not in frame.columns]
    if missing:
        raise ValueError(
            f"表 {name} 缺少必需列 {missing}；现有列 {list(frame.columns)}"
        )

    out = frame.copy()
    out["symbol"] = out["symbol"].astype(str)
    for col in DATETIME_COLUMNS[name]:
        out[col] = ensure_utc(out[col])
    for col in NUMERIC_COLUMNS[name]:
        out[col] = pd.to_numeric(out[col], errors="coerce").astype("float64")
    for col in BOOL_COLUMNS.get(name, ()):
        out[col] = out[col].fillna(False).astype(bool)

    sort_keys = [key for key in SORT_KEYS[name] if key in out.columns]
    return out.sort_values(sort_keys, kind="stable").reset_index(drop=True)


def validate_bundle(bundle: DataBundle) -> None:
    """检查 bundle 的结构与时间字段，发现问题时抛出带定位信息的异常。"""

    if not isinstance(bundle, DataBundle):
        raise TypeError(f"需要 DataBundle，实际 {type(bundle).__name__}")
    for name in TABLES:
        frame = getattr(bundle, name)
        if not isinstance(frame, pd.DataFrame):
            raise TypeError(f"bundle.{name} 必须是 DataFrame")
        missing = [col for col in TABLE_COLUMNS[name] if col not in frame.columns]
        if missing:
            raise ValueError(f"bundle.{name} 缺少必需列 {missing}")
        for col in DATETIME_COLUMNS[name]:
            dtype = frame[col].dtype
            if not isinstance(dtype, pd.DatetimeTZDtype):
                raise TypeError(f"bundle.{name}.{col} 必须是带时区时间，实际 {dtype}")
            if str(dtype.tz) != UTC:
                raise ValueError(f"bundle.{name}.{col} 必须为 UTC，实际 {dtype.tz}")
        if frame["available_at"].isna().any():
            raise ValueError(f"bundle.{name}.available_at 存在缺失值")
        if name in {"prices", "market", "derivs"}:
            late = frame["available_at"] < frame["date"]
            if bool(late.any()):
                row = frame.loc[late].iloc[0]
                raise ValueError(
                    f"bundle.{name} 存在 available_at 早于 date 的记录："
                    f"{row['symbol']} @ {row['date']}"
                )


@dataclass
class DataBundle:
    """五张长表的只读数据包，构造时自动按 schema 归一化并校验。"""

    prices: pd.DataFrame
    market: pd.DataFrame
    derivs: pd.DataFrame
    meta: pd.DataFrame
    unlocks: pd.DataFrame

    def __post_init__(self) -> None:
        for name in TABLES:
            object.__setattr__(self, name, normalize_table(name, getattr(self, name)))
        validate_bundle(self)

    def table(self, name: str) -> pd.DataFrame:
        """按名称取表，便于 loader / 报告代码遍历。"""

        if name not in TABLES:
            raise KeyError(f"未知数据表 {name!r}，可选：{list(TABLES)}")
        return getattr(self, name)

    def copy(self) -> DataBundle:
        """深拷贝，供对抗测试构造影子副本。"""

        return DataBundle(**{name: getattr(self, name).copy() for name in TABLES})

    def date_range(self) -> tuple[pd.Timestamp, pd.Timestamp]:
        """价格表覆盖的首末决策标签日。"""

        dates = self.prices["date"]
        if dates.empty:
            raise ValueError("bundle.prices 为空，无法确定日期范围")
        return dates.min(), dates.max()
