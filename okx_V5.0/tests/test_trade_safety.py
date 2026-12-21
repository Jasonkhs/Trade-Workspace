"""T13–T22 旧超限、临发断点、并发写入者及撤减仓单的独立复验。"""

from multiprocessing import get_context
from os import _exit

import pytest

from v5.trading import Rejection, TradingEngine, synthetic_limits

from trade_cases.support import (
    IDENTITY,
    PERP,
    SPOT,
    account,
    ctx,
    prepared,
    protection,
    round_data,
    t,
    trading,
    two_legs,
    venue,
)


@pytest.mark.parametrize("partial", [True, False])
def test_m05_a1_t13_t14_deleveraging_legacy_breach_improves_on_fill(tmp_path, partial):
    held = {"contracts": "6", "perp_entry": "50000", "protection": [protection()]}
    with trading(tmp_path, **held) as engine:
        observed = account(
            **held, used_margin="60", maintenance_margin="1.5", available_balance="940"
        )
        limits = synthetic_limits(
            risk_state="DELEVERAGING",
            gross_limit="0.2",
            net_limit="0.1",
            concentration_limit="0.1",
            margin_buffer="945",
        )
        args, plan, decision = prepared(
            engine,
            tmp_path,
            data=round_data(tmp_path, direction=1 if partial else 0),
            demand="5" if partial else "0",
            initial=observed,
            limits=limits,
        )
        assert decision["action"] == "reduce_only", decision["reasons"]
        evidence = decision["limits_snapshot"]["computed"]
        assert evidence["margin_before"]["shortfall"] == "5"
        assert all(float(i["shortfall"]) <= 5 for i in evidence["tiers"])
        assert all(
            not i["violations"] and float(i["gross"]) <= 0.3 for i in evidence["paths"]
        )
        assert all(i["reduce_only"] for i in plan["intents"])
        # 即使只是减仓，临发前监督证据发生变化也必须否决。
        sent = engine.submit(
            plan,
            decision,
            venue(events=[]),
            lambda: ctx(args, t(13), risk_state="DELEVERAGING", margin_ok=False),
        )
        assert sent["sent"] == 0


@pytest.mark.parametrize("case", ["normal", "adverse", "hedged"])
def test_m05_a1_t13_unproven_or_worsening_reduction_rejected(tmp_path, case):
    held = {"contracts": "6", "perp_entry": "50000", "protection": [protection()]}
    if case == "hedged":
        held = {
            "cash": "0",
            "collateral": "6000",
            "btc": "0.08",
            "spot_entry": "50000",
            "contracts": "-60",
            "perp_entry": "50000",
            "protection": [
                protection("0.08", product=SPOT, key="P2"),
                protection("60", side="buy", trigger="51000"),
            ],
        }
    with trading(tmp_path, **held) as engine:
        if case == "hedged":
            observed = account(
                **held,
                used_margin="600",
                maintenance_margin="15",
                available_balance="5400",
            )
            args = two_legs(
                tmp_path, engine.reconcile(t(9), observed)["account"], exit_short=True
            )
            args["limits"]["risk_state"] = "DELEVERAGING"
            plan = engine.plan("D1", t(11), **args)
            review = engine.review_batch(plan, ctx(args, risk_state="DELEVERAGING"))
            assert "risk.hedge_reduction" in review["reasons"]
        else:
            observed = account(
                **held,
                used_margin="60",
                maintenance_margin="1.5",
                available_balance="940",
            )
            limits = synthetic_limits(
                risk_state="NORMAL" if case == "normal" else "DELEVERAGING",
                gross_limit="0.2",
                margin_buffer="945",
                stress_per_btc={
                    PERP: "15000" if case == "adverse" else "250",
                    SPOT: "250",
                },
            )
            _, _, review = prepared(
                engine,
                tmp_path,
                data=round_data(tmp_path, direction=0),
                demand="0",
                initial=observed,
                limits=limits,
            )
            assert "risk.margin" in review["reasons"]
        assert review["action"] == "reject"


@pytest.mark.parametrize("error", [OSError, RuntimeError, ValueError])
def test_m06_a3_t17_t22_context_failed_before_sending_is_not_unknown(tmp_path, error):
    with trading(tmp_path) as engine:
        _, plan, decision = prepared(engine, tmp_path)
        partner = venue(events=[])

        def failed():
            raise error("should-not-be-exported")

        result = engine.submit(plan, decision, partner, failed)
        assert result["sent"] == partner.calls["send"] == 0 and result["reasons"] == [
            "context.read_failed"
        ]
        assert engine.state()["open_orders"] == [] and not engine.state()["locks"]
        assert "should-not-be-exported" not in str(engine.audit())
        assert engine.reconcile(t(14), account(t(14)))["status"] == "matched"
        assert (
            engine.submit(plan, decision, partner, failed)["results"][0]["phase"]
            == "blocked"
        )
        with pytest.raises(Rejection, match="query.never_sent"):
            engine.query(plan["intents"][0]["client_order_id"], partner, t(15))


