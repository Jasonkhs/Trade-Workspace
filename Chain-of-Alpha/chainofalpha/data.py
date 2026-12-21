"""日线长表与标签。每一行宽表对应同一交易日，缺失行情不向前补。"""

from __future__ import annotations

import csv
from numbers import Integral
from pathlib import Path

import numpy as np
import pandas as pd

_PRICE_COLUMNS = ("open", "high", "low", "close")
_REQUIRED = ("date", "symbol", *_PRICE_COLUMNS, "volume")
_OPTIONAL = ("amount", "vwap", "change", "benchmark_close", "in_universe")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "＝", "＋", "－", "＠")
# 允许供应商独立舍入成交均价，但拒绝“元/手”与“元/股”等明显的单位混用。
_VWAP_TOLERANCE = 0.005


def _read_daily_csv(path: str | Path, required: tuple[str, ...]) -> pd.DataFrame:
    """禁止把证券代码解析为数字或将真实股票代码 NA 当成缺值。"""
    source = Path(path)
    try:
        with source.open(encoding="utf-8-sig", newline="") as handle:
            header = next(csv.reader(handle), [])
            if not header or len(set(header)) != len(header) or "" in header:
                raise ValueError("CSV 表头为空、缺列名或有重名列")
            missing = sorted(set(required).difference(header))
            if missing:
                raise ValueError(f"CSV 缺少必填列 {', '.join(missing)}")
            handle.seek(0)
            rows = pd.read_csv(
                handle,
                dtype={"date": "string", "symbol": "string"},
                keep_default_na=False,
                # 空白的数值列直接按缺测导入，大面板无需先加载成整列字符串。
                na_values={
                    name: [""] for name in header if name not in ("date", "symbol")
                },
                low_memory=False,
            )
    except (OSError, csv.Error, ValueError) as error:
        raise ValueError(
            f"无法读取 {source}，请检查路径与 UTF-8 CSV 格式。{error}"
        ) from error
    if rows.empty or not isinstance(rows.index, pd.RangeIndex):
        raise ValueError(f"{source} 无数据行或行字段数超出表头列数")
    raw_dates = rows["date"].str.strip()
    dates = pd.to_datetime(raw_dates, format="%Y-%m-%d", errors="coerce")
    if dates.isna().any():
        raise ValueError("date 必须为有效的 YYYY-MM-DD 交易日期")
    rows["date"] = dates
    if "symbol" in required:
        raw_symbols = rows["symbol"]
        if raw_symbols.isna().any():
            raise ValueError("symbol 不能为空")
        # 预测与持仓 CSV 以代码为列名。先检查原文，避免 strip 隐去制表符等
        # 控制字符，再检查列名冲突与表格公式前缀。普通代码保留前导零和内部标点。
        for raw in raw_symbols.unique():
            if not raw.isprintable():
                raise ValueError("symbol 不允许控制字符或不可见字符")
            symbol = raw.strip()
            if not symbol or symbol.casefold() == "date":
                raise ValueError("symbol 不能为空或与保留列 date 重名")
            if symbol.startswith(_FORMULA_PREFIXES):
                raise ValueError("symbol 不能以表格公式符号开头")
        rows["symbol"] = raw_symbols.str.strip()

    keys = ["date", "symbol"] if "symbol" in required else ["date"]
    duplicate = rows.duplicated(keys)
    if duplicate.any():
        first = rows.loc[duplicate, keys].iloc[0]
        raise ValueError(f"重复的 {', '.join(keys)} 记录：{first.to_dict()}")

    optional = _OPTIONAL if "symbol" in required else ()
    for name in (*required, *optional):
        if name in keys or name not in rows:
            continue
        values = rows[name]
        if pd.api.types.is_bool_dtype(values):
            raise ValueError(f"{name} 不能是布尔值")
        # 部分可选行情可暂缺，但不允许用非数值文本冒充有效数值。
        if not pd.api.types.is_numeric_dtype(values):
            values = values.astype("string").str.strip()
            values = values.mask(values.eq(""))
        try:
            numbers = pd.to_numeric(values, errors="raise").astype("float64")
        except (ValueError, TypeError, OverflowError) as error:
            raise ValueError(f"{name} 包含非法数值") from error
        if numbers.isna().all() or (name in required and numbers.isna().any()):
            raise ValueError(f"{name} 列全空或必填数据缺失")
        if np.isinf(numbers.to_numpy()).any():
            raise ValueError(f"{name} 不允许非有限数值")
        rows[name] = numbers
    return rows


def _check_market(rows: pd.DataFrame) -> None:
    if any((rows[column] <= 0).any() for column in _PRICE_COLUMNS):
        raise ValueError("open、high、low、close 均应为正数")
    for name in ("open", "close"):
        if not rows[name].between(rows["low"], rows["high"]).all():
            raise ValueError(f"OHLC 价格矛盾，须满足 low ≤ {name} ≤ high")
    if (rows["volume"] < 0).any():
        raise ValueError("成交量 volume 不得为负数")
    if "amount" in rows:
        amount = rows["amount"]
        if (amount < 0).any() or (
            amount.notna() & (amount.eq(0) != rows["volume"].eq(0))
        ).any():
            raise ValueError("amount 与 volume 必须非负，且有成交时二者均须为正")
    if "vwap" in rows and (rows["vwap"] <= 0).any():
        raise ValueError("有记录的 vwap 必须为正数")
    if "in_universe" in rows and not rows["in_universe"].isin([0, 1]).all():
        raise ValueError("in_universe 每行必须为 0 或 1")


