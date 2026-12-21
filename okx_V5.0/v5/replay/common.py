"""回放端的通用值、市场时间与不可覆盖的检查点。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

SPOT = "BTC-USDT"
PERP = "BTC-USDT-SWAP"
PRODUCTS = (SPOT, PERP)
ZERO = Decimal(0)
ONE = Decimal(1)
VERSION = "offline-venue-5.0"
ACTIVE = ("new", "partially_filled")
MONEY = re.compile(r"-?(?:0|[1-9]\d{0,23})(?:\.\d{1,24})?", re.ASCII)
TIMESTAMP = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", re.ASCII
)


def instant(value: str) -> datetime:
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        raise ValueError("事件时刻须为 ISO 8601 字符串")
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() != timedelta(0):
        raise ValueError("回放只接受明确标注 UTC 的时间")
    return moment.astimezone(UTC)


def stamp(value: str, *, milliseconds: int = 0) -> str:
    result = instant(value) + timedelta(milliseconds=milliseconds)
    return result.isoformat().replace("+00:00", "Z")


def number(value: str, *, positive: bool = False, nonnegative: bool = False) -> Decimal:
    # 限制小数位和整数位，防止失真的非有限值或异常指数进入金额计算。
    if not isinstance(value, str) or not MONEY.fullmatch(value):
        raise ValueError("价格、费率和数量须为十进制字符串")
    result = Decimal(value)
    if positive and result <= ZERO:
        raise ValueError("该价格或数量必须为正")
    if nonnegative and result < ZERO:
        raise ValueError("该金额或数量不能为负")
    return result


def wire(value: Decimal) -> str:
    # 与 M07 交换时，小数超过 24 位采用最近偶数舍入，禁止科学计数法。
    if value.as_tuple().exponent < -24:
        with localcontext() as context:
            context.prec = 60
            value = value.quantize(Decimal("1e-24"))
    if value == ZERO:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def require_product(value: str) -> str:
    if value not in PRODUCTS:
        raise ValueError("回放仅接受 BTC-USDT 和 BTC-USDT-SWAP")
    return value


def direction(side: str) -> Decimal:
    if side not in ("buy", "sell"):
        raise ValueError("成交方向须为 buy 或 sell")
    return ONE if side == "buy" else -ONE


def header(at: str) -> dict:
    return {
        "schema_version": "1.0",
        "as_of": at,
        "generated_at": at,
        "available_at": at,
        "valid_until": None,
        "source_versions": {"execution": VERSION},
        "quality_status": "valid",
    }


def canonical(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def write_once(path: str | Path, payload: Any) -> None:
    write_text_once(path, canonical(payload))


def write_text_once(path: str | Path, data: str) -> None:
    """先刷盘，再发布。相同目标存在时直接失败，不覆盖旧记录。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        dir=target.parent,
        prefix=".v5-",
        delete=False,
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except OSError:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        # Windows 的同卷重命名默认拒绝覆盖，且不要求创建硬链接的权限。
        if os.name == "nt":
            os.rename(temporary, target)
        else:
            os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def first_difference(left: list, right: list) -> dict | None:
    """按时序找出第一条分歧，保留前一条已核对事件。"""
    for index in range(max(len(left), len(right))):
        before = left[index] if index < len(left) else None
        after = right[index] if index < len(right) else None
        if before != after or index >= min(len(left), len(right)):
            return {
                "index": index,
                "before": before,
                "after": after,
                "previous": left[index - 1] if index else None,
            }
    return None