def _crashing_owner(path, possible):
    with trading(path) as engine:
        args, plan, decision = prepared(engine, path)
        partner = venue(events=[])
        if possible:
            partner.send_order = lambda request: _exit(41)
        engine.submit(
            plan, decision, partner, lambda: ctx(args, t(13)) if possible else _exit(42)
        )


@pytest.mark.parametrize("possible", [False, True])
def test_m06_a5_t17_t22_process_crash_distinguishes_registered_and_sent(
    tmp_path, possible
):
    runtime = get_context("spawn")
    owner = runtime.Process(target=_crashing_owner, args=(tmp_path, possible))
    owner.start()
    owner.join(timeout=30)
    assert owner.exitcode == (41 if possible else 42)
    with TradingEngine(tmp_path / "trading.sqlite3", **IDENTITY) as engine:
        open_orders = engine.state()["open_orders"]
        assert len(open_orders) == int(possible)
        assert sum(a["kind"] == "recovered_unsent" for a in engine.audit()) == int(
            not possible
        )
        result = engine.reconcile(t(14), account(t(14)))
        if possible:
            assert result["status"] == "pending"
            partner = venue(events=[])
            assert (
                engine.query(open_orders[0]["client_order_id"], partner, t(15))[
                    "status"
                ]
                == "unknown"
            )
            assert partner.calls["send"] == 0 and engine.state()["locks"]
        else:
            assert result["status"] == "matched" and not engine.state()["locks"]


def test_m06_a5_t22_live_owner_registration_is_not_reaped(tmp_path):
    with trading(tmp_path) as engine:
        args, plan, decision = prepared(engine, tmp_path)
        partner = venue(events=[])

        def confirm():
            with TradingEngine(tmp_path / "trading.sqlite3", **IDENTITY) as competitor:
                assert len(competitor.state()["open_orders"]) == 1
                assert not any(
                    a["kind"] == "recovered_unsent" for a in competitor.audit()
                )
            return ctx(args, t(13))

        result = engine.submit(plan, decision, partner, confirm)
        assert result["sent"] == partner.calls["send"] == 1


@pytest.mark.parametrize(
    "fault", [None, "approval", "fraction", "cooldown", "event", "stale"]
)
def test_m05_a5_t21_recovery_sizing_and_permission_must_agree(tmp_path, fault):
    with trading(tmp_path):
        pass
    with trading(tmp_path) as engine:
        limits = synthetic_limits(risk_state="RECOVERY", recovery_fraction="0.5")
        args, plan, unapproved = prepared(engine, tmp_path, limits=limits)
        assert unapproved["action"] in ("halt", "reject")
        assert plan["intents"][0]["quantity"] == "5"
        context = ctx(
            args,
            t(12),
            risk_state="RECOVERY",
            recovery_fraction="0.5",
            cooldown_complete=True,
            recovery_event=IDENTITY["run_id"],
            recovery_approved=True,
        )
        if fault and fault != "stale":
            key, value = {
                "approval": ("recovery_approved", False),
                "fraction": ("recovery_fraction", "0.7"),
                "cooldown": ("cooldown_complete", False),
                "event": ("recovery_event", "other"),
            }[fault]
            context[key] = value
        review = engine.review_batch(plan, context)
        authorized = fault in (None, "stale")
        assert (review["action"] == "allow") == authorized
        partner = venue(events=[])
        outgoing = {**context, "now": t(13), "heartbeat_at": t(13)}
        if fault == "stale":
            outgoing["recovery_approved"] = False
        sent = engine.submit(plan, review, partner, lambda: outgoing)
        assert partner.calls["send"] == sent["sent"] == int(fault is None)


