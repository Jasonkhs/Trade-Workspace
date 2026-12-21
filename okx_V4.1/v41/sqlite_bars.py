"""将数据引擎已发布的 BTC 小时成交 K 线映射到离线回放。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from .data import HOUR, OKX_IDS, Bar, number

IDENTITIES = {
    f"OKX:{market_type}:{symbol}": (symbol, market_type)
    for symbol, market_type in zip(OKX_IDS, ("spot", "perpetual"), strict=True)
}


def read_data_engine_bars(path, decision_times, *, lookback_hours, allow_estimated):
    """读取决策窗口内的所有合格修订，具体时点的选择仍由 BarBook 完成。"""
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        if not decision_times:
            return []
        first_end = _hour_start(min(decision_times))
        last_decision = max(decision_times)
        bases = ("observed", "estimated" if allow_estimated else "observed")
        rows = connection.execute(
            """SELECT instrument_id, revision_seq, event_time, available_at,
                      availability_basis, payload
               FROM published_versions
               WHERE kind = 'bar' AND instrument_id IN (?, ?)
                 AND event_time >= ? AND event_time < ? AND available_at <= ?
                 AND availability_basis IN (?, ?) AND eligible = 1
               ORDER BY event_time, instrument_id, available_at, revision_seq""",
            (
                *IDENTITIES,
                (first_end - lookback_hours * HOUR).isoformat(timespec="microseconds"),
                _hour_start(last_decision).isoformat(timespec="microseconds"),
                last_decision.isoformat(timespec="microseconds"),
                *bases,
            ),
        )
        bars = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
                if payload["price_type"] == "trade" and payload["calendar_id"] == "UTC":
                    bars.append(_read_bar(payload, row))
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(
                    f"无效的 SQLite 行情 {row['instrument_id']} "
                    f"{row['event_time']} rev={row['revision_seq']}：{error}"
                ) from error
        return bars


def _hour_start(time):
    return time.replace(minute=0, second=0, microsecond=0)


def _read_bar(payload, row):
    symbol, market_type = IDENTITIES[row["instrument_id"]]
    if (
        payload["schema_version"] != "1.0"
        or payload["exchange"] != "OKX"
        or payload["exchange_symbol"] != symbol
        or payload["market_type"] != market_type
        or payload["kind"] != "bar"
        or payload["instrument_id"] != row["instrument_id"]
        or payload["timeframe"] != "1h"
        or payload["is_final"] is not True
        or payload["quality_status"] != "valid"
    ):
        raise ValueError("产品身份、契约版本或 K 线状态不一致")
    if (
        payload["open_time"] != row["event_time"]
        or payload["available_at"] != row["available_at"]
        or payload["availability_basis"] != row["availability_basis"]
        or payload["revision_seq"] != row["revision_seq"]
    ):
        raise ValueError("行情内容与版本索引不一致")
    opening = datetime.fromisoformat(payload["open_time"])
    closing = datetime.fromisoformat(payload["close_time"])
    if closing != opening + HOUR or closing.utcoffset() != timedelta(0):
        raise ValueError("收盘时间必须为下一 UTC 小时边界")
    source_id = payload["source_id"]
    if not isinstance(source_id, str):
        raise ValueError("缺少有效来源标识")
    raw_row = payload.get("source_row", {})
    if not isinstance(raw_row, dict):
        raise ValueError("原始行须为对象")
    if (
        raw_row.get("instId") not in (None, "", symbol)
        or raw_row.get("confirm", "1") != "1"
    ):
        raise ValueError("原始行标的或收盘确认与发布记录不一致")
    if market_type == "spot":
        volume = payload.get("volume_base")
    elif source_id == "okx_workspace_archive":
        # 已核对的 OKX 归档使用产品原生量，永续为张数。
        volume = raw_row.get("volume")
    else:
        volume = raw_row.get("volume_contracts")
    if volume is None:
        raise ValueError("缺少产品原生单位的成交量")
    if type(volume) not in (str, int):
        raise ValueError("成交量须用十进制字符串或整数")
    return Bar(
        inst_id=symbol,
        price_type="trade",
        calendar_id="UTC",
        open_at=opening,
        available_at=datetime.fromisoformat(payload["available_at"]),
        revision_seq=payload["revision_seq"],
        is_final=True,
        availability_basis=payload["availability_basis"],
        source_id=source_id,
        volume=number(volume),
        **{field: number(payload[field]) for field in ("open", "high", "low", "close")},
    )
