"""交易线合成工装。期初和期末的独立数据不能读取 M07 物化余额。"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from pathlib import Path

from v5.replay import SimulatedVenue
from v5.strategy import scenario_round
from v5.trading import (
    PERP,
    SPOT,
    TradingEngine,
    header,
    synthetic_context,
    synthetic_limits,
)

IDENTITY = {"account_id": "sim-A", "run_id": "sample"}
INITIAL = {
    "cash": "0",
    "collateral": "1000",
    "multiplier": "0.001",
    "leverage": 5,
    "maintenance_rate": "0.005",
}


def t(seconds, hour=7):
    return f"2026-01-01T{hour:02}:00:{seconds:02}Z"


def u(seconds):
    return t(seconds, 8)


def protection(quantity="6", *, side="sell", trigger="49000", product=PERP, key="P1"):
    return {
        "order_id": key,
        "instrument_id": product,
        "side": side,
        "quantity": quantity,
        "trigger_price": trigger,
        "trigger_source": "mark_price",
        "active": True,
        "reduce_only": True,
    }


def fill(
    fill_id="F1",
    *,
    at=None,
    order="O1",
    side="buy",
    qty="4",
    price="50000",
    fee="0.20",
    asset="USDT",
    instrument=PERP,
    sequence=2,
):
    at = at or t(15)
    return {
        **header(at, "synthetic-1"),
        "fill_id": fill_id,
        "order_id": order,
        "instrument_id": instrument,
        "side": side,
        "quantity": qty,
        "price": price,
        "fee_amount": fee,
        "fee_asset": asset,
        "liquidity_role": "taker",
        "fill_time": at,
        "received_at": at,
        "exchange_sequence": sequence,
    }


def funding(at=None, *, amount="-0.03", rate="0.0001"):
    at = at or u(0)
    event = {
        **header(at, "synthetic-1"),
        "instrument_id": PERP,
        "funding_time": at,
        "funding_rate": rate,
        "mark_price_at_settlement": "50000",
        "funding_interval_hours": 8,
        "version": "sim-funding-1",
    }
    bill = {
        "bill_id": "B1",
        "instrument_id": PERP,
        "funding_time": at,
        "amount": amount,
        "asset": "USDT",
    }
    return event, bill


def account(at=None, **overrides):
    return {
        **IDENTITY,
        "environment": "offline",
        "as_of": at or t(9),
        "version": "external-v1",
        "complete": True,
        "cursor": None,
        "watermark_before": 0,
        "watermark_after": 0,
        "cash": "0",
        "collateral": "1000",
        "btc": "0",
        "contracts": "0",
        "spot_entry": "0",
        "perp_entry": "0",
        "available_balance": "1000",
        "used_margin": "0",
        "maintenance_margin": "0",
        "marks": {PERP: "50000", SPOT: "50000"},
        "orders": [],
        "fills": [],
        "protection": [],
        "funding": [],
        "transfers": [],
        **overrides,
    }


def tape():
    return [
        {
            "event_id": "partial",
            "kind": "fill",
            "at": t(15),
            "quantity": "4",
            "price": "50000",
            "order": 1,
        },
        {
            "event_id": "late",
            "kind": "fill",
            "at": t(17),
            "quantity": "2",
            "price": "50000",
            "order": 1,
        },
        {"event_id": "end", "kind": "canceled", "at": t(18), "order": 1},
        {
            "event_id": "fund",
            "kind": "funding",
            "at": u(0),
            "instrument_id": PERP,
            "mark_price": "50000",
            "funding_rate": "0.0001",
            "funding_interval_hours": 8,
            "version": "test-v1",
        },
    ]


def venue(*, initial=None, events=None, **changes):
    params = {
        **INITIAL,
        "fee_rate": "0.001",
        "marks": {PERP: "50000", SPOT: "50000"},
        "protection_enabled": True,
        **(initial or {}),
    }
    return SimulatedVenue(
        **IDENTITY,
        initial=params,
        events=tape() if events is None else events,
        **changes,
    )


@contextmanager
def trading(root: Path, *, mode="replay", **changes):
    root.mkdir(parents=True, exist_ok=True)
    with TradingEngine(root / "trading.sqlite3", **IDENTITY, mode=mode) as engine:
        engine.initialize(**{**INITIAL, **changes})
        yield engine


def round_data(path, *, product=PERP, hour=7, **options):
    return scenario_round(
        path / (f"market-{product}.sqlite3"),
        t(0, hour),
        instrument_id=product,
        **options,
    )


def kwargs(data, snapshot, *, demand="10", limits=None):
    product = data["market"]["instrument_id"]
    return {
        "account": snapshot,
        "as_of": data["cutoff"],
        "signals": {product: data["signal"]},
        "markets": {product: data["market"]},
        "specs": {product: data["spec"]},
        "fees": {product: data["fee"]},
        "risk": data["risk"],
        "forecast": data["forecast"],
        "features": {product: data["features"]},
        "demand": {product: demand},
        "limits": limits if limits is not None else synthetic_limits(),
    }


def two_legs(path, snapshot, *, exit_short=False):
    limits = synthetic_limits(
        portfolio_budget="300",
        asset_budget="300",
        daily_budget="300",
        rolling_loss_limit="300",
        leg_budget={SPOT: "150", PERP: "150"},
        net_limit="0.3",
    )
    first = kwargs(
        round_data(path, product=SPOT), snapshot, demand="0.08", limits=limits
    )
    second = kwargs(
        round_data(path, direction=0 if exit_short else -1, stop_price="51000"),
        snapshot,
        demand="0" if exit_short else "-60",
    )
    for name in ("signals", "markets", "specs", "fees", "features", "demand"):
        first[name].update(second[name])
    first["risk"].update(
        instrument_ids=[SPOT, PERP],
        volatility=[0.01, 0.01],
        covariance=[[0.0001, 0.00009], [0.00009, 0.0001]],
    )
    first["forecast"].update(
        instrument_ids=[SPOT, PERP],
        expected_return=[0.002, -0.002],
        expected_return_se=[0.001, 0.001],
    )
    return first


def ctx(data, now=None, **overrides):
    selected = {k: data[k] for k in ("account", "markets", "specs", "fees")}
    selected.update(overrides)
    return synthetic_context(now or t(12), run_id=IDENTITY["run_id"], **selected)


def prepared(engine, root, *, data=None, demand="10", limits=None, initial=None):
    initial = initial or account()
    outcome = engine.reconcile(t(9), initial)
    assert outcome["status"] == "matched", outcome
    args = kwargs(
        data or round_data(root), outcome["account"], demand=demand, limits=limits
    )
    plan = engine.plan("D1", t(11), **args)
    assert plan["status"] == "PLANNED", plan["reasons"]
    decision = engine.review_batch(
        plan, ctx(args, risk_state=args["limits"]["risk_state"])
    )
    return args, plan, decision


def opening(engine, root, endpoint):
    args, plan, decision = prepared(engine, root)
    assert decision["action"] == "allow", decision
    sent = engine.submit(plan, decision, endpoint, lambda: ctx(args, t(13)))
    assert sent["sent"] == 1, sent
    return args, plan, decision


def complete(engine, root, endpoint):
    args, plan, decision = opening(engine, root, endpoint)
    reports = []
    for seconds in (15, 17, 18):
        item = endpoint.advance_until(t(seconds))[0]["reports"][0]
        result = engine.on_report(item)
        assert not result["reasons"], result
        reports.append(copy.deepcopy(item))
        if seconds == 15:
            engine.cancel(plan["intents"][0]["client_order_id"], endpoint, t(16))
    settlement = endpoint.advance_until(u(0))[0]
    engine.settle(
        settlement["funding_event"],
        settlement["bill"],
        source="scenario",
        decision_id="D1",
    )
    return reports
