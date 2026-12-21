"""固定预算的单位换算。价格 USDT/BTC，仓位数量按币或张，压力损失计 USDT。"""

from __future__ import annotations

from decimal import Decimal

from .common import (
    ONE,
    PERP,
    SPOT,
    ZERO,
    Wire,
    floor_lot,
    number,
    require,
    side_sign,
    wire,
)


def price(data: Wire, product: str) -> Decimal:
    return number(
        data["markets"][product]["mark_price" if product == PERP else "last_price"]
    )


def held(account: Wire, product: str) -> Decimal:
    return next(
        (
            number(item["quantity"])
            for item in account["positions"]
            if item["instrument_id"] == product
        ),
        ZERO,
    )


def loss_per_unit(
    entry: Decimal, stop: Decimal, stress: Decimal, multiplier: Decimal
) -> Decimal:
    require(
        entry > ZERO and stop > ZERO and multiplier > ZERO and stress >= ZERO,
        "risk.unit_invalid",
    )
    loss = (abs(entry - stop) + stress) * multiplier
    require(loss > ZERO, "risk.zero_loss")
    return loss


def exposure(
    account_quantities: dict[str, Decimal], data: Wire
) -> tuple[Decimal, Decimal]:
    equity = number(data["account"]["equity"])
    notionals = [
        quantity
        * number(data["specs"][product]["contract_multiplier"])
        * price(data, product)
        for product, quantity in account_quantities.items()
    ]
    return sum(abs(n) for n in notionals) / equity, sum(notionals) / equity


def occupied(data: Wire, protection: list[Wire]) -> dict[str, Decimal]:
    """现有仓位与所有待成交开仓单分摊一次。减仓未成交前不得释放原占用。"""
    usage = {}
    for product in data["instruments"]:
        multiplier = number(data["specs"][product]["contract_multiplier"])
        stress = number(data["limits"]["stress_per_btc"][product])
        stop = next(
            (
                number(p["trigger_price"])
                for p in protection
                if p["instrument_id"] == product
            ),
            None,
        )
        amount = ZERO
        for position in data["account"]["positions"]:
            if position["instrument_id"] != product:
                continue
            require(stop is not None, "protection.missing")
            quantity = number(position["quantity"])
            basis = number(position["entry_price"])
            amount += abs(quantity) * loss_per_unit(basis, stop, stress, multiplier)
        for order in data["account"]["open_orders"]:
            if order["instrument_id"] != product or order["reduce_only"]:
                continue
            order_stop = number(
                order.get("stop_price"), "pending.stop_price", positive=True
            )
            amount += number(order["quantity"]) * loss_per_unit(
                number(order["price_limit"]), order_stop, stress, multiplier
            )
        usage[product] = amount
    return usage


def step_quantity(
    product: str, desired: Decimal, data: Wire, pending: list[Wire]
) -> tuple[Decimal, bool, list[str]]:
    """先扣目标差额，再限制新增预算。存在反向意图时先等已有单明确终态。"""
    current = held(data["account"], product)
    reasons = []
    if current * desired < 0:
        desired = ZERO
        reasons.append("flatten_before_reverse")
    gap = desired - current
    reducing = current * gap < ZERO
    for order in pending:
        remaining = side_sign(order["side"]) * number(order["quantity"])
        require(
            remaining * gap > ZERO
            and abs(remaining) <= abs(gap)
            and order["reduce_only"] == reducing,
            "pending.recheck_required",
        )
        gap -= remaining
    if gap == ZERO:
        reasons.append("pending_covers_target" if pending else "already_at_target")
    return gap, reducing, reasons


