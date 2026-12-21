"""M04 与 M05 独立计算预算、两腿路径、期限、失效和研究对照。"""

from copy import deepcopy
from decimal import Decimal

import pytest

from v5.trading import (
    PERP,
    SPOT,
    Rejection,
    compare_candidates,
    evaluate_state,
    expected_shortfall,
    map_mode,
    robust_kelly,
    synthetic_limits,
)

from trade_cases.support import (
    account,
    complete,
    ctx,
    kwargs,
    prepared,
    protection,
    round_data,
    t,
    trading,
    two_legs,
    u,
    venue,
)


def test_m04_a1_t11_target_reserve_once_then_replay(tmp_path):
    with trading(tmp_path) as engine:
        partner = venue()
        data = round_data(tmp_path)
        checked = engine.reconcile(t(9), partner.read_account(t(9)))
        limits = synthetic_limits()
        plan = engine.plan_round(
            "D1", t(11), data, checked["account"], demand="10", limits=limits
        )
        calc = plan["calculations"][PERP]
        assert Decimal(calc["budget"]) == Decimal("12.50")
        assert calc["unit_loss"] == "1.25"
        assert calc["risk_upper"] == "10"
        assert plan["target"]["targets"][0]["target_quantity"] == "10"
        assert plan["target"]["targets"][0]["approved"] is False
        assert plan["intents"][0]["quantity"] == "10"
        assert plan["calculations"]["gross"] == plan["calculations"]["net"] == "0.5"
        saved = engine.decision("D1")
        assert saved["plan"] == plan
        assert saved["inputs"]["markets"][PERP] == data["market"]
        first = engine.plan_round(
            "D1", t(11), data, checked["account"], demand="10", limits=limits
        )
        second = engine.plan_round(
            "D2", t(11), data, checked["account"], demand="10", limits=limits
        )
        assert first == second == plan
        conflict = engine.plan_round(
            "D1", t(11), data, checked["account"], demand="20", limits=limits
        )
        assert conflict["status"] == "BLOCKED" and conflict["intents"] == []
        events = [item["kind"] for item in engine.audit()]
        assert events.count("decision_snapshot") == events.count("plan") == 1
        assert events.index("decision_snapshot") < events.index("plan")


@pytest.mark.parametrize("minimum,expected", [("0.01", "0.01"), ("0.02", None)])
def test_m04_a2_t11_no_double_subtraction(tmp_path, minimum, expected):
    """T11 先扣持仓与同向活动单，不再从新增上界扣一次。"""
    stop = protection("0.05", product=SPOT)
    pending = {
        "order_id": "pending",
        "instrument_id": SPOT,
        "quantity": "0.02",
        "side": "buy",
        "reduce_only": False,
        "price_limit": "50000",
        "stop_price": "49000",
    }
    starting = {
        "cash": "7500",
        "collateral": "0",
        "btc": "0.05",
        "spot_entry": "50000",
        "pending": [pending],
        "protection": [stop],
    }
    with trading(tmp_path, **starting) as engine:
        external = account(
            cash="7500",
            collateral="0",
            btc="0.05",
            spot_entry="50000",
            available_balance="0",
            protection=[stop],
            orders=[pending],
        )
        verified = engine.reconcile(t(9), external)
        assert verified["account"]["equity"] == "10000"
        limits = synthetic_limits(
            portfolio_budget="100",
            asset_budget="100",
            daily_budget="100",
            leg_budget={SPOT: "100", PERP: "100"},
        )
        data = kwargs(
            round_data(tmp_path, product=SPOT),
            verified["account"],
            demand="0.2",
            limits=limits,
        )
        data["specs"][SPOT].update(min_qty=minimum, lot_size="0.01")
        plan = engine.plan("D1", t(11), **data)
        assert plan["calculations"][SPOT]["budget"] == "12.5"
        assert plan["calculations"][SPOT]["occupied"] == "87.5"
        assert plan["calculations"][SPOT]["risk_upper"] == "0.01"
        if expected:
            assert plan["intents"][0]["quantity"] == expected
            assert plan["target"]["targets"][0]["target_quantity"] == "0.08"
            decision = engine.review_batch(plan, ctx(data))
            assert decision["action"] == "allow", decision
        else:
            assert plan["status"] == "BLOCKED" and not plan["intents"]
            assert "below_minimum" in plan["reasons"]


