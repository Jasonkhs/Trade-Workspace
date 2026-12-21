"""V4.2 Demo 持仓保护与资金费的只读核对（纯本地，无网络）。

两个函数都只做判定，不做任何账务写入：

* :func:`check_protection` 用现有 ``positions`` 与 ``conditional + oco`` 委托
  数据，按 ``BTC-USDT-SWAP`` 净持仓核对唯一止损是否完整；
* :func:`check_funding` 用只读 SQLite 读取本地上游 ``ledger_funding``，与
  交易所持仓的 ``fundingFee`` 比较同一窗口内的有符号总额。

所有金额与数量均用 :class:`~decimal.Decimal` 计算；遇到缺表、坏数据、缺字段
或异常一律降级为 ``unknown``，不抛错，也不影响 K 线渲染。
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

SYMBOL = "BTC-USDT-SWAP"
FUNDING_TOLERANCE = Decimal("0.00000001")
"""资金费总额允许的绝对误差（1e-8 USDT，含等于）。"""

SQLITE_TIMEOUT_S = 0.5
"""只读打开本地账本的短超时，避免阻塞看板。"""

_ZERO = Decimal(0)
_MINUS_ONE = Decimal(-1)
_MAX_MS = 10**18
_MAX_SIGNIFICANT_DIGITS = 40
_MIN_ADJUSTED_EXPONENT = -18
_MAX_ADJUSTED_EXPONENT = 18


def _dec(value: Any) -> Decimal:
    """把十进制字符串/整数/有限浮点转成精确 Decimal，拒绝空值与 NaN。

    同时限制有效位数与数量级，避免后续 ``int()``/``float()`` 处理
    ``1e999999`` 这类异常输入时无界展开。
    """
    if isinstance(value, bool) or value is None:
        raise ValueError("不是合法数值")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("非有限数值")
        number = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("空数值")
        number = Decimal(text)
    else:
        raise ValueError("不支持的数值类型")
    if not number.is_finite():
        raise ValueError("非有限数值")
    if number != 0:
        if len(number.as_tuple().digits) > _MAX_SIGNIFICANT_DIGITS:
            raise ValueError("有效位数超出安全范围")
        adjusted = number.adjusted()
        if not (_MIN_ADJUSTED_EXPONENT <= adjusted <= _MAX_ADJUSTED_EXPONENT):
            raise ValueError("数量级超出安全范围")
    return number


def _ms(value: Any) -> int:
    number = _dec(value)
    if number != number.to_integral_value():
        raise ValueError("毫秒必须是整数")
    result = int(number)
    if result < 0 or result > _MAX_MS:
        raise ValueError("毫秒超出安全范围")
    return result


def _num(value: Decimal) -> float | None:
    """Decimal 转 JSON 数字；非有限结果返回 None 以便降级为 unknown。"""
    result = float(value)
    return result if math.isfinite(result) else None


def _is_true(value: Any) -> bool:
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() == "true"


def _unknown_protection() -> dict[str, Any]:
    return {"state": "unknown", "contracts": None}


def _unknown_funding() -> dict[str, Any]:
    return {"state": "unknown", "local": None, "delta": None}


def check_protection(
    row: Mapping[str, Any] | None, orders: Sequence[Mapping[str, Any]] | None
) -> dict[str, Any]:
    """核对唯一止损是否覆盖整个净持仓。

    返回 ``{"state": ..., "contracts": ...}``：

    * ``flat``：``row is None``（空仓），``contracts`` 为 ``None``；
    * ``missing``：没有任何带 ``slTriggerPx`` 的止损委托，``contracts`` 为 0；
    * ``matched``：恰好一笔、状态 live、方向/模式/reduceOnly/标记价触发/
      ``slOrdPx=-1``/触发价在正确一侧，且数量等于绝对持仓；
    * ``mismatch``：有止损但条件不全或不止一笔，``contracts`` 为合格数量合计；
    * ``unknown``：数据异常或非 ``net``/非 BTC 持仓，无法判定。

    函数不抛错；无法判定一律降级为 ``unknown``。
    """
    if row is None:
        return {"state": "flat", "contracts": None}
    try:
        return _check_protection(row, orders)
    except Exception:  # noqa: BLE001 - 看板核对失败必须降级，不影响 K 线
        return _unknown_protection()


def _check_protection(
    row: Mapping[str, Any] | None, orders: Sequence[Mapping[str, Any]] | None
) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return _unknown_protection()
    if str(row.get("instId", "")).strip() != SYMBOL:
        return _unknown_protection()
    position = _dec(row.get("pos"))
    mark = _dec(row.get("markPx"))
    if mark <= 0:
        return _unknown_protection()
    if position == 0:
        return {"state": "flat", "contracts": None}
    if str(row.get("posSide", "")).strip() != "net":
        return _unknown_protection()
    mode = str(row.get("mgnMode", "")).strip()
    if mode not in {"cross", "isolated"}:
        return _unknown_protection()

    if orders is None:
        candidates: list[Mapping[str, Any]] = []
    else:
        if isinstance(orders, (str, bytes)) or not isinstance(orders, Sequence):
            return _unknown_protection()
        candidates = []
        for order in orders:
            if not isinstance(order, Mapping):
                return _unknown_protection()
            if str(order.get("instId", "")).strip() != SYMBOL:
                continue
            raw_trigger = order.get("slTriggerPx")
            if raw_trigger is None:
                continue
            if isinstance(raw_trigger, str) and not raw_trigger.strip():
                continue
            candidates.append(order)
    if not candidates:
        return {"state": "missing", "contracts": 0.0}

    side = "sell" if position > 0 else "buy"
    valid_total = _ZERO
    valid_sizes: list[Decimal] = []
    all_valid = True
    for order in candidates:
        size = _dec(order.get("sz"))
        trigger = _dec(order.get("slTriggerPx"))
        stop_price = _dec(order.get("slOrdPx"))
        if size <= 0 or trigger <= 0:
            return _unknown_protection()
        trigger_on_correct_side = trigger < mark if position > 0 else trigger > mark
        valid = bool(
            str(order.get("posSide", "")).strip() == "net"
            and str(order.get("tdMode", "")).strip() == mode
            and str(order.get("side", "")).strip() == side
            and str(order.get("state", "")).strip() == "live"
            and _is_true(order.get("reduceOnly"))
            and str(order.get("slTriggerPxType", "")).strip() == "mark"
            and stop_price == _MINUS_ONE
            and trigger_on_correct_side
        )
        if valid:
            valid_sizes.append(size)
            valid_total += size
        else:
            all_valid = False

    if len(candidates) == 1 and all_valid and valid_sizes[0] == abs(position):
        matched = _num(abs(position))
        if matched is None:
            return _unknown_protection()
        return {"state": "matched", "contracts": matched}
    total = _num(valid_total)
    if total is None:
        return _unknown_protection()
    return {"state": "mismatch", "contracts": total}


def check_funding(
    db_path: str | Path | None,
    row: Mapping[str, Any] | None,
    *,
    now_ms: int,
) -> dict[str, Any]:
    """比较交易所持仓 ``fundingFee`` 与本地 ``ledger_funding`` 同窗口总额。

    窗口为 ``[row.cTime, now_ms]``，只比较总额，不做逐笔匹配，也不改变持仓
    盈亏。返回 ``{"state": ..., "local": ..., "delta": ...}``：

    * ``flat``：``row is None``；
    * ``consistent``：``|delta| <= FUNDING_TOLERANCE``；
    * ``difference``：超出容差；
    * ``unknown``：账本缺失、缺表、坏数据或缺关键字段。

    V4 按成本记账，支出为正。``local`` 换算为与交易所相同的现金流，
    支出为负，``delta = 交易所 fundingFee - local``。函数不抛错。
    """
    if row is None:
        return {"state": "flat", "local": None, "delta": None}
    try:
        return _check_funding(db_path, row, now_ms=now_ms)
    except Exception:  # noqa: BLE001 - 资金费核对失败必须降级，不影响 K 线
        return _unknown_funding()


def _check_funding(
    db_path: str | Path | None,
    row: Mapping[str, Any] | None,
    *,
    now_ms: int,
) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return _unknown_funding()
    instrument = str(row.get("instId", "")).strip()
    if not instrument:
        return _unknown_funding()
    exchange_fee = _dec(row.get("fundingFee"))
    created_at = _ms(row.get("cTime"))
    now = _ms(now_ms)
    if created_at > now:
        return _unknown_funding()

    path = Path(db_path)
    if not path.is_file():
        return _unknown_funding()
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_S)
    try:
        rows = connection.execute(
            "SELECT amount_usdt FROM ledger_funding "
            "WHERE instrument = ? AND applied_at_ms >= ? AND applied_at_ms <= ?",
            (instrument, created_at, now),
        ).fetchall()
    finally:
        connection.close()

    local_cash_flow = _ZERO
    for (cost,) in rows:
        local_cash_flow -= _dec(cost)
    delta = exchange_fee - local_cash_flow
    local_value = _num(local_cash_flow)
    delta_value = _num(delta)
    if local_value is None or delta_value is None:
        return _unknown_funding()
    state = "consistent" if abs(delta) <= FUNDING_TOLERANCE else "difference"
    return {
        "state": state,
        "local": local_value,
        "delta": delta_value,
    }


__all__ = [
    "FUNDING_TOLERANCE",
    "SYMBOL",
    "check_funding",
    "check_protection",
]
