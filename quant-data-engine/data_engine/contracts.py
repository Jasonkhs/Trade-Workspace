"""外部数据的标准化与质量校验。"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

HOUR = timedelta(hours=1)
SCHEMA_VERSION = "1.0"
BASIS = {"observed", "estimated", "unknown"}
MARKET_FIELDS = {
    "last_price",
    "bid_price",
    "ask_price",
    "mark_price",
    "index_price",
    "funding_rate_estimated",
    "next_funding_time",
}


def stable_json(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(stable_json(value).encode("utf-8")).hexdigest()


def stamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("时间必须包含时区")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def required_text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("标识必须为非空字符串")
    return value


def decimal_string(value, minimum=None, *, strictly_positive=False):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError("价格、数量和费率须使用十进制字符串或整数")
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("十进制数无效") from error
    if not number.is_finite() or (minimum is not None and number < minimum):
        raise ValueError("数值超出有效范围")
    if strictly_positive and number <= 0:
        raise ValueError("数值必须为正")
    return str(number)


def positive_integer(value):
    if type(value) is not int or value <= 0:
        raise ValueError("必须为正整数")
    return value


def canonicalize(raw):
    record = dict(raw)
    for field in (
        "source_id",
        "event_id",
        "instrument_id",
        "exchange",
        "exchange_symbol",
        "data_version",
    ):
        required_text(record[field])
    if record.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
        raise ValueError("输入 schema_version 须为 1.0")
    record["schema_version"] = SCHEMA_VERSION
    if record["market_type"] not in ("spot", "perpetual"):
        raise ValueError("未知市场类型")
    basis = record["availability_basis"]
    if basis not in BASIS:
        raise ValueError("未知可得时间证据")
    for field in ("received_at", "ingested_at", "validated_at", "available_at"):
        record[field] = stamp(record[field]) if record.get(field) is not None else None
    clock = [
        record[field]
        for field in ("received_at", "ingested_at", "validated_at", "available_at")
        if record[field] is not None
    ]
    if clock != sorted(clock) or (basis == "unknown") != (
        record["available_at"] is None
    ):
        raise ValueError("可得时间与证据或时间先后约束不符")
    if basis == "observed" and any(
        record[field] is None
        for field in ("received_at", "ingested_at", "validated_at")
    ):
        raise ValueError("实录证据需要接收、入库和校验时间")
    if basis == "estimated":
        required_text(record["availability_model_version"])
    record.setdefault("quality_status", "valid")
    if record["quality_status"] not in (
        "valid",
        "partial",
        "stale",
        "missing",
        "invalid",
    ):
        raise ValueError("未知质量状态")
    kind = record["kind"]
    if kind == "bar":
        dimensions, event_time, ready_at = normalize_bar(record)
    elif kind in ("instrument_spec", "fee_schedule", "rule_revocation"):
        dimensions, event_time, ready_at = normalize_rule(record)
    elif kind in ("funding_observation", "funding_settlement", "market_field"):
        dimensions, event_time, ready_at = normalize_market_event(record)
    else:
        raise ValueError("未知事件类型")
    if record["available_at"] and ready_at and record["available_at"] < ready_at:
        raise ValueError("记录不能早于原始事实可用")
    return record, [kind, record["instrument_id"], *dimensions], event_time


def normalize_bar(record):
    if record["timeframe"] != "1h" or record["price_type"] not in (
        "trade",
        "mark",
        "index",
    ):
        raise ValueError("仅支持 1h trade、mark、index")
    if type(record["is_final"]) is not bool:
        raise ValueError("is_final 必须是布尔值")
    required_text(record["calendar_id"])
    start, end = (
        datetime.fromisoformat(stamp(record[field]))
        for field in ("open_time", "close_time")
    )
    end_convention = record.pop("end_convention", "exclusive")
    if end_convention == "inclusive_ms":
        end += timedelta(milliseconds=1)
    elif end_convention != "exclusive":
        raise ValueError("未知 K 线结束时间约定")
    if end - start != HOUR or (
        record["calendar_id"] == "UTC"
        and (start.minute or start.second or start.microsecond)
    ):
        raise ValueError("K 线必须符合一小时区间和日历边界")
    record["open_time"], record["close_time"] = stamp(start), stamp(end)
    for field in ("open", "high", "low", "close"):
        record[field] = decimal_string(record[field], strictly_positive=True)
    opening, high, low, closing = (
        Decimal(record[field]) for field in ("open", "high", "low", "close")
    )
    if not low <= min(opening, closing) <= max(opening, closing) <= high:
        raise ValueError("OHLC 高低价关系无效")
    for field in ("volume_base", "volume_quote"):
        value = record.get(field)
        record[field] = None if value is None else decimal_string(value, 0)
    return (
        [
            record["price_type"],
            record["calendar_id"],
            record["timeframe"],
            record["open_time"],
        ],
        record["open_time"],
        record["close_time"] if record["is_final"] else record["open_time"],
    )


def normalize_rule(record):
    kind = record["kind"]
    if kind == "rule_revocation":
        rule_kind = record["rule_kind"]
        if rule_kind not in ("instrument_spec", "fee_schedule"):
            raise ValueError("未知撤销对象")
        version = required_text(record["rule_version"])
        tier = (
            required_text(record["account_tier"]) if rule_kind == "fee_schedule" else ""
        )
        record["effective_from"] = stamp(record["effective_from"])
        return (
            [rule_kind, tier, version, record["effective_from"]],
            record["effective_from"],
            None,
        )
    record["effective_from"] = stamp(record["effective_from"])
    until = record.get("effective_to")
    record["effective_to"] = stamp(until) if until is not None else None
    if until is not None and record["effective_to"] <= record["effective_from"]:
        raise ValueError("规则有效区间为空")
    positive_integer(record["version_seq"])
    if kind == "fee_schedule":
        tier = required_text(record["account_tier"])
        version = required_text(record["schedule_version"])
        required_text(record["fee_asset"])
        for field in ("maker_rate", "taker_rate"):
            record[field] = decimal_string(record[field])
        return [tier, version], record["effective_from"], None
    version = required_text(record["spec_version"])
    for field in ("base_asset", "quote_asset", "settlement_asset"):
        required_text(record[field])
    for field in ("tick_size", "lot_size", "contract_multiplier", "min_qty", "max_qty"):
        record[field] = decimal_string(record[field], strictly_positive=True)
    record["min_notional"] = decimal_string(record["min_notional"], 0)
    if Decimal(record["min_qty"]) > Decimal(record["max_qty"]):
        raise ValueError("最小下单量大于最大下单量")
    if record["status"] not in ("trading", "halted", "delisted"):
        raise ValueError("未知产品状态")
    if record["market_type"] == "perpetual":
        if record["quote_asset"] != "USDT" or record["settlement_asset"] != "USDT":
            raise ValueError("永续合约须以 USDT 报价和结算")
        positive_integer(record["funding_interval_hours"])
    elif record["funding_interval_hours"] is not None:
        raise ValueError("现货没有资金费率周期")
    tiers = record["margin_tiers"]
    if not isinstance(tiers, list):
        raise ValueError("margin_tiers 必须为列表")
    previous_cap = Decimal(0)
    normalized_tiers = []
    for tier in tiers:
        cap = decimal_string(tier["notional_cap"], strictly_positive=True)
        leverage = decimal_string(tier["max_leverage"], 1)
        margin_rate = decimal_string(tier["maintenance_margin_rate"], 0)
        if Decimal(cap) <= previous_cap or Decimal(margin_rate) >= 1:
            raise ValueError("保证金档位上限或维持保证金率无效")
        normalized_tiers.append(
            {
                "notional_cap": cap,
                "max_leverage": leverage,
                "maintenance_margin_rate": margin_rate,
            }
        )
        previous_cap = Decimal(cap)
    record["margin_tiers"] = normalized_tiers
    return [version], record["effective_from"], None


def normalize_market_event(record):
    kind = record["kind"]
    if kind == "market_field":
        field = record["field"]
        if field not in MARKET_FIELDS:
            raise ValueError("未知快照字段")
        time = record["event_time"] = stamp(record["event_time"])
        value = record["value"]
        if value is None:
            if record["quality_status"] == "valid":
                raise ValueError("缺失字段须明确标记质量")
        elif field == "next_funding_time":
            record["value"] = stamp(value)
            if record["value"] <= time:
                raise ValueError("下一结算时间必须晚于观测时间")
        else:
            record["value"] = decimal_string(
                value, strictly_positive=field.endswith("_price")
            )
        return [field, time], time, time
    if record["market_type"] != "perpetual":
        raise ValueError("现货没有资金费")
    funding_time = record["funding_time"] = stamp(record["funding_time"])
    record["funding_rate"] = decimal_string(record["funding_rate"])
    if kind == "funding_observation":
        time = record["event_time"] = stamp(record["event_time"])
        if time > funding_time:
            raise ValueError("资金费率观测时间晚于目标结算时点")
        return [funding_time, time], time, time
    required_text(record["settlement_id"])
    record["mark_price_at_settlement"] = decimal_string(
        record["mark_price_at_settlement"], strictly_positive=True
    )
    positive_integer(record["funding_interval_hours"])
    required_text(record["version"])
    return [funding_time, record["settlement_id"]], funding_time, funding_time