@pytest.mark.parametrize(
    "mode,direction,demand,status",
    [
        ("target", 1, "6", "HOLD"),
        ("target", 0, "0", "PLANNED"),
        ("missing", 1, "0", "NO_NEW_DECISION"),
        ("hold", 1, "0", "HOLD"),
        ("target", 1, "10", "PLANNED"),
    ],
)
def test_m04_a3_t35_next_target_holds_or_exits(
    tmp_path, mode, direction, demand, status
):
    partner = venue()
    with trading(tmp_path) as engine:
        complete(engine, tmp_path, partner)
        result = engine.reconcile(u(9), partner.read_account(u(9)))
        assert result["status"] == "matched"
        next_data = round_data(tmp_path, hour=8, mode=mode, direction=direction)
        decision = engine.plan_round(
            "D2",
            u(11),
            next_data,
            result["account"],
            demand=demand,
            limits=synthetic_limits(),
        )
        assert decision["status"] == status, decision
        if status == "PLANNED":
            expected = "6" if direction == 0 else "4"
            intent = decision["intents"][0]
            assert intent["quantity"] == expected and intent["reduce_only"] == (
                direction == 0
            )
            assert intent["side"] == ("sell" if direction == 0 else "buy")
        else:
            assert decision["intents"] == []
        assert partner.calls["send"] == 1
        assert engine.state()["protection"][0]["quantity"] == "6"
        assert engine.decision("D2")["inputs"]["account"] == result["account"]


@pytest.mark.parametrize("exit_short", [True, False])
def test_m04_a4_m05_a1_t12_t13_hedge_requires_path_check(tmp_path, exit_short):
    """M04-A4、M05-A1、T12、T13 单独平空或先成交现货会把净敞口扩大到 40%。"""
    if exit_short:
        held = {
            "cash": "0",
            "collateral": "6000",
            "btc": "0.08",
            "spot_entry": "50000",
            "contracts": "-60",
            "perp_entry": "50000",
            "protection": [
                protection("0.08", product=SPOT),
                protection("60", side="buy", trigger="51000", key="P2"),
            ],
        }
        external = account(
            **held, used_margin="600", maintenance_margin="15", available_balance="5400"
        )
    else:
        held = {"cash": "5000", "collateral": "5000"}
        external = account(**held, available_balance="5000")
    with trading(tmp_path, **held) as engine:
        checked = engine.reconcile(t(9), external)
        assert checked["status"] == "matched"
        assert checked["account"]["equity"] == "10000"
        inputs = two_legs(tmp_path, checked["account"], exit_short=exit_short)
        planned = engine.plan("D1", t(11), **inputs)
        assert planned["status"] == "PLANNED", planned
        assert planned["calculations"]["gross"] == ("0.4" if exit_short else "0.7")
        assert planned["calculations"]["net"] == ("0.4" if exit_short else "0.1")
        verdict = engine.review_batch(planned, ctx(inputs))
        assert verdict["action"] == "reject" and "risk.net" in verdict["reasons"]
        paths = verdict["limits_snapshot"]["computed"]["paths"]
        assert any(
            item["gross"] == "0.4" and item["net"] == "0.4" and item["violations"]
            for item in paths
        )
        partner = venue()
        sent = engine.submit(planned, verdict, partner, lambda: ctx(inputs, t(13)))
        assert partner.calls["send"] == sent["sent"] == 0


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("horizon", "RiskSnapshot.horizon.missing"),
        ("multiplier", "InstrumentSpec.contract_multiplier.missing"),
        ("expired", "StrategySignal.expired"),
        ("capacity", "below_minimum"),
        ("fee_unknown", "FeeSchedule.unit"),
        ("quantity_unit", "InstrumentSpec.unit"),
        ("risk_order", "RiskSnapshot.instrument_order"),
        ("wrong_horizon", "ForecastBundle.horizon_or_order"),
        ("late_field", "MarketSnapshot.ask_price.stale"),
        ("unknown_risk", "RiskSnapshot.schema_version"),
        ("unpublished", "RiskSnapshot.future"),
        ("forecast_error", "ForecastBundle.negative_se"),
        ("zero_without_exit", "StrategySignal.exit_not_explicit"),
    ],
)
def test_m04_a5_t27_t28_t30_fail_before_intents(tmp_path, fault, reason):
    with trading(tmp_path) as engine:
        initial = engine.reconcile(t(9), account())["account"]
        inputs = kwargs(round_data(tmp_path), initial)
        match fault:
            case "horizon":
                del inputs["risk"]["horizon"]
            case "multiplier":
                del inputs["specs"][PERP]["contract_multiplier"]
            case "expired":
                inputs["signals"][PERP]["valid_until"] = t(11)
            case "capacity":
                inputs["limits"]["depth"][PERP] = "0"
            case "fee_unknown":
                inputs["fees"][PERP]["fee_asset"] = "USD"
            case "quantity_unit":
                inputs["specs"][PERP]["base_asset"] = "ETH"
            case "risk_order":
                inputs["risk"]["instrument_ids"] = [SPOT]
            case "wrong_horizon":
                inputs["forecast"]["horizon"] = "1d"
            case "late_field":
                inputs["markets"][PERP]["field_available_at"]["ask_price"] = t(12)
            case "unknown_risk":
                inputs["risk"]["schema_version"] = "9.0"
            case "unpublished":
                inputs["risk"]["available_at"] = t(11)
            case "forecast_error":
                inputs["forecast"]["expected_return_se"] = [-0.001]
            case "zero_without_exit":
                inputs["signals"][PERP]["direction"] = 0
        result = engine.plan("D1", t(11), **inputs)
        assert result["status"] == "BLOCKED" and reason in result["reasons"]
        assert not result["intents"] and engine.state()["fills"] == []
        assert engine.decision("D1")["approvals"] == []


