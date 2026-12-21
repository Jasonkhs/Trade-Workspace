"""M07 逐笔经济事实校验与投影。无写入、审批或行情请求。"""

from __future__ import annotations

from decimal import Decimal

from .common import (
    HEADER_FIELDS,
    PERP,
    SPOT,
    ZERO,
    Wire,
    digest,
    fields,
    header,
    integer,
    iso,
    label,
    number,
    require,
    side_sign,
    time,
    validate_header,
    wire,
)

FILL_FIELDS = (
    "fill_id",
    "order_id",
    "instrument_id",
    "side",
    "quantity",
    "price",
    "fee_amount",
    "fee_asset",
    "liquidity_role",
    "fill_time",
    "received_at",
    "exchange_sequence",
)
UPDATE_FIELDS = (
    "order_id",
    "client_order_id",
    "order_intent_id",
    "status",
    "filled_quantity",
    "avg_fill_price",
    "event_time",
    "received_at",
    "exchange_sequence",
)
FUNDING_FIELDS = (
    "instrument_id",
    "funding_time",
    "funding_rate",
    "mark_price_at_settlement",
    "funding_interval_hours",
    "version",
)
BILL_FIELDS = ("bill_id", "instrument_id", "funding_time", "amount", "asset")
TRANSFER_FIELDS = (
    "transfer_id",
    "asset",
    "wallet",
    "amount",
    "event_time",
    "reference",
)
PROTECTION_FIELDS = (
    "order_id",
    "instrument_id",
    "side",
    "quantity",
    "trigger_price",
    "trigger_source",
    "reduce_only",
    "active",
)
DECIMAL_KEYS = (
    "price",
    "quantity",
    "filled_quantity",
    "avg_fill_price",
    "fee_amount",
    "amount",
    "trigger_price",
    "funding_rate",
    "mark_price_at_settlement",
)


def fact_fields(item: Wire, keys: tuple[str, ...], kind: str) -> None:
    fields(item, (*HEADER_FIELDS, *keys), kind)
    require(set(item) == set(HEADER_FIELDS + keys), f"{kind}.unexpected_field")
    validate_header(item, kind)


def semantic(obj: Wire) -> Wire:
    """按来源事实去重。重送时间和传输批次不改变同一成交的经济属性。"""
    result = {}
    for key, value in obj.items():
        if key in HEADER_FIELDS or key == "received_at":
            continue
        if key in DECIMAL_KEYS and value is not None:
            value = wire(number(value, key))
        elif key in ("event_time", "fill_time", "funding_time"):
            value = iso(time(value, key))
        result[key] = value
    return result


def check_fill(fill: Wire) -> None:
    fact_fields(fill, FILL_FIELDS, "FillEvent")
    for key in ("order_id", "fill_id"):
        label(fill[key], key)
    instrument = fill["instrument_id"]
    require(instrument in (SPOT, PERP), "FillEvent.instrument_id")
    side_sign(fill["side"])
    number(fill["quantity"], "FillEvent.quantity", positive=True)
    number(fill["price"], "FillEvent.price", positive=True)
    number(fill["fee_amount"], "FillEvent.fee_amount", nonnegative=True)
    require(
        fill["fee_asset"] in ("USDT", "BTC")
        and (instrument == SPOT or fill["fee_asset"] == "USDT"),
        "FillEvent.fee_asset",
    )
    require(fill["liquidity_role"] in ("maker", "taker"), "FillEvent.liquidity_role")
    integer(fill["exchange_sequence"], "FillEvent.exchange_sequence")
    require(
        time(fill["fill_time"])
        <= time(fill["received_at"])
        <= time(fill["available_at"]),
        "FillEvent.clock_order",
    )


def check_funding(event: Wire, bill: Wire) -> None:
    fact_fields(event, FUNDING_FIELDS, "FundingEvent")
    require(event["instrument_id"] == PERP, "FundingEvent.instrument_id")
    number(event["funding_rate"], "FundingEvent.funding_rate")
    number(
        event["mark_price_at_settlement"],
        "FundingEvent.mark_price_at_settlement",
        positive=True,
    )
    integer(event["funding_interval_hours"], "funding_interval_hours", 1)
    label(event["version"], "version")
    require(
        time(event["funding_time"]) <= time(event["available_at"]),
        "FundingEvent.future",
    )
    fields(bill, BILL_FIELDS, "bill")
    require(
        set(bill) <= set(BILL_FIELDS) | {"exchange_sequence"}, "bill.unexpected_field"
    )
    label(bill["bill_id"], "bill_id")
    require(bill["instrument_id"] == PERP and bill["asset"] == "USDT", "bill.unit")
    require(
        time(event["funding_time"]) == time(bill["funding_time"]), "bill.funding_time"
    )
    number(bill["amount"], "bill.amount")
    if "exchange_sequence" in bill:
        integer(bill["exchange_sequence"], "bill.exchange_sequence")


def check_transfer(item: Wire) -> None:
    fields(item, TRANSFER_FIELDS, "transfer")
    require(set(item) == set(TRANSFER_FIELDS), "transfer.unexpected_field")
    label(item["transfer_id"], "transfer_id")
    label(item["reference"], "reference")
    require(
        item["asset"] == "USDT" and item["wallet"] in ("cash", "collateral"),
        "transfer.unit",
    )
    require(number(item["amount"], "transfer.amount") != ZERO, "transfer.zero")
    time(item["event_time"])


