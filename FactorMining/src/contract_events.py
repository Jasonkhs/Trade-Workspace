"""日线合约事件。分开处理信号时已知的限制和成交时实际生效的限制。"""

import hashlib
import json

import pandas as pd

# configs/crypto_pilot.yaml 的 data.contract_events，经 JSON 按键排序、去空白后取摘要。
# 固定试点不可通过删改配置倒推名次或用日内结算后的收盘价。通用面板可不含事件。
_PILOT_EVENTS_SHA256 = (
    "6b2af8cbaef308cc23653a72266490c096d83287cfe12f13dbd5d6f2eb53cb3d"
)
_TIMES = ("available_at", "no_open_at", "settlement_at")


def contract_events(cfg: dict, symbols, *, pilot=False) -> list:
    data = cfg["data"]
    rows = data.get("contract_events", [])
    if not isinstance(rows, list):
        raise ValueError("合约事件 contract_events 必须为数组")
    if (pilot or data.get("kind") == "crypto_pilot") and (
        len(symbols) == 30 or {"WAVESUSDT", "OCEANUSDT"}.intersection(symbols)
    ):
        payload = json.dumps(rows, sort_keys=True, separators=(",", ":"))
        if hashlib.sha256(payload.encode()).hexdigest() != _PILOT_EVENTS_SHA256:
            raise ValueError("缺少或修改了试点合约事件，请核对 crypto_pilot.yaml")
    if rows and data.get("freq", "1d") != "1d":
        raise ValueError("合约事件仅适用于 UTC 日线")
    parsed, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"symbol", "source", *_TIMES}:
            raise ValueError("合约事件字段不完整或包含未知字段")
        if not all(isinstance(v, str) and v.strip() for v in row.values()):
            raise ValueError("合约事件必须使用非空字符串和带时区的 UTC 时间")
        symbol = row["symbol"]
        if symbol in seen:
            raise ValueError(f"合约事件重复 {symbol}")
        seen.add(symbol)
        times = [pd.Timestamp(row[key]) for key in _TIMES]
        if any(
            pd.isna(t) or t.tz is None or t.utcoffset() != pd.Timedelta(0)
            for t in times
        ):
            raise ValueError(f"{symbol} 合约事件必须提供 UTC 时间")
        known, no_open, settlement = [t.tz_localize(None) for t in times]
        if no_open > settlement:
            raise ValueError(f"{symbol} 禁止开仓不能晚于自动结算")
        if symbol in symbols:
            parsed.append((symbol, known, no_open, settlement))
    return parsed


def _daily_close(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    if index.tz is not None:
        index = index.tz_convert("UTC").tz_localize(None)
    if not index.equals(index.normalize()):
        raise ValueError("合约事件要求使用 UTC 开盘日作为日线索引")
    return index + pd.Timedelta(days=1) - pd.Timedelta(milliseconds=1)


def restrict_signals(eligible: pd.DataFrame, cfg: dict) -> None:
    """在按流动性排序前，只排除 t 收盘已经知道不能按计划入场或退出的合约。"""
    events = contract_events(cfg, eligible.columns)
    if not events:
        return
    horizon = cfg.get("backtest", {}).get("rebalance_bars", 1)
    decision = _daily_close(eligible.index)
    entry = decision + pd.Timedelta(days=1)
    exit_at = entry + pd.Timedelta(days=horizon)
    for symbol, known, no_open, settlement in events:
        blocked = (decision >= known) & ((entry >= no_open) | (exit_at >= settlement))
        eligible.loc[blocked, symbol] = False


def execution_masks(
    tradable: pd.DataFrame, cfg: dict
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """开仓和退出权限分别判断。事前未知的结算也会使实际退出不可估值。"""
    events = contract_events(cfg, tradable.columns)
    if not events:
        return tradable, tradable
    close_at = _daily_close(tradable.index)
    opening = tradable.copy()
    for symbol, _, no_open, settlement in events:
        opening.loc[close_at >= no_open, symbol] = False
        tradable.loc[close_at >= settlement, symbol] = False
    return opening, tradable