@pytest.mark.parametrize(
    "fault",
    [
        "modified",
        "leg_missing",
        "heartbeat",
        "account",
        "wrong_env",
        "rule_change",
        "expired",
        "price_changed",
        "old_approval",
        "target_changed",
    ],
)
def test_m05_a2_t14_t32_approval_is_bound_to_latest_context(tmp_path, fault):
    """M05-A2、T14、T32 更换批次、价格、上下文或账户均不得投递。"""
    with trading(tmp_path) as engine:
        args, plan, decision = prepared(engine, tmp_path)
        assert decision["action"] == "allow"
        context = ctx(args, t(13))
        partner = venue(events=[])
        match fault:
            case "modified":
                plan["intents"][0]["quantity"] = "9"
            case "leg_missing":
                plan["intents"].pop()
            case "heartbeat":
                context["heartbeat_ok"] = False
            case "account":
                context["account"]["open_orders"].append({"quantity": "1"})
            case "wrong_env":
                context["environment"] = "demo"
            case "rule_change":
                context["specs"][PERP]["lot_size"] = "2"
            case "expired":
                context["now"] = decision["valid_until"]
            case "price_changed":
                plan["intents"][0]["price_limit"] = "49999"
            case "old_approval":
                decision["risk_decision_id"] = "A-old"
            case "target_changed":
                plan["target"]["targets"][0]["target_quantity"] = "11"
        outcome = engine.submit(plan, decision, partner, lambda: context)
        assert partner.calls["send"] == outcome["sent"] == 0
        assert outcome["reasons"]
        if fault in ("heartbeat", "account", "wrong_env", "rule_change", "expired"):
            assert engine.audit()[-1]["kind"] == "preflight_reject"
            assert any(row["kind"] == "registered" for row in engine.audit())


@pytest.mark.parametrize("kind", ["reduction", "opposite", "unmatched", "increase"])
def test_m05_a3_t15_expired_risk_only_allows_reaudited_reduction(tmp_path, kind):
    starting = {"contracts": "6", "perp_entry": "50000", "protection": [protection()]}
    with trading(tmp_path, **starting) as engine:
        observed = account(
            **starting,
            used_margin="60",
            maintenance_margin="1.5",
            available_balance="940",
        )
        snapshot = engine.reconcile(t(9), observed)["account"]
        options = (
            {"direction": 0}
            if kind in ("reduction", "unmatched")
            else (
                {"direction": -1, "stop_price": "51000"} if kind == "opposite" else {}
            )
        )
        requested = (
            "0"
            if kind in ("reduction", "unmatched")
            else ("-8" if kind == "opposite" else "9")
        )
        inputs = kwargs(round_data(tmp_path, **options), snapshot, demand=requested)
        inputs["risk"]["valid_until"] = t(10)
        if kind == "unmatched":
            engine.reconcile(t(10), {**observed, "as_of": t(10), "complete": False})
        plan = engine.plan("D1", t(11), **inputs)
        if kind in ("increase", "unmatched"):
            assert not plan["intents"]
        else:
            if kind == "opposite":
                # 无反向开仓。只允许先平已有六张，待核清后独立决策。
                assert "flatten_before_reverse" in plan["reasons"]
                assert plan["target"]["targets"][0]["target_quantity"] == "0"
            verdict = engine.review_batch(plan, ctx(inputs))
            assert (
                verdict["action"] == "reduce_only"
                and "expired_risk_reduce_only" in verdict["reasons"]
            )
            assert plan["intents"][0]["quantity"] == "6"
            assert plan["intents"][0]["reduce_only"] is True