def test_m06_a4_t20_ordinary_exit_canceled_only_when_flat_and_confirmed(tmp_path):
    from trade_cases.support import kwargs, opening, u

    partner = venue(
        events=[
            {
                "at": t(15),
                "event_id": "F1",
                "kind": "fill",
                "order": 1,
                "quantity": "10",
                "price": "50000",
            },
            {
                "at": u(17),
                "event_id": "P1",
                "kind": "mark",
                "price": "48950",
                "execution_price": "48930",
                "instrument_id": PERP,
            },
            {"at": u(23), "event_id": "C1", "kind": "canceled", "order": 2},
        ]
    )
    with trading(tmp_path) as engine:
        opening(engine, tmp_path, partner)
        engine.on_report(partner.advance_until(t(15))[0]["reports"][0])
        original = engine.reconcile(u(9), partner.read_account(u(9)))["account"]
        args = kwargs(round_data(tmp_path, hour=8, direction=0), original, demand="0")
        plan = engine.plan("D2", u(11), **args)
        decision = engine.review_batch(plan, ctx(args, u(12)))
        assert decision["action"] == "reduce_only"
        sent = engine.submit(plan, decision, partner, lambda: ctx(args, u(13)))
        assert sent["sent"] == 1
        client = plan["intents"][0]["client_order_id"]
        # 保护未触发时普通退出单仍有用途。
        verified = engine.reconcile(u(15), partner.read_account(u(15)))["account"]
        with pytest.raises(Rejection, match="cancel.not_flat"):
            engine.cancel(
                client,
                partner,
                u(16),
                get_context=lambda: ctx(args, u(16), account=verified),
            )
        trigger = partner.advance_until(u(17))[0]
        engine.apply_protection(trigger["fill"], protection=trigger["protection"])
        with pytest.raises(Rejection, match="cancel.unverified"):
            engine.cancel(
                client,
                partner,
                u(18),
                get_context=lambda: ctx(args, u(18), account=verified),
            )
        after = engine.reconcile(u(19), partner.read_account(u(19)))
        assert after["status"] == "matched" and after["account"]["positions"] == []
        verified = after["account"]
        with pytest.raises(Rejection, match="cancel.flat_authorization_required"):
            engine.cancel(client, partner, u(20))
        with pytest.raises(Rejection, match="context.authorized"):
            engine.cancel(
                client,
                partner,
                u(20),
                get_context=lambda: ctx(
                    args, u(20), account=verified, authorized=False
                ),
            )
        assert partner.calls["cancel"] == 0
        pending = engine.cancel(
            client,
            partner,
            u(21),
            get_context=lambda: ctx(args, u(21), account=verified),
        )
        assert (
            pending["status"] == "pending" and len(engine.state()["open_orders"]) == 1
        )
        assert engine.cancel(client, partner, u(22))["duplicate"] is True
        assert partner.calls["cancel"] == 1
        engine.on_report(partner.advance_until(u(23))[0]["reports"][0])
        assert not engine.state()["open_orders"] and not engine.state()["protection"]
        assert (
            engine.reconcile(u(24), partner.read_account(u(24)))["status"] == "matched"
        )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "no_approval",
        "changed_approval",
        "tail_missing",
        "tail_exceeded",
        "tail_scenario",
        "tail_mass",
        "tail_unit",
    ],
)
def test_m05_a2_m05_a5_t14_t20_halt_plan_specific_exit_never_waives_tail(
    tmp_path, fault
):
    from trade_cases.support import complete, kwargs, u

    partner = venue()
    with trading(tmp_path) as engine:
        complete(engine, tmp_path, partner)
        acct = engine.reconcile(u(9), partner.read_account(u(9)))["account"]
        tail = {
            "scenarios": [
                {"id": str(i), "loss": str(i * 10), "probability": "0.25"}
                for i in range(4)
            ],
            "alpha": "0.625",
            "required_ids": ["0", "1", "2", "3"],
            "horizon": "1h",
            "unit": "USDT",
            "limit": "27",
        }
        if fault == "tail_exceeded":
            tail["limit"] = "26"
        elif fault == "tail_missing":
            tail = None
        elif fault == "tail_scenario":
            tail["scenarios"].pop()
        elif fault == "tail_mass":
            tail["scenarios"][0]["probability"] = "0.05"
        elif fault == "tail_unit":
            tail["unit"] = "BTC"
        limits = synthetic_limits(
            risk_state="HALT",
            gross_limit="0.1",
            margin_buffer="945",
            tail=tail,
            tail_required=True,
        )
        inputs = kwargs(
            round_data(tmp_path, hour=8, direction=0), acct, demand="0", limits=limits
        )
        plan = engine.plan("D2", u(11), **inputs)
        assert plan["status"] == "PLANNED" and plan["intents"][0]["reduce_only"]
        approval = None if fault == "no_approval" else "D2"
        review = engine.review_batch(
            plan, ctx(inputs, u(12), risk_state="HALT", halt_reduce_for=approval)
        )
        if fault in (None, "changed_approval"):
            assert review["action"] == "reduce_only" and review["risk_state"] == "HALT"
            assert (
                review["limits_snapshot"]["computed"]["margin_before"]["shortfall"]
                != "0"
            )
        else:
            expected = {
                "no_approval": "halt.reduction_not_approved",
                "tail_missing": "tail.missing_evidence",
                "tail_exceeded": "risk.tail",
                "tail_scenario": "tail.missing_scenario",
                "tail_mass": "tail.probability_mass",
                "tail_unit": "tail.unit_or_horizon",
            }
            assert review["action"] == "reject" and expected[fault] in review["reasons"]
        current = "D1" if fault == "changed_approval" else approval
        sent = engine.submit(
            plan,
            review,
            partner,
            lambda: ctx(inputs, u(13), risk_state="HALT", halt_reduce_for=current),
        )
        assert sent["sent"] == int(fault is None) and partner.calls["send"] == 1 + int(
            fault is None
        )
        assert engine.state()["contracts"] == "6"
        assert engine.state()["protection"][0]["quantity"] == "6"
