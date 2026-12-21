"""V4.2 离线全仓杠杆分配（纯函数，仅标准库）。

规则（与协调者接口约定一致）：

- 初始保证金预算 = min(净权益 × ``margin_pct`` / 100, 可用保证金)；
- 最低整数杠杆 = ceil(目标名义 / 预算)；
- 杠杆上限 = min(用户上限 cap, 模拟交易所档位 tier_cap, 50)；
- 超过上限直接拒绝：不截断到上限、不加仓、不改目标名义；
- 仅允许 ``NORMAL`` / ``CAUTION``（CAUTION 表示外部已降额，公式相同）；
- ``margin_pct`` 合法区间 (0, 100]；
- 布尔、非有限值（NaN/Infinity）、零、负数、非法类型一律拒绝。

金额全部用 :class:`~decimal.Decimal` 精确计算；只有返回的
``initial_margin`` 在除不尽时按 8 位小数向上取整，避免低估交易所实际
占用。目标名义与预算的边界比较始终使用未舍入值，保证精确。
"""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, localcontext
from typing import Any

__all__ = ["ALLOWED_STATES", "MAX_LEVERAGE", "allocate"]

MAX_LEVERAGE = 50
ALLOWED_STATES = ("NORMAL", "CAUTION")

_INITIAL_MARGIN_QUANTUM = Decimal("0.00000001")
_PRECISION = 50
_HUNDRED = Decimal(100)

# 输入安全边界：拒绝极端指数与超精度字符串，避免 Decimal 溢出/下溢或长耗时。
_MAX_INPUT_CHARS = 128
_MAX_SIGNIFICANT_DIGITS = 40
_MIN_ADJUSTED_EXPONENT = -18
_MAX_ADJUSTED_EXPONENT = 18


def _decimal(value: Any) -> Decimal:
    """把十进制字符串/Decimal/整数（及有限浮点）转成精确 Decimal。

    解析后立即做量级与精度边界检查：``1e999999``、``1e-999999`` 这类
    极端指数以及超长/超精度字符串会在此安全拒绝，不会进入 Decimal 运算。
    """
    if isinstance(value, bool):
        raise ValueError("bool 不是合法数值")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > _MAX_INPUT_CHARS:
            raise ValueError("空字符串或超长输入")
        result = Decimal(text)
    elif isinstance(value, float):
        # 浮点仅作兼容输入；按要求优先使用字符串/Decimal/整数。NaN、inf 拒绝。
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("非有限浮点")
        result = Decimal(str(value))
    else:
        raise ValueError(f"不支持的类型: {type(value).__name__}")
    if not result.is_finite():
        raise ValueError("非有限数值")
    if result != 0:
        if len(result.as_tuple().digits) > _MAX_SIGNIFICANT_DIGITS:
            raise ValueError("有效位数超出安全范围")
        adjusted = result.adjusted()
        if not (_MIN_ADJUSTED_EXPONENT <= adjusted <= _MAX_ADJUSTED_EXPONENT):
            raise ValueError("数量级超出安全范围")
    return result


def _reject(reason: str) -> dict[str, Any]:
    return {
        "allowed": False,
        "leverage": None,
        "reason": reason,
        "initial_margin": None,
    }


def _positive(value: Any, reason: str) -> tuple[Decimal | None, dict[str, Any] | None]:
    try:
        number = _decimal(value)
    except (ArithmeticError, ValueError, TypeError):
        return None, _reject(reason)
    if number <= 0:
        return None, _reject(reason)
    return number, None


def _cap(value: Any, reason: str) -> tuple[int | None, dict[str, Any] | None]:
    try:
        number = _decimal(value)
    except (ArithmeticError, ValueError, TypeError):
        return None, _reject(reason)
    if number <= 0 or number != number.to_integral_value():
        return None, _reject(reason)
    return int(number), None


def _compact(value: Decimal) -> str:
    if value == 0:
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def allocate(
    *,
    notional: Any,
    equity: Any,
    available: Any,
    margin_pct: Any,
    cap: Any,
    tier_cap: Any,
    state: Any,
) -> dict[str, Any]:
    """按全仓保证金预算给出整数杠杆；不允许时明确拒绝且不截断。

    返回 JSON 可序列化 dict，固定四个键：
    ``allowed``(bool)、``leverage``(int|None)、``reason``(str)、
    ``initial_margin``(str|None，选中杠杆下的实际初始保证金)。
    """
    if not isinstance(state, str) or state.strip().upper() not in ALLOWED_STATES:
        return _reject("STATE_NOT_ELIGIBLE")

    notional_value, bad = _positive(notional, "INVALID_NOTIONAL")
    if bad is not None:
        return bad
    equity_value, bad = _positive(equity, "INVALID_EQUITY")
    if bad is not None:
        return bad
    available_value, bad = _positive(available, "INVALID_AVAILABLE")
    if bad is not None:
        return bad

    try:
        margin_value = _decimal(margin_pct)
    except (ArithmeticError, ValueError, TypeError):
        return _reject("INVALID_MARGIN_PCT")
    if not (Decimal(0) < margin_value <= _HUNDRED):
        return _reject("MARGIN_PCT_OUT_OF_RANGE")

    cap_value, bad = _cap(cap, "INVALID_CAP")
    if bad is not None:
        return bad
    tier_value, bad = _cap(tier_cap, "INVALID_TIER_CAP")
    if bad is not None:
        return bad

    with localcontext() as context:
        context.prec = _PRECISION
        budget = min(equity_value * margin_value / _HUNDRED, available_value)
    if budget <= 0:
        return _reject("NO_MARGIN_BUDGET")

    with localcontext() as context:
        context.prec = _PRECISION
        required = int(
            (notional_value / budget).to_integral_value(rounding=ROUND_CEILING)
        )
    if required < 1:
        required = 1
    upper = min(cap_value, tier_value, MAX_LEVERAGE)
    if required > upper:
        # 超限拒绝：绝不把目标名义截到上限，也绝不加仓。
        return _reject("LEVERAGE_ABOVE_CAP")

    with localcontext() as context:
        context.prec = _PRECISION
        initial = (notional_value / Decimal(required)).quantize(
            _INITIAL_MARGIN_QUANTUM, rounding=ROUND_CEILING
        )
    return {
        "allowed": True,
        "leverage": int(required),
        "reason": "OK",
        "initial_margin": _compact(initial),
    }
