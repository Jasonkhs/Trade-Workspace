"""M05 独立构造可能持仓的保守包络，覆盖未完成委托、双腿竞态和逐仓档位。"""

from __future__ import annotations

from decimal import Decimal
from itertools import product as combinations

from .common import (
    BPS,
    ONE,
    PERP,
    SPOT,
    ZERO,
    Wire,
    fields,
    number,
    require,
    side_sign,
    wire,
)
from .policy import expected_shortfall
from .sizing import held, price

MAX_PATHS = 4096


def _bounds(
    data: Wire, intents: list[Wire], protections: list[Wire]
) -> tuple[dict, dict]:
    """全成交前每笔挂单的可成交量独立连续。放宽交易步长产生保守上界。"""
    account = data["account"]
    limits = data["limits"]
    points = {}
    raw = {}
    all_orders = account["open_orders"] + intents
    for instrument in data["instruments"]:
        spec = data["specs"][instrument]
        rules = data["fees"][instrument]
        mark = price(data, instrument)
        multiplier = number(spec["contract_multiplier"])
        stress = number(limits["stress_per_btc"][instrument])
        rate = max(number(rules["maker_rate"]), number(rules["taker_rate"]))
        start = held(account, instrument)
        existing = exit_cost = ZERO
        if start:
            stops = [p for p in protections if p["instrument_id"] == instrument]
            require(len(stops) == 1, "risk.protection")
            stop = number(stops[0]["trigger_price"])
            entry = next(
                number(row["entry_price"])
                for row in account["positions"]
                if row["instrument_id"] == instrument
            )
            existing = abs(start) * multiplier * (abs(entry - stop) + stress)
            # 将保护先触发也纳入退出成本包络，盈利不作为继续加杠杆的资本。
            adverse = (mark - stop) if start > ZERO else (stop - mark)
            exit_cost = multiplier * (max(adverse, ZERO) + stress)
        buys = sells = reducing = ZERO
        pending = added = cash_need = fees = ZERO
        for item in all_orders:
            if item["instrument_id"] != instrument:
                continue
            sign = side_sign(item["side"])
            amount = number(item["quantity"], "quantity", positive=True)
            entry = number(item["price_limit"], "price_limit", positive=True)
            fees += amount * multiplier * entry * rate
            if instrument == SPOT and sign > ZERO:
                cash_need += (
                    amount
                    * entry
                    * (ONE + (rate if rules["fee_asset"] == "USDT" else ZERO))
                )
            if sign > ZERO:
                buys += amount
            else:
                sells += amount
                if instrument == SPOT and rules["fee_asset"] == "BTC":
                    sells += amount * rate
            if item["reduce_only"]:
                require(sign * start < ZERO, "risk.reduce_wrong_side")
                impact = number(limits["max_slippage_bps"]) / BPS
                exit_cost = max(
                    exit_cost,
                    multiplier
                    * (max(ZERO, (entry - mark) * sign) + entry * (rate + impact)),
                )
                reducing += amount
                continue
            require(sign * start >= ZERO, "risk.open_before_close")
            is_new = "order_intent_id" in item
            plan = data["signals"][instrument]["trade_plan"][instrument]
            stop = number(
                plan["stop_price"] if is_new else item.get("stop_price"),
                "risk.stop",
                positive=True,
            )
            require((entry - stop) * sign > ZERO, "risk.stop_direction")
            impact = number(limits["max_slippage_bps"]) / BPS
            require(
                stress >= entry * (2 * rate + impact), "risk.insufficient_cost_stress"
            )
            loss = amount * multiplier * (abs(entry - stop) + stress)
            if is_new:
                added += loss
            else:
                pending += loss
        require(reducing <= abs(start), "risk.over_reduction")
        low, high = start - sells, start + buys
        if instrument == SPOT:
            require(low >= ZERO, "risk.spot_short")
        # 所有可能的成交前缀均在 [low, high]。绝对值、总净和每档内保证金
        # 的上界在端点，额外列半成、保护平仓点、档位边界和跨档后一个步长。
        vertices = {start, low, high, (low + start) / 2, (high + start) / 2, ZERO}
        if instrument == PERP:
            for tier in spec["margin_tiers"]:
                cutoff = number(tier["notional_cap"]) / (mark * multiplier)
                for sign in (-ONE, ONE):
                    for boundary in (cutoff, cutoff + number(spec["lot_size"])):
                        if low <= sign * boundary <= high:
                            vertices.add(sign * boundary)
        points[instrument] = sorted(vertices)
        raw[instrument] = {
            "existing": existing,
            "pending": pending,
            "added": added,
            "cash": cash_need,
            "fees": fees,
            "exit_cost": exit_cost,
            "low": low,
            "high": high,
            "start": start,
        }
    return points, raw