def _complete_trading_fields(rows: pd.DataFrame) -> None:
    """按一致单位推导金额或均价。没有量价依据时不能用收盘价代替。"""
    if "amount" not in rows and "vwap" not in rows:
        return
    volume = rows["volume"]
    if "amount" not in rows:
        rows["amount"] = volume * rows["vwap"]
    elif "vwap" in rows:
        rows["amount"] = rows["amount"].fillna(volume * rows["vwap"])

    implied = rows["amount"] / volume.where(volume > 0)
    if "vwap" in rows:
        relative_error = (rows["vwap"] / implied - 1).abs()
        if (relative_error > _VWAP_TOLERANCE).any():
            raise ValueError("vwap 与 amount/volume 不符，请核对成交量单位及复权方式")
        rows["vwap"] = rows["vwap"].fillna(implied)
    elif implied.notna().any():
        rows["vwap"] = implied
    if np.isinf(rows["amount"].to_numpy()).any():
        raise ValueError("成交金额超出数值范围")
    if "vwap" in rows:
        # 同一口径下，日内成交价格的加权平均也应落在价格区间内。
        average = rows["vwap"]
        if (average < rows["low"] * (1 - _VWAP_TOLERANCE)).any() or (
            average > rows["high"] * (1 + _VWAP_TOLERANCE)
        ).any():
            raise ValueError("vwap 超出当日 high/low 范围，请检查价格与成交量单位")


def load_inputs(
    path: str | Path,
) -> tuple[dict[str, pd.DataFrame], pd.Series | None, pd.DataFrame]:
    """一次读取行情、可选基准与当日股票池，不用股票池回溯筛选历史价格。"""
    rows = _read_daily_csv(path, _REQUIRED)
    _check_market(rows)
    _complete_trading_fields(rows)
    benchmark = None
    if "benchmark_close" in rows:
        groups = rows.groupby("date", sort=True)["benchmark_close"]
        if (rows["benchmark_close"] <= 0).any() or (groups.nunique() != 1).any():
            raise ValueError("benchmark_close 每个交易日必须有且仅有一个不同的正收盘价")
        benchmark = groups.first().rename("close")

    columns = [
        name
        for name in (*_PRICE_COLUMNS, "volume", "amount", "vwap", "change")
        if name in rows
    ]
    # 先对齐全市场日期。若某股 t 缺行，其 t+1 涨跌额不会取 t-1 作为基准。
    panel_columns = columns + (["in_universe"] if "in_universe" in rows else [])
    panel = rows.set_index(["date", "symbol"])[panel_columns].unstack(
        "symbol", sort=True
    )
    fields = {name: panel[name] for name in columns}
    # change 表示收盘价的绝对涨跌额。按单元格补缺，未来新增的非空值不能
    # 决定过去整列是用供应商数据还是相邻交易日收盘差。
    changes = fields["close"].diff()
    fields["change"] = (
        fields["change"].fillna(changes) if "change" in fields else changes
    )
    universe = (
        panel["in_universe"].eq(1) if "in_universe" in rows else fields["close"].notna()
    )
    return fields, benchmark, universe


def load_market_with_benchmark(
    path: str | Path,
) -> tuple[dict[str, pd.DataFrame], pd.Series | None]:
    """读取行情与同表的基准价格。有动态股票池时请用 load_inputs。"""
    fields, benchmark, _ = load_inputs(path)
    return fields, benchmark


def load_market(path: str | Path) -> dict[str, pd.DataFrame]:
    """只返回可作为因子输入的行情表。"""
    return load_market_with_benchmark(path)[0]


def load_benchmark(path: str | Path) -> pd.Series:
    """读取独立的 date,close 基准文件，不插值、不补齐。"""
    rows = _read_daily_csv(path, ("date", "close"))
    if (rows["close"] <= 0).any():
        raise ValueError("基准 close 必须为正数")
    return rows.set_index("date")["close"].sort_index()


def forward_returns(close: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """第 5.1 节的 h 日标签 y[t] = close[t+h] / close[t] - 1。

    调用方按训练、验证、测试分别传入所属区间的价格表，区间末尾 h 行没有
    成熟标签。缺失的 t 或 t+h 收盘不会通过填充或按股票跳行而被悄悄替代。
    """
    if isinstance(horizon, bool) or not isinstance(horizon, Integral) or horizon < 1:
        raise ValueError("horizon 必须为正整数交易日")
    if not close.index.is_unique or not close.index.is_monotonic_increasing:
        raise ValueError("close 必须按交易日期严格升序排列")
    if not close.columns.is_unique:
        raise ValueError("close 存在重复股票代码")
    if horizon >= len(close):
        return pd.DataFrame(np.nan, index=close.index, columns=close.columns)
    result = close.shift(-int(horizon)) / close - 1.0
    return result.where(np.isfinite(result))
