"""独立模拟账户。仅以本端实际成交、原始结算事件和标记价演算，禁止读取本地账本。"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

from .book import validate_quantity
from .common import (
    ONE,
    PERP,
    SPOT,
    ZERO,
    direction,
    header,
    number,
    require_product,
    wire,
)


def new_wallet(
    *,
    cash: str,
    collateral: str,
    multiplier: str,
    leverage: int,
    maintenance_rate: str,
    fee_rate: str,
    marks: dict,
    protection_enabled: bool,
) -> dict:
    if type(leverage) is not int or not 1 <= leverage <= 30:
        raise ValueError("超出 BTC 首版杠杆范围")
    if type(protection_enabled) is not bool:
        raise ValueError("须明确是否生成模拟保护回执")
    if not isinstance(marks, dict):
        raise ValueError("标记价格须按产品列示")
    if (
        number(maintenance_rate, nonnegative=True) >= ONE
        or number(fee_rate, nonnegative=True) >= ONE
    ):
        raise ValueError("合成费用与维持保证金率须为小于 1 的小数")
    return {
        "cash": wire(number(cash, nonnegative=True)),
        "collateral": wire(number(collateral, nonnegative=True)),
        "multiplier": wire(number(multiplier, positive=True)),
        "leverage": leverage,
        "maintenance_rate": maintenance_rate,
        "fee_rate": fee_rate,
        "marks": {
            require_product(product): wire(number(price, positive=True))
            for product, price in marks.items()
        },
        "btc": "0",
        "contracts": "0",
        "perp_entry": "0",
        "spot_entry": "0",
        "fills": [],
        "funding": [],
        "transfers": [],
        "protection": [],
        "protection_enabled": protection_enabled,
        "costs": [],
        "protection_sequence": 0,
    }


def held(wallet: dict, product: str) -> Decimal:
    return number(wallet["contracts" if require_product(product) == PERP else "btc"])


def multiplier(wallet: dict, product: str) -> Decimal:
    return number(wallet["multiplier"]) if require_product(product) == PERP else ONE


def margins(wallet: dict) -> dict:
    contracts = number(wallet["contracts"])
    used, maintenance, unrealized = ZERO, ZERO, ZERO
    if contracts:
        if PERP not in wallet["marks"]:
            raise ValueError("永续合约缺少独立标记价")
        mark = number(wallet["marks"][PERP], positive=True)
        exposure = contracts * number(wallet["multiplier"])
        position_value = abs(exposure) * mark
        used = position_value / wallet["leverage"]
        maintenance = position_value * number(wallet["maintenance_rate"])
        unrealized = exposure * (mark - number(wallet["perp_entry"]))
    return {
        "used_margin": wire(used),
        "maintenance_margin": wire(maintenance),
        "available_balance": wire(number(wallet["collateral"]) + unrealized - used),
    }


def _update_inventory(
    wallet: dict,
    product: str,
    delta: Decimal,
    price: Decimal,
    fee: Decimal,
    reduce_only: bool,
) -> None:
    old = held(wallet, product)
    new = old + delta
    if reduce_only and (old * delta >= ZERO or abs(delta) > abs(old)):
        raise ValueError("只减仓委托无法减少现有仓位")
    if product == SPOT and new < ZERO:
        raise ValueError("本版现金现货不允许裸卖空")
    if old * new < ZERO:
        raise ValueError("回放须先平后开，单笔不能反向穿仓")
    entry = number(wallet["spot_entry" if product == SPOT else "perp_entry"])
    if new == ZERO:
        next_entry = ZERO
    elif delta * old >= ZERO:
        next_entry = (abs(old) * entry + abs(delta) * price) / abs(new)
    else:
        next_entry = entry
    if product == SPOT:
        cash_after = number(wallet["cash"]) - delta * price - fee
        if cash_after < ZERO:
            raise ValueError("现货可用现金不足")
        wallet.update(btc=wire(new), cash=wire(cash_after), spot_entry=wire(next_entry))
    else:
        # 永续仅已实现盈亏和费用影响抵押品。买入时不额外扣除全部名义价值。
        realized = ZERO
        if old * delta < ZERO:
            realized = (-delta) * multiplier(wallet, product) * (price - entry)
        wallet.update(
            contracts=wire(new),
            perp_entry=wire(next_entry),
            collateral=wire(number(wallet["collateral"]) + realized - fee),
        )
        if abs(new) > abs(old) and number(margins(wallet)["available_balance"]) < ZERO:
            raise ValueError("合成账户保证金不足")


def protection_for(wallet: dict, product: str) -> dict | None:
    return next(
        (item for item in wallet["protection"] if item["instrument_id"] == product),
        None,
    )


def _refresh_protection(wallet: dict, product: str, stop_price: str | None) -> None:
    position = held(wallet, product)
    previous = protection_for(wallet, product)
    if position == ZERO:
        if previous:
            wallet["protection"].remove(previous)
        return
    if not wallet["protection_enabled"]:
        return
    trigger = number(stop_price, positive=True) if stop_price is not None else None
    if previous:
        old_stop = number(previous["trigger_price"])
        # 加仓或只减仓时不自动放宽原保护。部分平仓沿用有效保护。
        if trigger is None or (trigger - old_stop) * position < ZERO:
            trigger = old_stop
        previous.update(quantity=wire(abs(position)), trigger_price=wire(trigger))
    elif trigger is not None:
        wallet["protection_sequence"] += 1
        wallet["protection"].append(
            {
                "order_id": f"P{wallet['protection_sequence']}",
                "instrument_id": product,
                "side": "sell" if position > 0 else "buy",
                "quantity": wire(abs(position)),
                "trigger_price": wire(trigger),
                "trigger_source": "mark_price",
                "active": True,
                "reduce_only": True,
            }
        )


def _attribution(
    *,
    fee: Decimal,
    signed_base: Decimal,
    price: Decimal,
    reference: str | None,
    match: dict | None,
    fill_id: str,
) -> dict:
    # 已按成交价记账，以下价差和偏离仅解释价差成本，禁止再从资产扣款。
    result = {
        "fill_id": fill_id,
        "fee": wire(fee),
        "spread": None,
        "slippage": None,
        "delay": None,
        "execution_difference": None,
    }
    if reference is not None:
        result["execution_difference"] = wire(
            (price - number(reference, positive=True)) * signed_base
        )
    if match:
        best = number(match["best"], positive=True)
        result["slippage"] = wire((price - best) * signed_base)
        if match["midpoint"] is not None:
            midpoint = number(match["midpoint"], positive=True)
            result["spread"] = wire((best - midpoint) * signed_base)
            if reference is not None:
                result["delay"] = wire(
                    (midpoint - number(reference, positive=True)) * signed_base
                )
        result["quote_ref"] = match["key"]
    return result


def post_fill(
    wallet: dict,
    *,
    at: str,
    order_id: str,
    product: str,
    side: str,
    quantity: Decimal,
    price: Decimal,
    sequence: int,
    reduce_only: bool,
    stop_price: str | None,
    reference: str | None,
    match: dict | None = None,
) -> dict:
    """在调用方的事件事务内执行一次成交，用对手盘或脚本价格计费。"""
    validate_quantity(product, quantity)
    if quantity <= ZERO or price <= ZERO:
        raise ValueError("成交价格和成交数量必须为正")
    base = quantity * multiplier(wallet, product)
    fee = base * price * number(wallet["fee_rate"])
    sign = direction(side)
    fill_id = f"F{len(wallet['fills']) + 1}"
    _update_inventory(wallet, product, quantity * sign, price, fee, reduce_only)
    _refresh_protection(wallet, product, stop_price)
    fill = {
        **header(at),
        "fill_id": fill_id,
        "order_id": order_id,
        "instrument_id": product,
        "side": side,
        "quantity": wire(quantity),
        "price": wire(price),
        "fee_amount": wire(fee),
        "fee_asset": "USDT",
        "liquidity_role": "taker",
        "fill_time": at,
        "received_at": at,
        "exchange_sequence": sequence,
    }
    wallet["fills"].append(fill)
    wallet["costs"].append(
        _attribution(
            fee=fee,
            signed_base=base * sign,
            price=price,
            reference=reference,
            match=match,
            fill_id=fill_id,
        )
    )
    return fill


def funding_settlement(wallet: dict, event: dict) -> dict:
    """按结算瞬间的带方向名义价值核算，多头正费率支付，空头收取。"""
    if event["instrument_id"] != PERP:
        raise ValueError("仅永续合约有资金费")
    at = event["at"]
    interval = event["funding_interval_hours"]
    if type(interval) is not int or interval <= 0:
        raise ValueError("结算间隔须为正整数小时")
    if not isinstance(event["version"], str) or not event["version"]:
        raise ValueError("缺少实际结算版本")
    mark = number(event["mark_price"], positive=True)
    rate = number(event["funding_rate"])
    if abs(rate) >= ONE:
        raise ValueError("资金费率须为绝对值小于 1 的小数")
    amount = -held(wallet, PERP) * multiplier(wallet, PERP) * mark * rate
    funding = {
        **header(at),
        "instrument_id": PERP,
        "funding_time": at,
        "funding_rate": wire(rate),
        "mark_price_at_settlement": wire(mark),
        "funding_interval_hours": interval,
        "version": event["version"],
    }
    wallet["marks"][PERP] = wire(mark)
    bill = None
    if held(wallet, PERP):
        bill = {
            "bill_id": f"B{len(wallet['funding']) + 1}",
            "instrument_id": PERP,
            "funding_time": at,
            "amount": wire(amount),
            "asset": "USDT",
        }
        wallet["collateral"] = wire(number(wallet["collateral"]) + amount)
        wallet["funding"].append(bill)
    return {"kind": "funding", "at": at, "funding_event": funding, "bill": bill}


def account_view(wallet: dict) -> dict:
    fields = (
        "cash",
        "collateral",
        "btc",
        "contracts",
        "spot_entry",
        "perp_entry",
        "marks",
        "fills",
        "protection",
        "funding",
        "transfers",
    )
    return {**deepcopy({key: wallet[key] for key in fields}), **margins(wallet)}


def cost_summary(wallet: dict) -> dict:
    total = {}
    for key in ("fee", "spread", "slippage", "delay", "execution_difference"):
        values = [row[key] for row in wallet["costs"]]
        total[key] = (
            None
            if any(value is None for value in values)
            else wire(sum((number(value) for value in values), ZERO))
        )
    total["funding_cashflow"] = wire(
        sum((number(bill["amount"]) for bill in wallet["funding"]), ZERO)
    )
    return {
        "asset": "USDT",
        "totals": total,
        "by_fill": deepcopy(wallet["costs"]),
        "by_bill": deepcopy(wallet["funding"]),
        "liquidation": "未验证，合成保证金不含交易所强平模型",
    }