def _budget_limits(
    data: Wire,
    evidence: Wire,
    raw: dict,
    *,
    fraction: Decimal,
    context: Wire,
    balances: Wire,
) -> list[str]:
    limits = data["limits"]
    equity = number(data["account"]["equity"])
    results = []
    used = sum((row["existing"] + row["pending"] for row in raw.values()), ZERO)
    added = sum((row["added"] for row in raw.values()), ZERO)
    daily = number(context.get("daily_loss"), "daily_loss", nonnegative=True)
    rolling = number(context.get("rolling_loss"), "rolling_loss", nonnegative=True)
    caps = {
        "asset": number(limits["asset_budget"]) - used,
        "portfolio": number(limits["portfolio_budget"]) - used,
        "day": number(limits["daily_budget"]) - used - daily,
        "rolling": number(limits["rolling_loss_limit"]) - used - rolling,
    }
    if added:
        if number(data["account"]["drawdown"]) >= number(limits["max_drawdown"]):
            results.append("risk.drawdown")
        for name, cap in caps.items():
            if added > max(ZERO, cap) * fraction:
                results.append("risk.budget." + name)
        for instrument, row in raw.items():
            allocation = (
                number(limits["leg_budget"][instrument])
                - row["existing"]
                - row["pending"]
            )
            if (
                row["added"]
                > min(
                    max(ZERO, allocation),
                    equity * number(limits["order_risk_fraction"]),
                )
                * fraction
            ):
                results.append("risk.budget." + instrument)
    if raw.get(SPOT, {}).get("cash", ZERO) > number(balances["cash"]):
        results.append("risk.cash")
    evidence["budgets"] = {
        "remaining": {key: wire(value) for key, value in caps.items()},
        "added": wire(added),
        "used": wire(used),
        "fraction": wire(fraction),
        "per_instrument": {
            i: {key: wire(value) for key, value in values.items()}
            for i, values in raw.items()
        },
    }
    return results


def _perpetual_tiers(
    data: Wire, raw: dict, evidence: Wire, balances: Wire
) -> list[str]:
    if PERP not in raw:
        return []
    limits = data["limits"]
    row = raw[PERP]
    spec = data["specs"][PERP]
    mark = price(data, PERP)
    multiplier = number(spec["contract_multiplier"])
    maximum = max(abs(row["low"]), abs(row["high"])) * multiplier * mark
    if not maximum:
        return []
    results = []
    leverage = limits["leverage_setting"]
    evidence["tiers"] = []
    for tier in spec["margin_tiers"]:
        # 对每个可达档位按档内最大值计提。保守计入只减仓单和在途单费用。
        cap = number(tier["notional_cap"])
        notional = min(maximum, cap)
        maintenance = notional * number(tier["maintenance_margin_rate"])
        initial_margin = notional / leverage
        need = (
            max(maintenance, initial_margin)
            + row["fees"]
            + number(limits["margin_buffer"])
        )
        margin = number(data["account"]["available_balance"]) + number(
            data["account"]["used_margin"]
        )
        collateral = min(margin, number(balances["collateral"]))
        evidence["tiers"].append(
            {
                "notional": wire(notional),
                "required": wire(need),
                "available": wire(collateral),
                "cap": tier["notional_cap"],
                "max_leverage": tier["max_leverage"],
                "maintenance": wire(maintenance),
                "initial": wire(initial_margin),
            }
        )
        if number(tier["max_leverage"]) < leverage:
            results.append("risk.tier_leverage")
        if need > collateral:
            results.append("risk.margin")
        if maximum <= cap:
            break
    else:
        results.append("risk.tier_cap")
    return results


def _margin_reduction(
    data: Wire, points: dict, raw: dict, evidence: Wire, balances: Wire
) -> list[str]:
    """对比每个可达档位的保证金和维持保证金缺口。已有缺口不能因成交而增加。"""
    if PERP not in raw:
        return []
    row = raw[PERP]
    spec = data["specs"][PERP]
    limits = data["limits"]
    unit = price(data, PERP) * number(spec["contract_multiplier"])
    leverage = limits["leverage_setting"]
    margin = number(data["account"]["available_balance"]) + number(
        data["account"]["used_margin"]
    )
    collateral = min(margin, number(balances["collateral"]))
    require(collateral > ZERO or row["start"] == ZERO, "risk.margin_unverified")
    buffer = number(limits["margin_buffer"])

    def position(quantity):
        notional = abs(quantity) * unit
        tier = next(
            (t for t in spec["margin_tiers"] if number(t["notional_cap"]) >= notional),
            None,
        )
        require(tier is not None, "risk.tier_cap")
        require(number(tier["max_leverage"]) >= leverage, "risk.tier_leverage")
        maintenance = notional * number(tier["maintenance_margin_rate"])
        initial = notional / leverage
        charge = abs(quantity - row["start"]) * row["exit_cost"]
        available = collateral - charge
        need = max(maintenance, initial) + buffer
        return {
            "notional": wire(notional),
            "required": wire(need),
            "available": wire(available),
            "exit_cost": wire(charge),
            "cap": tier["notional_cap"],
            "max_leverage": tier["max_leverage"],
            "maintenance": wire(maintenance),
            "initial": wire(initial),
            "shortfall": wire(max(ZERO, need - available)),
            "maintenance_shortfall": wire(max(ZERO, maintenance - available)),
        }

    before = position(row["start"])
    evidence["margin_before"] = before
    evidence["tiers"] = []
    failures = set()
    for quantity in points[PERP]:
        after = position(quantity)
        evidence["tiers"].append(after)
        if number(after["available"]) < ZERO or any(
            number(after[k]) > number(before[k])
            for k in ("shortfall", "maintenance_shortfall", "maintenance", "initial")
        ):
            failures.add("risk.margin")
    return sorted(failures)


