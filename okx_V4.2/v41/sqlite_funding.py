"""将数据引擎已发布的 BTC 永续结算事件映射到离线账本。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from .data import number
from .pme.contracts import FundingEvent

INSTRUMENT = "OKX:perpetual:BTC-USDT-SWAP"


def read_data_engine_funding(path, account, through, *, allow_estimated):
    """按结算时点的仓位计费，发布时模拟入账。"""
    if through.utcoffset() != timedelta(0) or through < account.available_at:
        raise ValueError("资金费读取截止须为不早于回放开始的 UTC 时点")
    bases = ("observed", "estimated" if allow_estimated else "observed")
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        records = connection.execute(
            """SELECT event_time, available_at, availability_basis, payload
               FROM published_versions
               WHERE kind = 'funding_settlement' AND instrument_id = ?
                 AND event_time >= ? AND available_at BETWEEN ? AND ?
                 AND availability_basis IN (?, ?) AND eligible = 1
               ORDER BY event_time, available_at, revision_seq""",
            (
                INSTRUMENT,
                account.event_at.isoformat(timespec="microseconds"),
                account.available_at.isoformat(timespec="microseconds"),
                through.isoformat(timespec="microseconds"),
                *bases,
            ),
        )
        events = {}
        for record in records:
            try:
                event = _funding_event(record)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(
                    f"无效的 SQLite 资金费结算 {record['event_time']}：{error}"
                ) from error
            first = events.setdefault(event.effective_at, event)
            if (event.event_id, event.mark, event.rate) != (
                first.event_id,
                first.mark,
                first.rate,
            ):
                raise ValueError(
                    f"资金费结算存在冲突修订：{event.effective_at.isoformat()}"
                )
    return tuple(events.values())


def _funding_event(record):
    row = json.loads(record["payload"])
    if (
        row["schema_version"] != "1.0"
        or row["kind"] != "funding_settlement"
        or row["instrument_id"] != INSTRUMENT
        or row["exchange"] != "OKX"
        or row["exchange_symbol"] != "BTC-USDT-SWAP"
        or row["market_type"] != "perpetual"
        or row["quality_status"] != "valid"
        or row["funding_time"] != record["event_time"]
        or row["available_at"] != record["available_at"]
        or row["availability_basis"] != record["availability_basis"]
    ):
        raise ValueError("结算内容与产品身份、质量或时间索引不一致")
    effective_at = datetime.fromisoformat(row["funding_time"])
    booked_at = datetime.fromisoformat(row["available_at"])
    if (
        effective_at.utcoffset() != timedelta(0)
        or booked_at.utcoffset() != timedelta(0)
        or booked_at < effective_at
    ):
        raise ValueError("结算和发布时间不符合 UTC 先后关系")
    settlement_id = row["settlement_id"]
    if not isinstance(settlement_id, str) or not settlement_id.strip():
        raise ValueError("缺少结算 ID")
    raw_mark, raw_rate = row["mark_price_at_settlement"], row["funding_rate"]
    if type(raw_mark) not in (str, int) or type(raw_rate) not in (str, int):
        raise ValueError("标记价格和费率须为十进制字符串或整数")
    mark, rate = number(raw_mark), number(raw_rate)
    if mark <= 0:
        raise ValueError("结算标记价格须为正")
    return FundingEvent(
        event_id=f"data-engine-funding:{INSTRUMENT}:{effective_at.isoformat()}:{settlement_id}",
        effective_at=effective_at,
        booked_at=booked_at,
        mark=mark,
        rate=rate,
    )
