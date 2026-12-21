"""M01 离线归档与旧版发布切片。只取已指定的研究时段。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .contracts import (
    HOUR,
    PERP,
    PRODUCTS,
    SPOT,
    digest,
    hour,
    instant,
    instruments,
    positive,
    stamp,
    text,
)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
Q_IDENTITIES = {f"OKX:{market}:{name}": name for name, market in PRODUCTS.items()}


def read_archive(
    path,
    *,
    instrument_id,
    start,
    end,
    delay_seconds=None,
    price_type="trade",
    confirmed_only=None,
):
    """旧版 OKX 毫秒 CSV。缺接收时间时仅凭显式研究假设给出延迟。"""
    start, end = hour(start), hour(end)
    if (
        start >= end
        or instrument_id not in PRODUCTS
        or price_type not in ("trade", "mark", "index")
    ):
        raise ValueError("归档区间、品种或价格类型无效")
    if delay_seconds is not None:
        positive(delay_seconds, "delay_seconds")
    if confirmed_only is not None and type(confirmed_only) is not bool:
        raise ValueError("confirmed_only 须为布尔值")
    raw = Path(path).read_bytes()
    source = "okx_archive_csv"
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    required = {"ts", "open", "high", "low", "close", "volume"}
    if not required <= set(reader.fieldnames or ()):
        raise ValueError("CSV 缺少 ts、OHLC 或 volume")
    if "confirm" not in reader.fieldnames and confirmed_only is not True:
        raise ValueError("无 confirm 的历史归档须显式声明 confirmed_only=True 合成前提")
    for line, row in enumerate(reader, 2):
        if not row["ts"].isdigit():
            raise ValueError(f"第 {line} 行 ts 须为 UTC 毫秒整数")
        opening = EPOCH + timedelta(milliseconds=int(row["ts"]))
        if not start <= opening < end:
            continue
        closing = opening + HOUR
        confirm = row.get("confirm", "1")
        if confirm not in ("0", "1"):
            raise ValueError(f"第 {line} 行 confirm 无效")
        estimated = delay_seconds is not None
        ident = row.get("instId", instrument_id)
        if ident != instrument_id:
            raise ValueError(f"第 {line} 行 instId 不符")
        yield {
            "schema_version": "1.0",
            "exchange": "OKX",
            "exchange_symbol": ident,
            "instrument_id": ident,
            "market_type": PRODUCTS[ident],
            "kind": "bar",
            "source_id": source,
            "event_id": f"{row['ts']}-{confirm}-{row.get('revision_seq', '1')}",
            "data_version": "okx-archive-v5.0",
            "lifecycle": "btc-archive",
            "quality_status": row.get("quality_status", "valid"),
            "price_type": price_type,
            "calendar_id": "UTC",
            "timeframe": "1h",
            "volume_base": row["volume"] if ident == SPOT else None,
            "volume_contracts": row["volume"] if ident == PERP else None,
            **{field: row[field] for field in ("open", "high", "low", "close")},
            "revision_seq": int(row.get("revision_seq", "1")),
            "open_time": stamp(opening),
            "close_time": stamp(closing),
            "is_final": confirm == "1",
            "availability_basis": "estimated" if estimated else "unknown",
            "available_at": stamp(closing + timedelta(seconds=delay_seconds))
            if estimated
            else None,
            "availability_model_version": f"archive-close-plus-{delay_seconds}s-v1"
            if estimated
            else None,
            # 文件可能继续追加，逐行版本只取本行证据，整文件指纹由批次清单保存。
            "source_row_hash": digest(row),
            "source_line": line,
            "source_row": row,
            "timestamp_unit": "ms",
            "confirmed_basis": "confirm" if "confirm" in row else "archive_assumption",
        }


def read_jsonl(path):
    """将原始 JSON 行交给 stage，数据字段校验在持久化之后执行。"""
    with Path(path).open(encoding="utf-8-sig") as source:
        for ordinal, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                yield json.loads(line, parse_constant=_bad_constant)
            except ValueError as error:
                raise ValueError(f"第 {ordinal} 行不是合法 JSON") from error


def _bad_constant(value):
    raise ValueError("非法非有限数字")


def _published_record(index):
    body = json.loads(index["payload"], parse_constant=_bad_constant)
    ident = Q_IDENTITIES[index["instrument_id"]]
    if any(
        body[key] != index[key]
        for key in (
            "kind",
            "instrument_id",
            "revision_seq",
            "available_at",
            "availability_basis",
        )
    ):
        raise ValueError("发布索引与正文不符")
    kind = index["kind"]
    event_field = "open_time" if kind == "bar" else "funding_time"
    if (
        body[event_field] != index["event_time"]
        or body["schema_version"] != "1.0"
        or body["exchange"] != "OKX"
    ):
        raise ValueError("来源版本、市场或事件时间索引不符")
    if (
        body["exchange_symbol"] != ident
        or body["market_type"] != PRODUCTS[ident]
        or body["quality_status"] not in ("valid", "invalid")
    ):
        raise ValueError("来源产品身份或质量不符")
    if kind == "bar" and (body["is_final"] is not True or body["timeframe"] != "1h"):
        raise ValueError("非已确认的 BTC 小时线")
    if "content_hash" in body:
        core = {
            key: value
            for key, value in body.items()
            if key not in ("content_hash", "version_id")
        }
        if digest(core) != body["content_hash"]:
            raise ValueError("旧库已发布正文摘要不符")
    result = {
        **body,
        "instrument_id": ident,
        "lifecycle": "btc-published",
        "upstream_instrument_id": body["instrument_id"],
        "upstream_payload_sha256": hashlib.sha256(
            index["payload"].encode()
        ).hexdigest(),
    }
    if kind == "bar" and ident == PERP and body["source_id"] == "okx_workspace_archive":
        result["volume_contracts"] = body["source_row"]["volume"]
    for key in ("raw_id", "version_id", "content_hash"):
        if key in result:
            result["upstream_" + key] = result.pop(key)
    if kind == "funding_settlement":
        if ident != PERP:
            raise ValueError("结算产品必须是 BTC 永续")
        result["version"] = body.get("version", body["data_version"])
    return result


def read_published(
    path, *, ids, start, end, as_of, allow_estimated=False, kinds=("bar",)
):
    """quant-data-engine 仅以 mode=ro 打开，按指定区间及截止读取所有合格修订。"""
    selected = instruments(ids)
    kinds = tuple(kinds)
    if (
        not kinds
        or set(kinds) - {"bar", "funding_settlement"}
        or type(allow_estimated) is not bool
    ):
        raise ValueError("发布读取类型或 estimated 开关不合法")
    if instant(start) >= instant(end):
        raise ValueError("读取范围为空")

    def old_time(value):
        return instant(value).isoformat(timespec="microseconds")

    source_ids = [k for k, v in Q_IDENTITIES.items() if v in selected]
    sql = f"""SELECT kind,instrument_id,revision_seq,available_at,event_time,availability_basis,payload
        FROM published_versions WHERE (eligible=1 OR (eligible=0 AND
            CASE WHEN json_valid(payload) THEN json_extract(payload,'$.quality_status') END='invalid'
            AND kind='bar' AND json_extract(payload,'$.is_final')=1))
        AND kind IN ({",".join("?" for _ in kinds)}) AND instrument_id IN ({",".join("?" for _ in source_ids)})
        AND event_time>=? AND event_time<? AND available_at<=?
        AND (availability_basis='observed' OR (availability_basis='estimated' AND ?))
        ORDER BY event_time,instrument_id,available_at,revision_seq"""
    uri = Path(path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            sql,
            (
                *kinds,
                *source_ids,
                old_time(start),
                old_time(end),
                old_time(as_of),
                allow_estimated,
            ),
        )
        for index in rows:
            try:
                yield _published_record(index)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(
                    f"发布记录 {index['event_time']} rev={index['revision_seq']} 无效，{error}"
                ) from error


def funding_source(*, published=(), scenario=()):
    """唯一来源必须在任何入账发生前确定。"""
    published = list(published)
    scenario = list(scenario)
    if published and scenario:
        raise ValueError("FUNDING_SOURCE_CONFLICT 场景与数据库不得同时结算")
    source = "database" if published else "scenario" if scenario else "none"
    selected = {}
    for record in published or scenario:
        event = record["event"]
        if event["instrument_id"] != PERP:
            raise ValueError("结算产品不符")
        key = stamp(event["funding_time"])
        text(record["settlement_id"], "settlement_id")
        if selected.setdefault(key, record) != record:
            raise ValueError("FUNDING_SOURCE_CONFLICT 同一时刻结算不同")
    return {"source": source, "settlements": [selected[k] for k in sorted(selected)]}


def source_manifest(records, *, archive_path=None):
    """覆盖区间按市场时间统计，另保留来源修订、原始单位与可得证据。"""
    records = list(records)
    if not records:
        raise ValueError("空切片不构成来源证据")

    def time(row):
        return next(
            row[k]
            for k in ("open_time", "funding_time", "event_time", "effective_from")
            if k in row
        )

    raw_times = [stamp(time(r)) for r in records]
    return {
        "source_ids": sorted({row["source_id"] for row in records}),
        "products": sorted({row["instrument_id"] for row in records}),
        "market_types": sorted({row["market_type"] for row in records}),
        "price_types": sorted(
            {row["price_type"] for row in records if "price_type" in row}
        ),
        "availability_basis": sorted({row["availability_basis"] for row in records}),
        "timestamp_units": sorted(
            {row.get("timestamp_unit", "ISO-8601") for row in records}
        ),
        "timezone": "UTC",
        "price_unit": "USDT/BTC",
        "quantity_units": {
            i: "BTC" if i == SPOT else "contracts"
            for i in sorted({r["instrument_id"] for r in records})
        },
        "first_event": min(raw_times),
        "last_event": max(raw_times),
        "records": len(records),
        "revisions": sorted({r["revision_seq"] for r in records}),
        "file_hashes": [hashlib.sha256(Path(archive_path).read_bytes()).hexdigest()]
        if archive_path is not None
        else [],
        "slice_hash": digest(records),
    }


class ReadOnlyAdapter:
    """只交接原始账户副本，模拟请求唯一执行端由 M08 提供。"""

    def __init__(self, pages=()):
        self.pages = [json.loads(json.dumps(p, allow_nan=False)) for p in pages]

    def read_account(self, as_of, cursor=0):
        if type(cursor) is not int or cursor < 0:
            raise ValueError("无效账户游标")
        if cursor >= len(self.pages):
            return {"status": "pending", "reasons": ["NO_PAGE"]}
        page = self.pages[cursor]
        if stamp(page["as_of"]) != stamp(as_of) or page["cursor"] != cursor:
            return {"status": "pending", "reasons": ["PAGE_GAP_OR_TIME_CHANGED"]}
        return json.loads(json.dumps(page, allow_nan=False))

    def send_order(self, request):
        raise PermissionError("READ_ONLY 外部投递关闭")

    def cancel_order(self, reference):
        raise PermissionError("READ_ONLY 外部撤销关闭")

    def query_order(self, reference):
        raise PermissionError("NO_ENDPOINT 仅 M08 具备离线补查")