def _paths(
    data: Wire,
    points: dict,
    raw: dict,
    *,
    reduce_only: bool,
    evidence: Wire,
    deleveraging: bool,
) -> list[str]:
    limits = data["limits"]
    equity = number(data["account"]["equity"])
    factors = {
        i: number(data["specs"][i]["contract_multiplier"]) * price(data, i)
        for i in points
    }
    start = [raw[i]["start"] * factors[i] for i in points]
    baseline = abs(sum(start)) / equity
    initial_gross = sum(abs(v) for v in start) / equity
    initial_peak = max(abs(v) for v in start) / equity
    evidence["before"] = {
        "gross": wire(initial_gross),
        "abs_net": wire(baseline),
        "concentration": wire(initial_peak),
        "deleveraging": deleveraging,
    }
    worst_gross = worst_net = ZERO
    count = 1
    for choices in points.values():
        count *= len(choices)
    require(count <= MAX_PATHS, "risk.paths_not_covered")
    rows = []
    failures = set()
    for quantities in combinations(*points.values()):
        values = [
            quantity * factors[i]
            for i, quantity in zip(points, quantities, strict=True)
        ]
        charge = ZERO
        changed = any(
            q != raw[i]["start"] for i, q in zip(points, quantities, strict=True)
        )
        if deleveraging:
            charge = sum(
                abs(q - raw[i]["start"]) * raw[i]["exit_cost"]
                for i, q in zip(points, quantities, strict=True)
            )
        residual = equity - charge
        require(residual > ZERO, "risk.exit_equity")
        gross = sum(abs(value) for value in values) / residual
        net = sum(values) / residual
        peak = max(abs(v) for v in values) / residual
        worst_gross = max(worst_gross, gross)
        worst_net = max(worst_net, abs(net))
        violations = []
        if gross > number(limits["gross_limit"]) and (
            not deleveraging or gross > initial_gross
        ):
            violations.append("risk.gross")
        if abs(net) > number(limits["net_limit"]) and (
            not deleveraging or abs(net) > baseline
        ):
            violations.append("risk.net")
        if peak > number(limits["concentration_limit"]) and (
            not deleveraging or peak > initial_peak
        ):
            violations.append("risk.concentration")
        if deleveraging and (
            peak > initial_peak or (changed and gross >= initial_gross)
        ):
            violations.append("risk.no_reduction")
        if reduce_only and (gross > initial_gross or abs(net) > baseline):
            violations.append("risk.hedge_reduction")
        failures.update(violations)
        rows.append(
            {
                "quantities": {
                    i: wire(q) for i, q in zip(points, quantities, strict=True)
                },
                "gross": wire(gross),
                "net": wire(net),
                "exit_cost": wire(charge),
                "concentration": wire(peak),
                "violations": violations,
            }
        )
    evidence.update(
        {
            "paths": rows,
            "worst_gross": wire(worst_gross),
            "worst_abs_net": wire(worst_net),
        }
    )
    return sorted(failures)


def stress_batch(
    data: Wire,
    intents: list[Wire],
    protections: list[Wire],
    *,
    balances: Wire,
    fraction: Decimal,
    context: Wire,
) -> tuple[Wire, list[str]]:
    evidence = {}
    limits = data["limits"]
    reduce_only = all(intent["reduce_only"] for intent in intents)
    deleveraging = reduce_only and limits["risk_state"] in ("DELEVERAGING", "HALT")
    if deleveraging:
        require(
            all(item["reduce_only"] is True for item in data["account"]["open_orders"]),
            "risk.pending_opening",
        )
    points, raw = _bounds(data, intents, protections)
    failures = _paths(
        data,
        points,
        raw,
        reduce_only=reduce_only,
        evidence=evidence,
        deleveraging=deleveraging,
    )
    failures += _budget_limits(
        data, evidence, raw, fraction=fraction, context=context, balances=balances
    )
    if deleveraging:
        failures += _margin_reduction(data, points, raw, evidence, balances)
    else:
        failures += _perpetual_tiers(data, raw, evidence, balances)
    tail = limits["tail"]
    require(tail is not None or not limits["tail_required"], "tail.missing_evidence")
    if tail is not None:
        fields(
            tail,
            ("scenarios", "alpha", "required_ids", "limit", "horizon", "unit"),
            "tail",
        )
        require(
            tail["unit"] == "USDT" and tail["horizon"] == "1h", "tail.unit_or_horizon"
        )
        value = expected_shortfall(
            tail["scenarios"], alpha=tail["alpha"], required_ids=tail["required_ids"]
        )
        evidence["tail"] = {**tail, "expected_shortfall": wire(value)}
        if value > number(tail["limit"], "tail.limit", nonnegative=True):
            failures.append("risk.tail")
    return evidence, sorted(set(failures))