def test_m05_a4_t20_t23_t31_immutable_freezes_and_state_rules(tmp_path):
    assert not map_mode("REDUCE_ONLY", requested="NORMAL")["compatible"]
    assert not map_mode("REDUCE_ONLY", requested="DELEVERAGING")["compatible"]
    assert not evaluate_state("RECOVERY", reconciled=False)["allow_reduce"]
    assert not evaluate_state("CAUTION", reconciled=True)["allow_new"]
    assert evaluate_state("CAUTION", reconciled=True, reduced_fraction="0.1")[
        "allow_new"
    ]
    for state in ("HALT", "DELEVERAGING"):
        assert not evaluate_state(
            state,
            reconciled=True,
            requested="NORMAL",
            approved=True,
            conditions_met=True,
        )["allow_new"]
    with trading(tmp_path) as engine:
        args, plan, decision = prepared(engine, tmp_path)
        identifier = engine.freeze("manual_intervention", t(12), "incident-1")
        partner = venue()
        stale = ctx(
            args,
            t(13),
            recovery_approved=True,
            recovery_event="old-case",
            heartbeat_ok=False,
        )
        assert engine.submit(plan, decision, partner, lambda: stale)["sent"] == 0
        assert engine.state()["locks"][0]["incident_id"] == identifier
    with trading(tmp_path) as engine:
        assert engine.reconcile(t(14), account(t(14)))["status"] == "matched"
        assert engine.state()["locks"][0]["incident_id"] == identifier


def test_m05_a5_discrete_tail_split_and_missing_scenario(tmp_path):
    scenarios = [
        {"id": str(i), "loss": str(i * 10), "probability": "0.25"} for i in range(4)
    ]
    params = {"required_ids": ["0", "1", "2", "3"], "alpha": "0.625"}
    for items in (scenarios, list(reversed(scenarios))):
        assert expected_shortfall(items, **params).quantize(
            Decimal("0.0001")
        ) == Decimal("26.6667")
    with pytest.raises(Rejection, match="missing_scenario"):
        expected_shortfall(scenarios[:3], **params)
    limits = synthetic_limits(
        tail={
            **params,
            "scenarios": scenarios,
            "limit": "26",
            "horizon": "1h",
            "unit": "USDT",
        }
    )
    with trading(tmp_path) as engine:
        _, _, verdict = prepared(engine, tmp_path, limits=limits)
        assert verdict["action"] == "reject" and "risk.tail" in verdict["reasons"]


def test_t13_t14_mid_tier_leverage_and_50x_draft(tmp_path):
    with trading(tmp_path) as engine:
        data = round_data(tmp_path)
        inputs = kwargs(data, engine.reconcile(t(9), account())["account"])
        tiers = inputs["specs"][PERP]["margin_tiers"]
        tiers[0]["notional_cap"] = "250"
        tiers.append(
            {
                "notional_cap": "1000",
                "max_leverage": "3",
                "maintenance_margin_rate": "0.01",
            }
        )
        plan = engine.plan("D1", t(11), **inputs)
        assert plan["intents"][0]["quantity"] == "5"
        assert "tier" in plan["reasons"]
        assert engine.review_batch(plan, ctx(inputs))["action"] == "allow"
    with trading(tmp_path / "invalid") as engine:
        data = round_data(tmp_path / "invalid")
        inputs = kwargs(
            data,
            engine.reconcile(t(9), account())["account"],
            limits=synthetic_limits(leverage_setting=50),
        )
        result = engine.plan("D1", t(11), **inputs)
        assert not result["intents"] and "leverage.range" in result["reasons"]


def test_research_only_kelly_and_constrained_comparison(tmp_path):
    assert robust_kelly(0.002, 0.001, 0.0001)["fractional_kelly_weight"] == 5.0
    with pytest.raises(Rejection):
        robust_kelly(0.002, 0.001, 0)
    data = round_data(tmp_path)
    params = {
        "instruments": [PERP],
        "current": [0],
        "risk": data["risk"],
        "forecast": data["forecast"],
        "gross_limit": 1.0,
        "net_limit": 0.6,
        "transaction_cost": 0.0005,
        "holding_cost": 0.0001,
        "risk_aversion": 3.0,
    }
    outcome = compare_candidates([[0.1], [0.5], [0.9]], **params)
    assert outcome["best"]["weights"] == [0.5]
    assert outcome["evaluated"][2]["reasons"] == ["net_limit"]
    assert compare_candidates([[0.8]], **params)["best"] is None
    changed = deepcopy(params)
    changed["forecast"]["return_definition"] = "simple_net_decimal_1h"
    with pytest.raises(Rejection, match="double_cost"):
        compare_candidates([[0.3]], **changed)
