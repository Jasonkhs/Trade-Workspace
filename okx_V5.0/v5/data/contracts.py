"""数据侧的 UTC、单位、冻结头部和原始事件校验。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

HOUR = timedelta(hours=1)
SPOT, PERP = "BTC-USDT", "BTC-USDT-SWAP"
PRODUCTS = {SPOT: "spot", PERP: "perpetual"}
FIELDS = (
    "last_price",
    "bid_price",
    "ask_price",
    "mark_price",
    "index_price",
    "funding_rate_estimated",
    "next_funding_time",
)
CLOCK = ("received_at", "ingested_at", "validated_at", "available_at")
QUALITY = {"valid", "partial", "stale", "missing", "invalid"}
HEADER = (
    "schema_version",
    "as_of",
    "generated_at",
    "available_at",
    "valid_until",
    "source_versions",
    "quality_status",
)
SPEC = (
    "instrument_id",
    "market_type",
    "base_asset",
    "quote_asset",
    "settlement_asset",
    "tick_size",
    "lot_size",
    "min_notional",
    "contract_multiplier",
    "min_qty",
    "max_qty",
    "status",
    "funding_interval_hours",
    "margin_tiers",
    "effective_from",
    "effective_to",
    "spec_version",
)
FEES = (
    "instrument_id",
    "account_tier",
    "maker_rate",
    "taker_rate",
    "fee_asset",
    "effective_from",
    "effective_to",
    "schedule_version",
)
FUNDING = (
    "instrument_id",
    "funding_time",
    "funding_rate",
    "mark_price_at_settlement",
    "funding_interval_hours",
    "version",
)


def canonical(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("时刻缺少 UTC 偏移")
    return value.astimezone(UTC)


def stamp(value):
    # 固定六位小数，SQLite 按字符串排序时与 UTC 时间顺序一致。
    return instant(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def hour(value):
    result = instant(value)
    if result.minute or result.second or result.microsecond:
        raise ValueError("应为 UTC 整点")
    return result


def text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 须为非空字符串")
    return value


def positive(value, field):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError(f"{field} 须为正整数")
    return value


def finite(value, field):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{field} 须为有限数")
    return float(value)


def money(value, field, *, above_zero=False, nonnegative=False):
    if not isinstance(value, str) or not re.fullmatch(
        r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?", value
    ):
        raise ValueError(f"{field} 须为十进制字符串")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} 数值无效") from exc
    if not number.is_finite() or abs(number.adjusted()) > 100:
        raise ValueError(f"{field} 数值超界")
    if (above_zero and number <= 0) or (nonnegative and number < 0):
        raise ValueError(f"{field} 符号不合法")
    return number


def instruments(values):
    result = list(values)
    if not result or len(set(result)) != len(result) or set(result) - set(PRODUCTS):
        raise ValueError("instrument_ids 缺失、重复或不是首版 BTC 产品")
    return result


def header(as_of, published_at, valid_until, versions, quality="valid"):
    result = dict(
        schema_version="1.0",
        as_of=stamp(as_of),
        generated_at=stamp(published_at),
        available_at=stamp(published_at),
        valid_until=stamp(valid_until) if valid_until is not None else None,
        source_versions=versions,
        quality_status=quality,
    )
    check_header(result)
    return result


def check_header(record, *, at=None, dynamic=True):
    for key in HEADER:
        if key not in record:
            raise ValueError(f"缺少 {key}")
    if record["schema_version"] != "1.0":
        raise ValueError("不支持的 schema_version")
    if not isinstance(record["source_versions"], dict) or not record["source_versions"]:
        raise ValueError("缺少 source_versions")
    if record["quality_status"] not in QUALITY:
        raise ValueError("quality_status 无效")
    available = instant(record["available_at"])
    if not instant(record["as_of"]) <= instant(record["generated_at"]) <= available:
        raise ValueError("as_of、generated_at、available_at 顺序不正确")
    if at is None:
        return
    if record["quality_status"] != "valid":
        raise ValueError("quality_status 不合格")
    if available > instant(at):
        raise ValueError("available_at 尚不可用")
    if dynamic and (
        not record["valid_until"] or instant(at) >= instant(record["valid_until"])
    ):
        raise ValueError("valid_until 无效或已过期")


def _times(row):
    basis = row["availability_basis"]
    if basis not in ("observed", "estimated", "unknown"):
        raise ValueError("availability_basis 不明")
    for name in CLOCK:
        row[name] = stamp(row[name]) if row.get(name) is not None else None
    times = [row[name] for name in CLOCK if row[name] is not None]
    if times != sorted(times) or (basis == "unknown") != (row["available_at"] is None):
        raise ValueError("接收、入库、验证、发布时刻矛盾")
    if basis == "observed" and len(times) != len(CLOCK):
        raise ValueError("实录缺少接收、入库、验证或发布证据")
    if basis == "estimated":
        text(row.get("availability_model_version"), "availability_model_version")


def _bar(row):
    if (
        row["calendar_id"] != "UTC"
        or row["timeframe"] != "1h"
        or row["price_type"] not in ("trade", "mark", "index")
    ):
        raise ValueError("K 线价型、周期或日历无效")
    if type(row["is_final"]) is not bool:
        raise ValueError("is_final 须为布尔值")
    source = row.get("source_row", {})
    if "confirm" in source and str(source["confirm"]) != (
        "1" if row["is_final"] else "0"
    ):
        raise ValueError("原始 confirm 与 is_final 不符")
    if source.get("instId") not in (None, "", row["instrument_id"]):
        raise ValueError("原始 instId 与 instrument_id 不符")
    start, end = hour(row["open_time"]), instant(row["close_time"])
    convention = row.get("end_convention", "exclusive")
    if convention == "inclusive_ms":
        end += timedelta(milliseconds=1)
    elif convention != "exclusive":
        raise ValueError("未知结束边界")
    if end != start + HOUR:
        raise ValueError("close_time 与 open_time 非相隔一小时")
    row["open_time"], row["close_time"] = stamp(start), stamp(end)
    row["end_convention"] = "exclusive"
    dimensions = [
        row[k]
        for k in ("calendar_id", "timeframe", "price_type", "open_time", "is_final")
    ]
    if row["quality_status"] == "invalid" and row["is_final"]:
        # 来源明确作废一根终值时，校验其身份、时间和修订即可。不可再使用其报价。
        return dimensions, row["open_time"], row["close_time"]
    opening, high, low, closing = (
        money(row[f], f, above_zero=True) for f in ("open", "high", "low", "close")
    )
    if not low <= min(opening, closing) <= max(opening, closing) <= high:
        raise ValueError("OHLC 超出高低区间")
    for name in ("volume_base", "volume_quote", "volume_contracts"):
        if row.get(name) is not None:
            money(row[name], name, nonnegative=True)
    if row["market_type"] == "spot" and row.get("volume_contracts") is not None:
        raise ValueError("现货不能以张数记录成交量")
    if row.get("price_unit", "USDT/BTC") != "USDT/BTC":
        raise ValueError("price_unit 不是 USDT/BTC")
    return (
        dimensions,
        row["open_time"],
        row["close_time"] if row["is_final"] else row["open_time"],
    )


def _rule(row):
    row["effective_from"] = start = stamp(row["effective_from"])
    end = row["effective_to"]
    if end is not None:
        row["effective_to"] = stamp(end)
        if row["effective_to"] <= start:
            raise ValueError("effective_to 早于生效时刻")
    if row["kind"] == "fee_schedule":
        text(row["schedule_version"], "schedule_version")
        for key in ("maker_rate", "taker_rate"):
            if abs(money(row[key], key)) >= 1:
                raise ValueError(f"{key} 费率单位应为小数")
        if row["fee_asset"] not in ("BTC", "USDT"):
            raise ValueError("fee_asset 不支持")
        return [start, text(row["account_tier"], "account_tier")], start, None
    text(row["spec_version"], "spec_version")
    if (row["base_asset"], row["quote_asset"], row["settlement_asset"]) != (
        "BTC",
        "USDT",
        "USDT",
    ):
        raise ValueError("base_asset/quote_asset/settlement_asset 与 BTC/USDT 不符")
    for key in ("tick_size", "lot_size", "min_qty", "max_qty", "contract_multiplier"):
        money(row[key], key, above_zero=True)
    money(row["min_notional"], "min_notional", nonnegative=True)
    if Decimal(row["max_qty"]) < Decimal(row["min_qty"]) or row["status"] not in (
        "trading",
        "halted",
        "delisted",
    ):
        raise ValueError("数量范围或 status 无效")
    tiers = row["margin_tiers"]
    if not isinstance(tiers, list):
        raise ValueError("margin_tiers 不是列表")
    if row["market_type"] == "spot":
        if (
            row["funding_interval_hours"] is not None
            or Decimal(row["contract_multiplier"]) != 1
            or tiers
        ):
            raise ValueError("现货无资金费和保证金档位，乘数须为一")
    else:
        positive(row["funding_interval_hours"], "funding_interval_hours")
        if not tiers:
            raise ValueError("margin_tiers 缺失")
    last = Decimal(0)
    for tier in tiers:
        cap = money(tier["notional_cap"], "notional_cap", above_zero=True)
        leverage = money(tier["max_leverage"], "max_leverage", above_zero=True)
        maintenance = money(
            tier["maintenance_margin_rate"], "maintenance_margin_rate", nonnegative=True
        )
        if cap <= last or leverage < 1 or maintenance >= 1:
            raise ValueError("保证金档位无效")
        last = cap
    return [start], start, None


def normalize(raw):
    """由原始证据生成规范行，返回序列维度与市场事件时间。"""
    if not isinstance(raw, dict):
        raise ValueError("每条事件应为 JSON 对象")
    row = dict(raw)
    if "raw_id" in row or "version_id" in row:
        raise ValueError("外部记录不能预先指定 M01/M02 的证据标识")
    if row["schema_version"] != "1.0":
        raise ValueError("不支持的 schema_version")
    for key in ("source_id", "event_id", "exchange", "data_version", "lifecycle"):
        text(row[key], key)
    ident = row["instrument_id"]
    if (
        ident not in PRODUCTS
        or row["market_type"] != PRODUCTS[ident]
        or row["exchange_symbol"] != ident
    ):
        raise ValueError("instrument_id 与 market_type、exchange_symbol 不一致")
    positive(row["revision_seq"], "revision_seq")
    _times(row)
    if row["quality_status"] not in QUALITY:
        raise ValueError("不支持的 quality_status")
    kind = row["kind"]
    if kind == "bar":
        dims, event, first = _bar(row)
    elif kind in ("instrument_spec", "fee_schedule"):
        dims, event, first = _rule(row)
    elif kind == "funding_settlement":
        if ident != PERP:
            raise ValueError("现货不能结算资金费")
        text(row["settlement_id"], "settlement_id")
        row["funding_time"] = event = first = stamp(row["funding_time"])
        money(row["funding_rate"], "funding_rate")
        money(
            row["mark_price_at_settlement"], "mark_price_at_settlement", above_zero=True
        )
        positive(row["funding_interval_hours"], "funding_interval_hours")
        text(row["version"], "version")
        dims = [event]
    elif kind == "market_field":
        row["event_time"] = event = first = stamp(row["event_time"])
        field = row["field"]
        if field not in FIELDS:
            raise ValueError("未知 market_field")
        if row["quality_status"] == "invalid":
            row["value"] = None
        elif field == "next_funding_time":
            row["value"] = stamp(row["value"])
            if row["value"] <= event:
                raise ValueError("next_funding_time 必须晚于本次观测")
        else:
            money(row["value"], field, above_zero=field != "funding_rate_estimated")
        dims = [field, event]
    elif kind == "book":
        row["event_time"] = event = first = stamp(row["event_time"])
        if row["action"] not in ("snapshot", "update", "heartbeat", "reset"):
            raise ValueError("未知盘口 action")
        if type(row["sequence"]) is not int or type(row["previous"]) is not int:
            raise ValueError("盘口序号格式错误")
        for name in ("bid_size", "ask_size"):
            money(row[name], name, nonnegative=True)
        dims = [text(row["channel"], "channel"), event, row["sequence"]]
    else:
        raise ValueError("未知 kind")
    if first and any(row[name] and row[name] < first for name in CLOCK):
        raise ValueError("接收或发布时间早于对应市场事实")
    identity = [
        row[name]
        for name in (
            "kind",
            "exchange",
            "source_id",
            "instrument_id",
            "lifecycle",
            "market_type",
        )
    ]
    return row, identity + dims, event


def to_contract(row):
    fields = {
        "instrument_spec": SPEC,
        "fee_schedule": FEES,
        "funding_settlement": FUNDING,
    }[row["kind"]]
    when = row["available_at"]
    return {
        **header(
            when,
            when,
            row.get("effective_to"),
            {"data": row["data_version"], "revision": row["version_id"]},
        ),
        **{name: row[name] for name in fields},
    }