def size_opening(
    data: Wire,
    product: str,
    requested: Decimal,
    *,
    losses: Wire,
    initial_usage: Decimal,
    used: dict[str, Decimal],
    cash: Decimal,
    margin: Decimal,
    limits: Wire,
    entry: Decimal,
    stop: Decimal,
) -> Wire:
    """新增额取单笔、单腿、BTC、组合、日内和滚动剩余额度的最小值。"""
    spec, fee, account = data["specs"][product], data["fees"][product], data["account"]
    multiplier = number(spec["contract_multiplier"])
    stress = number(limits["stress_per_btc"][product])
    unit_loss = loss_per_unit(entry, stop, stress, multiplier)
    committed = initial_usage
    planned = sum(used.values(), ZERO) - committed
    equity = number(account["equity"])
    remaining = {
        "single": equity * number(limits["order_risk_fraction"]),
        "leg": number(limits["leg_budget"][product]) - used[product],
        "asset": number(limits["asset_budget"]) - committed,
        "portfolio": number(limits["portfolio_budget"]) - committed,
        "day": number(limits["daily_budget"])
        - committed
        - number(losses["daily_loss"]),
        "rolling": number(limits["rolling_loss_limit"])
        - committed
        - number(losses["rolling_loss"]),
    }
    fraction = ONE
    if limits["risk_state"] in ("CAUTION", "RECOVERY"):
        key = limits["risk_state"].lower() + "_fraction"
        fraction = number(limits.get(key), "limits." + key, positive=True)
    # 先按整批缩小每层额度，再逐腿扣除本批已分配的风险。不能给第二腿再次分配已消耗的降额。
    scaled = {
        key: value * fraction - (ZERO if key in ("single", "leg") else planned)
        for key, value in remaining.items()
    }
    budget = max(ZERO, min(scaled.values()))
    charge = max(number(fee["maker_rate"]), number(fee["taker_rate"]))
    notional = entry * multiplier
    if product == SPOT:
        capital_limit = cash / (notional * (ONE + charge))
    else:
        margin_available = max(ZERO, margin - number(limits["margin_buffer"]))
        capital_limit = margin_available / (
            notional * (ONE / limits["leverage_setting"] + charge)
        )
    bounds = {
        "target_gap": abs(requested),
        "risk_budget": budget / unit_loss,
        "cash_or_margin": max(ZERO, capital_limit),
        "lot_max": number(spec["max_qty"]),
        "depth": number(limits["depth"][product]),
        "order_value": number(limits["order_notional_limit"]) / notional,
        "concentration": max(
            ZERO,
            equity
            * number(limits["concentration_limit"])
            / (price(data, product) * multiplier)
            - abs(held(account, product)),
        ),
    }
    # 容量及合法档位逐笔收缩。对组合上限按最终目标和 M05 的最坏路径另行复算。
    if product == PERP:
        tiers = spec["margin_tiers"]
        cap = ZERO
        for tier in tiers:
            if number(tier["max_leverage"]) < limits["leverage_setting"]:
                break
            cap = number(tier["notional_cap"])
        bounds["tier"] = max(
            ZERO,
            cap / (price(data, product) * multiplier) - abs(held(account, product)),
        )
    smallest = min(bounds.values())
    amount = floor_lot(smallest, number(spec["lot_size"]))
    reasons = [
        key
        for key, value in bounds.items()
        if value == smallest and key != "target_gap"
    ]
    if smallest > amount:
        reasons.append("lot_floor")
    if amount < number(spec["min_qty"]) or amount * notional < number(
        spec["min_notional"]
    ):
        reasons.append("below_minimum")
        amount = ZERO
    return {
        "amount": wire(amount),
        "constraints": reasons,
        "budget": wire(budget),
        "unit_loss": wire(unit_loss),
        "risk_upper": wire(budget / unit_loss),
        "layers": {key: wire(value) for key, value in remaining.items()},
        "fraction": wire(fraction),
        "scaled": {key: wire(value) for key, value in scaled.items()},
        "bounds": {key: wire(value) for key, value in bounds.items()},
        "occupied": wire(used[product]),
        "occupied_total": wire(committed + planned),
    }