def protection_problems(
    items: list[Wire], state: Wire, *, stops: Wire | None = None
) -> list[str]:
    """单品种以一笔独立、有效的保护覆盖。多笔互斥保护不能直接相加。"""
    require(isinstance(items, list), "protection.list")
    available = {}
    problems = []
    for item in items:
        fields(item, PROTECTION_FIELDS, "protection")
        require(set(item) == set(PROTECTION_FIELDS), "protection.unexpected_field")
        instrument = item["instrument_id"]
        require(instrument in (SPOT, PERP), "protection.instrument")
        label(item["order_id"], "protection.order_id")
        quantity = number(item["quantity"], "protection.quantity", positive=True)
        trigger = number(
            item["trigger_price"], "protection.trigger_price", positive=True
        )
        if instrument in available:
            problems.append("protection.ambiguous")
        available[instrument] = quantity
        held = number(state["btc" if instrument == SPOT else "contracts"])
        if item["active"] is not True or item["reduce_only"] is not True:
            problems.append("protection.inactive")
        if item["trigger_source"] != "mark_price":
            problems.append("protection.trigger_source")
        if side_sign(item["side"]) * held >= ZERO:
            problems.append("protection.side")
        if (
            stops
            and instrument in stops
            and trigger != number(stops[instrument], "stop")
        ):
            problems.append("protection.trigger_price")
    for instrument, field in ((SPOT, "btc"), (PERP, "contracts")):
        if abs(number(state[field])) != available.get(instrument, ZERO):
            problems.append("protection.quantity")
    return sorted(set(problems))


def new_balances(initial: Wire) -> Wire:
    return {
        **{
            key: initial[key]
            for key in (
                "cash",
                "collateral",
                "btc",
                "contracts",
                "spot_entry",
                "perp_entry",
            )
        },
        "fees": {"USDT": "0", "BTC": "0"},
        "funding": "0",
        "realized_pnl": "0",
        "external_flow": "0",
        "cursor": 0,
        "funding_differences": [],
    }


def _entry(
    state: Wire,
    quantity: Decimal,
    price: Decimal,
    opening_field: str,
    entry_field: str,
    multiplier: Decimal,
) -> Decimal:
    """移动加权均价。只对与原仓相反的成交部分结转盈亏。"""
    opening = number(state[opening_field])
    entry = number(state[entry_field])
    closing = opening + quantity
    profit = ZERO
    if opening * quantity >= ZERO:
        average = (opening * entry + quantity * price) / closing
    else:
        units = min(abs(opening), abs(quantity)) * multiplier
        profit = units * (price - entry) * (1 if opening > ZERO else -1)
        average = entry if opening * closing > ZERO else price
    state[opening_field] = wire(closing)
    state[entry_field] = wire(average if closing else ZERO)
    return profit


def project(
    state: Wire, fact: Wire, *, account_id: str, multiplier: Decimal
) -> list[Wire]:
    """将一条已校验事实投影到余额。资金费按实际账单入账，理论值只用于核对。"""
    rows = []
    raw = fact["content"]
    event_time = fact["event_at"]
    incoming = raw.get("available_at", event_time)

    def post(kind: str, asset: str, amount: Decimal, purpose: str, source_id: str):
        key = digest([account_id, fact["fact_key"], asset, kind, purpose])
        rows.append(
            {
                **header(incoming, "ledger-5.0", as_of=event_time),
                "ledger_entry_id": "E-" + key[:24],
                "account_id": account_id,
                "event_type": kind,
                "asset": asset,
                "amount": wire(amount),
                "event_time": event_time,
                "source_id": source_id,
                "decision_id": fact["decision_id"],
                "idempotency_key": key,
            }
        )

    def adjust(wallet: str, delta: Decimal):
        state[wallet] = wire(number(state[wallet]) + delta)

    if fact["kind"] == "fill":
        source_id = raw["fill_id"]
        quantity = side_sign(raw["side"]) * number(raw["quantity"])
        price = number(raw["price"])
        fee = number(raw["fee_amount"])
        asset = raw["fee_asset"]
        if raw["instrument_id"] == SPOT:
            pnl = _entry(state, quantity, price, "btc", "spot_entry", Decimal(1))
            adjust("cash", -quantity * price)
            post("fill", "BTC", quantity, "spot-base", source_id)
            post("fill", "USDT", -quantity * price, "spot-quote", source_id)
            adjust("btc" if asset == "BTC" else "cash", -fee)
            if number(state["btc"]) == ZERO:
                state["spot_entry"] = "0"
        else:
            pnl = _entry(state, quantity, price, "contracts", "perp_entry", multiplier)
            post("fill", PERP, quantity, "perpetual-contracts", source_id)
            if pnl:
                post("realized_pnl", "USDT", pnl, "perpetual-pnl", source_id)
            adjust("collateral", pnl - fee)
        adjust("realized_pnl", pnl)
        state["fees"][asset] = wire(number(state["fees"][asset]) + fee)
        post("fee", asset, -fee, "trading-fee", source_id)
    elif fact["kind"] == "funding":
        market, bill = raw["event"], raw["bill"]
        incoming = market["available_at"]
        signed_notional = (
            number(state["contracts"])
            * multiplier
            * number(market["mark_price_at_settlement"])
        )
        expected = -signed_notional * number(market["funding_rate"])
        actual = number(bill["amount"])
        if expected != actual:
            state["funding_differences"].append(
                {
                    "field": "funding." + bill["bill_id"],
                    "expected": wire(expected),
                    "actual": wire(actual),
                    "delta": wire(actual - expected),
                }
            )
        adjust("collateral", actual)
        adjust("funding", actual)
        post("funding", "USDT", actual, "settlement", bill["bill_id"])
    else:
        amount = number(raw["amount"])
        adjust(raw["wallet"], amount)
        if fact["kind"] == "transfer":
            adjust("external_flow", amount)
        post(fact["kind"], raw["asset"], amount, raw["wallet"], raw["transfer_id"])

    state["cursor"] = max(state["cursor"], fact["seq"])
    return rows
