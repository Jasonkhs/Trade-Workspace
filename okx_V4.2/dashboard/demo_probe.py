"""V4.2 Demo 只读杠杆探测（纯函数，仅标准库）。

``probe(client, snap)`` 通过上层注入的 Demo 只读适配器（只调用
``client._request("GET", path, params=..., private=...)`` 且要求
``client.demo is True``；回包既支持 V4 SDK 已解包的 ``list[dict]``，也支持
OKX 信封 ``{"code": "0", "data": [...]}``）核验固定合约 ``BTC-USDT-SWAP``
的全仓动态杠杆：

1. 账户：``/api/v5/account/config`` 必须是 ``acctLv=2``、``posMode=net_mode``；
2. 余额：``/api/v5/account/balance?ccy=USDT`` 取 USDT 明细的 ``availEq``/``eq``；
3. 杠杆：``/api/v5/account/leverage-info`` 取 ``instId + mgnMode=cross`` 的 ``lever``；
4. 合约：``/api/v5/public/instruments`` 取 ``ctVal/ctMult/lotSz/minSz`` 并核对
   ``ctValCcy=BTC``；
5. 档位：``/api/v5/public/position-tiers`` 按目标张数匹配档位，``maxLever`` 下取整；
6. 挂单：``/api/v5/trade/orders-pending`` 检查普通挂单。

目标张数按演练参数计算：权益取 ``min(5000, eq)``，风险 0.25%、止损 2%、
双边摩擦 0.14%、敞口 15%、保证金 5%、恢复降额 50%、硬上限 50；先算
目标名义/张数（向下取整）再调用 :func:`runtime.leverage.allocate` 分别得到
``NORMAL`` 与 ``CAUTION``（恢复 50%）两个方案。

函数永远只读、永远返回 ``blocked=True``，不实例化客户端、不下单、不返回
账户标识。结构无效或接口错误抛 :class:`ProbeError`，由上层处理。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from runtime.leverage import allocate

SYMBOL = "BTC-USDT-SWAP"
INST_FAMILY = "BTC-USDT"
CONTRACT_CCY = "BTC"

EQUITY_CAP = Decimal("5000")
RISK_PCT = Decimal("0.0025")
EXPOSURE_PCT = Decimal("0.15")
STOP_PCT = Decimal("0.02")
FRICTION_PCT = Decimal("0.0014")
MARGIN_PCT = Decimal("5")
RECOVERY_PCT = Decimal("0.5")
LEVERAGE_CAP = 50

READONLY_REASON = "只读探测：仅核验，不授权下单"
PLAN_KEYS = ("contracts", "notional", "leverage", "initial_margin")


class ProbeError(RuntimeError):
    """接口返回无效或结构缺失；上层负责记录并终止本轮探测。"""


def _request_data(
    client: Any, path: str, params: dict[str, Any] | None, *, private: bool
) -> list[Any]:
    """读取 GET 回包。

    V4 SDK 的 ``_request`` 可能已解包成 ``list[dict]``，也可能原样返回 OKX
    信封 ``{"code": "0", "data": [...]}``；两种都接受。
    """
    payload = client._request("GET", path, params=params, private=private)
    if isinstance(payload, list):
        data = payload
    elif isinstance(payload, Mapping):
        if str(payload.get("code")) != "0":
            raise ProbeError(f"{path} 返回非成功 code={payload.get('code')!r}")
        data = payload.get("data")
        if not isinstance(data, list):
            raise ProbeError(f"{path} 缺少 data 列表")
    else:
        raise ProbeError(f"{path} 返回既不是列表也不是 JSON 对象")
    if any(not isinstance(item, Mapping) for item in data):
        raise ProbeError(f"{path} 的 data 必须全是对象")
    return data


def _first(data: Sequence[Any], path: str) -> Mapping[str, Any]:
    if not data or not isinstance(data[0], Mapping):
        raise ProbeError(f"{path} 没有返回对象")
    return data[0]


def _dec(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ProbeError(f"{field} 不是合法数值")
    text = str(value).strip()
    if not text:
        raise ProbeError(f"{field} 为空")
    try:
        number = Decimal(text)
    except (ArithmeticError, ValueError) as error:
        raise ProbeError(f"{field} 不是合法数值") from error
    if not number.is_finite():
        raise ProbeError(f"{field} 不是有限数值")
    return number


def _floor(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_FLOOR))


def _add(reasons: list[str], text: str) -> None:
    if text not in reasons:
        reasons.append(text)


def _mark(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError("snap.mark 缺失")
    try:
        mark = Decimal(str(value).strip())
    except (ArithmeticError, ValueError) as error:
        raise ValueError("snap.mark 不是合法数值") from error
    if not mark.is_finite() or mark <= 0:
        raise ValueError("snap.mark 必须是有限正数")
    if not math.isfinite(float(mark)):
        raise ValueError("snap.mark 超出可表示范围")
    return mark


def _instrument(client: Any) -> dict[str, Decimal]:
    data = _request_data(
        client,
        "/api/v5/public/instruments",
        {"instType": "SWAP", "instId": SYMBOL},
        private=False,
    )
    row = next(
        (
            item
            for item in data
            if isinstance(item, Mapping) and str(item.get("instId")) == SYMBOL
        ),
        None,
    )
    if row is None:
        raise ProbeError("instruments 未返回 BTC-USDT-SWAP")
    if str(row.get("instType")) != "SWAP":
        raise ProbeError("instruments 返回的 instType 不是 SWAP")
    if str(row.get("ctValCcy")) != CONTRACT_CCY:
        raise ProbeError("instruments 返回的 ctValCcy 不是 BTC")
    contract = {
        "ctVal": _dec(row.get("ctVal"), "instruments.ctVal"),
        "ctMult": _dec(row.get("ctMult"), "instruments.ctMult"),
        "lotSz": _dec(row.get("lotSz"), "instruments.lotSz"),
        "minSz": _dec(row.get("minSz"), "instruments.minSz"),
    }
    if contract["ctVal"] <= 0 or contract["ctMult"] <= 0:
        raise ProbeError("instruments 的 ctVal/ctMult 必须为正")
    if contract["lotSz"] <= 0 or contract["minSz"] <= 0:
        raise ProbeError("instruments 的 lotSz/minSz 必须为正")
    return contract


def _cross_leverage(client: Any) -> Decimal | None:
    data = _request_data(
        client,
        "/api/v5/account/leverage-info",
        {"instId": SYMBOL, "mgnMode": "cross"},
        private=True,
    )
    row = next(
        (
            item
            for item in data
            if isinstance(item, Mapping)
            and str(item.get("instId")) == SYMBOL
            and str(item.get("mgnMode")) == "cross"
        ),
        None,
    )
    if row is None:
        return None
    return _dec(row.get("lever"), "leverage-info.lever")


def _tier_cap(client: Any, contracts: Decimal) -> tuple[int, bool]:
    """按张数匹配档位，返回 (maxLever 下取整, 是否命中档位)。"""
    data = _request_data(
        client,
        "/api/v5/public/position-tiers",
        {"instType": "SWAP", "tdMode": "cross", "instFamily": INST_FAMILY},
        private=False,
    )
    candidates: list[tuple[Decimal, int]] = []
    for item in data:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("tdMode", "cross")) != "cross":
            continue
        if str(item.get("instFamily", INST_FAMILY)) != INST_FAMILY:
            continue
        try:
            max_sz = _dec(item.get("maxSz"), "position-tiers.maxSz")
            max_lever = _dec(item.get("maxLever"), "position-tiers.maxLever")
        except ProbeError:
            continue
        if max_sz < 0 or max_lever <= 0:
            continue
        candidates.append((max_sz, _floor(max_lever)))
    if not candidates:
        return 0, False
    wanted = max(Decimal(1), contracts)
    matched = sorted(
        (item for item in candidates if item[0] >= wanted), key=lambda item: item[0]
    )
    if matched:
        return matched[0][1], True
    return 0, False


def _pending_orders(client: Any) -> int:
    data = _request_data(
        client,
        "/api/v5/trade/orders-pending",
        {"instType": "SWAP", "instId": SYMBOL},
        private=True,
    )
    return sum(
        1
        for item in data
        if isinstance(item, Mapping) and str(item.get("instId", SYMBOL)) == SYMBOL
    )


def _align_lot(raw: Decimal, lot: Decimal) -> Decimal:
    """按 lotSz 精确向下取整；返回 Decimal，绝不经过 float/int 截断。"""
    if lot <= 0:
        return raw.to_integral_value(rounding=ROUND_FLOOR)
    return (raw / lot).to_integral_value(rounding=ROUND_FLOOR) * lot


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _number(value: Decimal) -> int | float:
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def _plan(
    *,
    state: str,
    contracts: Decimal,
    notional: Decimal,
    equity: Decimal,
    available: Decimal,
    tier_cap: int,
    reasons: list[str],
    primary: bool,
) -> dict[str, Any]:
    result = allocate(
        notional=notional,
        equity=equity,
        available=available,
        margin_pct=MARGIN_PCT,
        cap=LEVERAGE_CAP,
        tier_cap=tier_cap,
        state=state,
    )
    leverage = result["leverage"] if result["allowed"] else None
    initial_margin = float(result["initial_margin"]) if result["allowed"] else None
    if primary and not result["allowed"] and contracts > 0:
        code = str(result["reason"])
        if code == "LEVERAGE_ABOVE_CAP":
            _add(
                reasons,
                f"目标杠杆超过上限（档位 {tier_cap}、用户上限 {LEVERAGE_CAP}）",
            )
        elif code in {"INVALID_AVAILABLE", "NO_MARGIN_BUDGET"}:
            _add(reasons, "可用保证金不足，无法分配目标杠杆")
        elif code in {"INVALID_NOTIONAL", "INVALID_EQUITY"}:
            _add(reasons, "目标名义或权益无效，无法分配杠杆")
        else:
            _add(reasons, f"杠杆分配失败：{code}")
    return {
        "contracts": _number(contracts),
        "notional": float(notional),
        "leverage": leverage,
        "initial_margin": initial_margin,
    }


def probe(client: Any, snap: dict[str, Any]) -> dict[str, Any]:
    """只读核验 Demo 全仓杠杆并给出 NORMAL/CAUTION 目标方案。

    参数 ``client`` 必须是上层注入的 Demo 适配器（``client.demo is True``），
    ``snap`` 是 ``dashboard/server.py`` 的 ``snapshot()`` 输出。返回固定结构，
    ``blocked`` 恒为 ``True``；任何路径都不下单。
    """
    if getattr(client, "demo", None) is not True:
        raise PermissionError("只接受 Demo 只读适配器（client.demo 必须为 True）")
    if not isinstance(snap, Mapping):
        raise ValueError("snap 必须是 dashboard/server.py 的 snapshot 输出")
    mark = _mark(snap.get("mark"))

    reasons: list[str] = []
    _add(reasons, READONLY_REASON)
    if bool(snap.get("blocked")):
        _add(reasons, "存在旧冻结锁（safety_latches），禁止任何写入")

    config = _first(
        _request_data(client, "/api/v5/account/config", None, private=True),
        "/api/v5/account/config",
    )
    acct_lv = str(config.get("acctLv", "")).strip()
    pos_mode = str(config.get("posMode", "")).strip()
    if acct_lv != "2":
        _add(reasons, f"账户 acctLv={acct_lv or '缺失'}，要求 2（单币种全仓）")
    if pos_mode != "net_mode":
        _add(reasons, f"账户 posMode={pos_mode or '缺失'}，要求 net_mode")

    balance = _first(
        _request_data(client, "/api/v5/account/balance", {"ccy": "USDT"}, private=True),
        "/api/v5/account/balance",
    )
    details = balance.get("details")
    if not isinstance(details, list):
        raise ProbeError("balance.details 不是列表")
    usdt = next(
        (
            item
            for item in details
            if isinstance(item, Mapping) and str(item.get("ccy")) == "USDT"
        ),
        None,
    )
    available = Decimal(0)
    equity = Decimal(0)
    if usdt is None:
        _add(reasons, "数据缺失：余额中没有 USDT 明细")
    else:
        eq_raw = usdt.get("eq")
        avail_raw = usdt.get("availEq")
        if eq_raw in (None, ""):
            _add(reasons, "数据缺失：USDT 权益（eq）缺失")
        else:
            equity = _dec(eq_raw, "balance.eq")
        if avail_raw in (None, ""):
            # 可用保证金缺失时按不可用处理，绝不用权益替代。
            _add(reasons, "数据缺失：可用保证金（availEq）缺失，按不可用处理")
        else:
            available = _dec(avail_raw, "balance.availEq")

    cross_leverage = _cross_leverage(client)

    contract = _instrument(client)
    unit = mark * contract["ctVal"] * contract["ctMult"]

    position = snap.get("position")
    existing_contracts = Decimal(0)
    if position:
        if not isinstance(position, Mapping):
            raise ValueError("snap.position 必须是字典或 None")
        size = position.get("size")
        if size not in (None, ""):
            existing_contracts = abs(_dec(size, "snap.position.size"))
        if existing_contracts:
            _add(
                reasons,
                f"存在存量仓位 {_fmt(existing_contracts)} 张，需先核清后再评估新开仓",
            )
        else:
            _add(reasons, "存在存量仓位，需先核清后再评估新开仓")
        mode = str(position.get("mode", "")).strip()
        if mode and mode != "cross":
            _add(reasons, f"存量仓位保证金模式为 {mode}（逐仓），与全仓不符")

    equity_used = min(EQUITY_CAP, equity)
    if equity_used <= 0:
        target_notional = Decimal(0)
        _add(reasons, "数据缺失：USDT 权益不足，目标张数为 0")
    else:
        risk_notional = equity_used * RISK_PCT / (STOP_PCT + FRICTION_PCT)
        exposure_notional = equity_used * EXPOSURE_PCT
        target_notional = min(risk_notional, exposure_notional)

    raw_contracts = (
        target_notional / unit if unit > 0 and target_notional > 0 else Decimal(0)
    )
    contracts = _align_lot(raw_contracts, contract["lotSz"])
    if contracts < contract["minSz"]:
        if raw_contracts > 0:
            _add(
                reasons,
                f"目标张数 {_fmt(raw_contracts)} 低于最小下单量 "
                f"{_fmt(contract['minSz'])}",
            )
        elif equity_used > 0:
            _add(reasons, "目标张数为 0：权益或合约面值不足")
        contracts = Decimal(0)
    regular_notional = contracts * unit
    # 恢复态：用原目标名义的 50% 重新按 lotSz 向下取整，不复用常规张数。
    reduced_source = target_notional * RECOVERY_PCT
    reduced_contracts = _align_lot(reduced_source / unit, contract["lotSz"])
    if reduced_contracts < contract["minSz"] or contracts == 0:
        reduced_contracts = Decimal(0)
    reduced_notional = reduced_contracts * unit

    tier_cap, tier_found = _tier_cap(
        client, max(Decimal(1), contracts, existing_contracts)
    )
    if not tier_found:
        _add(reasons, "数据缺失：没有匹配张数的全仓档位")

    regular = _plan(
        state="NORMAL",
        contracts=contracts,
        notional=regular_notional,
        equity=equity_used,
        available=available,
        tier_cap=tier_cap,
        reasons=reasons,
        primary=True,
    )
    reduced = _plan(
        state="CAUTION",
        contracts=reduced_contracts,
        notional=reduced_notional,
        equity=equity_used,
        available=available,
        tier_cap=tier_cap,
        reasons=reasons,
        primary=False,
    )

    if cross_leverage is None:
        _add(reasons, "数据缺失：未取得 BTC-USDT-SWAP 的全仓杠杆")
        cross_value = 0.0
    else:
        cross_value = float(cross_leverage)
        if cross_leverage > LEVERAGE_CAP:
            _add(
                reasons, f"当前全仓杠杆 {cross_leverage.normalize():f} 超过用户上限 50"
            )
        if tier_found and cross_leverage > tier_cap:
            _add(
                reasons,
                f"当前全仓杠杆 {cross_leverage.normalize():f} 超过档位上限 {tier_cap}",
            )
        if regular["leverage"] is not None and cross_leverage != Decimal(
            regular["leverage"]
        ):
            _add(
                reasons,
                f"当前全仓杠杆 {cross_leverage.normalize():f} 与目标杠杆 "
                f"{regular['leverage']} 不符",
            )

    pending = _pending_orders(client)
    if pending:
        _add(reasons, f"存在 {pending} 笔普通挂单，需先核清")

    return {
        "blocked": True,
        "cross_leverage": cross_value,
        "available": float(available),
        "tier_cap": int(tier_cap),
        "regular": regular,
        "reduced": reduced,
        "reasons": reasons,
    }


__all__ = [
    "LEVERAGE_CAP",
    "PLAN_KEYS",
    "ProbeError",
    "READONLY_REASON",
    "SYMBOL",
    "probe",
]
