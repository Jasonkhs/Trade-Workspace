"""交易线通用边界。业务数量和金额禁止先转浮点数再写回。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR, localcontext
from typing import Any

SPOT = "BTC-USDT"
PERP = "BTC-USDT-SWAP"
INSTRUMENTS = (SPOT, PERP)
STATES = ("NORMAL", "CAUTION", "DELEVERAGING", "HALT", "RECOVERY")
TERMINAL = ("filled", "canceled", "expired", "rejected")
ORDER_STATES = ("new", "partially_filled", "unknown", *TERMINAL)
ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal(10000)
VERSION = "v5.0"
MONEY_PATTERN = re.compile(r"-?(?:0|[1-9]\d{0,23})(?:\.\d{1,24})?", re.ASCII)
UTC_PATTERN = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", re.ASCII
)
HEADER_FIELDS = (
    "schema_version",
    "as_of",
    "generated_at",
    "available_at",
    "valid_until",
    "source_versions",
    "quality_status",
)
SENSITIVE_NAMES = frozenset(
    {
        "key",
        "secret",
        "apikey",
        "password",
        "authorization",
        "accesstoken",
        "token",
        "passphrase",
        "privatekey",
        "credential",
        "credentials",
        "apisecret",
        "secretkey",
        "accesskey",
    }
)
Wire = dict[str, Any]


class Rejection(ValueError):
    """失败原因只有可公开的枚举、字段名和关联编号，原始受控输入单独留证。"""


def require(condition: object, reason: str) -> None:
    if not condition:
        raise Rejection(reason)


def fields(value: object, names: tuple[str, ...], kind: str) -> None:
    require(isinstance(value, dict), f"{kind}.object")
    for name in names:
        require(name in value, f"{kind}.{name}.missing")


def label(value: object, name: str) -> str:
    require(
        isinstance(value, str) and value.strip() and len(value) <= 256,
        f"{name}.invalid",
    )
    require(not any(ch in value for ch in "\r\n\t\x00"), f"{name}.invalid")
    return value


def number(
    value: object,
    name: str = "decimal",
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal:
    require(
        isinstance(value, str) and MONEY_PATTERN.fullmatch(value),
        f"{name}.decimal_string",
    )
    amount = Decimal(value)
    if positive:
        require(amount > ZERO, f"{name}.positive")
    if nonnegative:
        require(amount >= ZERO, f"{name}.negative")
    return amount


def integer(value: object, name: str, minimum: int = 0) -> int:
    require(type(value) is int and value >= minimum, f"{name}.integer")
    return value


def statistic(value: object, name: str) -> float:
    require(
        type(value) in (float, int) and abs(value) <= 1e100 and math.isfinite(value),
        f"{name}.not_finite",
    )
    return float(value)


def wire(value: Decimal) -> str:
    """输出非科学计数法。精度超界的循环小数在 24 位小数处取最接近偶数。"""
    if value.is_zero():
        return "0"
    if value.as_tuple().exponent < -24:
        with localcontext() as context:
            context.prec = 60
            value = value.quantize(Decimal("1e-24"))
    result = format(value, "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return "0" if result == "-0" else result


def floor_lot(quantity: Decimal, step: Decimal) -> Decimal:
    require(step > ZERO and quantity >= ZERO, "lot.invalid")
    return (quantity / step).to_integral_value(rounding=ROUND_FLOOR) * step


def time(value: object, name: str = "time") -> datetime:
    require(isinstance(value, str) and UTC_PATTERN.fullmatch(value), f"{name}.utc")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise Rejection(f"{name}.utc") from exc


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def later(at: str, seconds: int) -> str:
    return iso(time(at) + timedelta(seconds=seconds))


def side_sign(side: str) -> Decimal:
    require(side in ("buy", "sell"), "side.invalid")
    return ONE if side == "buy" else -ONE


def check_scope(value: Wire, scope: Wire) -> None:
    for name, expected in scope.items():
        require(value.get(name) == expected, f"{name}.mismatch")


def clean_input(value: Any) -> None:
    """拒绝明显的凭据字段，避免把其值写入交易库和审计索引。"""
    if isinstance(value, dict):
        for key, subvalue in value.items():
            require(isinstance(key, str), "object.key")
            token = key.lower().replace("_", "").replace("-", "")
            require(token not in SENSITIVE_NAMES, "sensitive_field")
            clean_input(subvalue)
    elif isinstance(value, (list, tuple)):
        for item in value:
            clean_input(item)
    elif isinstance(value, float):
        statistic(value, "float")
    elif value is not None and type(value) not in (str, bool, int):
        raise Rejection("non_json_value")


def encode(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def digest(value: Any) -> str:
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def ordered_copy(value: Any) -> Any:
    clean_input(value)
    # 资产顺序必须按显式清单保存，键顺序只用于首轮读取。
    return json.loads(json.dumps(value, allow_nan=False))


def header(
    at: str,
    version: str,
    *,
    as_of: str | None = None,
    valid_until: str | None = None,
    quality_status: str = "valid",
) -> Wire:
    time(at)
    return {
        "schema_version": "1.0",
        "as_of": as_of or at,
        "generated_at": at,
        "available_at": at,
        "valid_until": valid_until,
        "source_versions": {"producer": label(version, "version")},
        "quality_status": quality_status,
    }


def validate_header(
    value: Wire,
    kind: str,
    *,
    cutoff: str | None = None,
    now: str | None = None,
    dynamic: bool = False,
    allow_expired: bool = False,
) -> bool:
    """返回是否已过期。唯一允许的消费降级是 M05 重新审批可信减仓。"""
    fields(value, HEADER_FIELDS, kind)
    require(value["schema_version"] == "1.0", f"{kind}.schema_version")
    known = time(value["as_of"], f"{kind}.as_of")
    generated = time(value["generated_at"], f"{kind}.generated_at")
    available = time(value["available_at"], f"{kind}.available_at")
    require(known <= generated <= available, f"{kind}.clock_order")
    if cutoff is not None:
        require(available <= time(cutoff), f"{kind}.future")
    if now is not None:
        require(available <= time(now), f"{kind}.unpublished")
    versions = value["source_versions"]
    require(
        isinstance(versions, dict)
        and bool(versions)
        and all(
            isinstance(key, str) and key and isinstance(val, str) and val
            for key, val in versions.items()
        ),
        f"{kind}.source_versions",
    )
    require(value["quality_status"] == "valid", f"{kind}.quality_status")
    if value["valid_until"] is None:
        require(not dynamic, f"{kind}.valid_until")
        return False
    expiry = time(value["valid_until"], f"{kind}.valid_until")
    require(expiry > available, f"{kind}.empty_validity")
    expired = now is not None and time(now) >= expiry
    require(not expired or allow_expired, f"{kind}.expired")
    return expired
