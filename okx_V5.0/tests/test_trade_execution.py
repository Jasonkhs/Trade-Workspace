"""M06 使用 M08 真实隔离模拟器和故障注入，断言投递次数、明细、保护和账本。"""

from copy import deepcopy
from decimal import Decimal
from multiprocessing import get_context

import pytest

from v5.trading import (
    PERP,
    Rejection,
    TradingEngine,
    diagnose_account,
    diagnose_legacy_approvals,
    map_mode,
    map_risk,
)

from trade_cases.support import (
    IDENTITY,
    account,
    complete,
    ctx,
    kwargs,
    opening,
    prepared,
    round_data,
    t,
    trading,
    two_legs,
    u,
    venue,
)


def test_m06_a1_m05_a2_t14_t15_explicitly_approved_ordinary_and_exit(tmp_path):
    """M06-A1、M05-A2、T14、T15 有效普通单与重新签发的保守减仓须各发一次。"""
    partner = venue()
    with trading(tmp_path) as engine:
        complete(engine, tmp_path, partner)
        check = engine.reconcile(u(9), partner.read_account(u(9)))
        args = kwargs(
            round_data(tmp_path, hour=8, direction=0), check["account"], demand="0"
        )
        args["risk"]["valid_until"] = u(10)
        plan = engine.plan("D2", u(11), **args)
        approval = engine.review_batch(plan, ctx(args, u(12)))
        assert approval["action"] == "reduce_only"
        assert "expired_risk_reduce_only" in approval["reasons"]
        assert plan["intents"][0]["reduce_only"] is True
        sent = engine.submit(plan, approval, partner, lambda: ctx(args, u(13)))
        assert sent["sent"] == 1 and not sent["reasons"]
        assert partner.calls["send"] == 2
        assert (
            engine.submit(plan, approval, partner, lambda: ctx(args, u(14)))["sent"]
            == 0
        )
        assert partner.calls["send"] == 2
        assert [r["kind"] for r in engine.audit()].count("preflight") == 2


def test_m06_a1_t32_two_leg_batch_cannot_drop_one_leg(tmp_path):
    with trading(tmp_path, cash="5000", collateral="5000") as engine:
        partner = venue(initial={"cash": "5000", "collateral": "5000"}, events=[])
        verified = engine.reconcile(t(9), partner.read_account(t(9)))
        args = two_legs(tmp_path, verified["account"])
        args["limits"]["net_limit"] = "0.6"
        plan = engine.plan("D1", t(11), **args)
        assert len(plan["intents"]) == 2
        approved = engine.review_batch(plan, ctx(args))
        assert approved["action"] == "allow", approved
        modified = deepcopy(plan)
        modified["intents"].pop()
        assert (
            engine.submit(modified, approved, partner, lambda: ctx(args, t(13)))["sent"]
            == 0
        )
        assert partner.calls["send"] == 0
        assert (
            engine.submit(plan, approved, partner, lambda: ctx(args, t(13)))["sent"]
            == 2
        )
        assert partner.calls["send"] == 2


@pytest.mark.parametrize(
    "fault",
    [
        "heartbeat",
        "account",
        "stale",
        "environment",
        "clock",
        "authorization",
        "retired",
        "writer",
    ],
)
def test_m06_a1_t14_t23_t24_after_registration_fresh_check(tmp_path, fault):
    with trading(tmp_path) as engine:
        args, plan, approval = prepared(engine, tmp_path)
        partner = venue(events=[])

        def changed():
            assert engine.audit()[-1]["kind"] == "registered"
            data = ctx(args, t(13))
            if fault == "account":
                data["account"]["equity"] = "1001"
            else:
                key, value = {
                    "heartbeat": ("heartbeat_ok", False),
                    "stale": ("heartbeat_at", t(3)),
                    "environment": ("environment", "paper"),
                    "clock": ("clock_skew_ms", 501),
                    "authorization": ("authorized", False),
                    "retired": ("retired", True),
                    "writer": ("writer_ok", False),
                }[fault]
                data[key] = value
            return data

        result = engine.submit(plan, approval, partner, changed)
        assert result["sent"] == partner.calls["send"] == 0
        assert engine.audit()[-1]["kind"] == "preflight_reject"
        assert engine.state()["open_orders"] == []


def test_m06_a2_t17_t33_unknown_original_query_and_restart(tmp_path):
    """T17、T33 受理后丢包，首次空查，重启后二次按原号补查，始终一笔。"""
    partner = venue(drop_ack=True, empty_queries=1)
    with trading(tmp_path) as engine:
        args, plan, approval = opening(engine, tmp_path, partner)
        client = plan["intents"][0]["client_order_id"]
        assert engine.state()["open_orders"][0]["quantity"] == "10"
        assert engine.state()["risk_occupation"]["total"] == "12.5"
        assert engine.query(client, partner, t(14))["status"] == "unknown"
        assert engine.state()["locks"]
    with trading(tmp_path) as engine:
        result = engine.query(client, partner, t(14))
        assert result["status"] == "new"
        assert engine.state()["orders"][0]["client_order_id"] == client
        assert (
            engine.submit(plan, approval, partner, lambda: ctx(args, t(14)))["sent"]
            == 0
        )
        assert partner.calls["send"] == 1 and partner.calls["query"] == 2
        modified = deepcopy(plan)
        modified["intents"][0]["quantity"] = "11"
        assert (
            "client_id.conflict"
            in engine.submit(modified, approval, partner, lambda: ctx(args, t(14)))[
                "reasons"
            ]
        )
        assert partner.calls["send"] == 1
        external = partner.read_account(t(14))
        assert engine.reconcile(t(14), external)["status"] == "matched"
        assert engine.state()["locks"]


@pytest.mark.parametrize("point", ["before_send", "after_send"])
def test_m06_a2_t17_crash_at_delivery_boundary(tmp_path, point):
    """登记后和送达后分别断电，查证前后均禁止重发。"""
    partner = venue(events=[])
    send = partner.send_order

    def crash(request):
        if point == "after_send":
            send(request)
        raise RuntimeError("power failure")

    partner.send_order = crash
    with trading(tmp_path) as engine:
        args, plan, approval = prepared(engine, tmp_path)
        with pytest.raises(RuntimeError, match="power failure"):
            engine.submit(plan, approval, partner, lambda: ctx(args, t(13)))
        assert engine.audit()[-1]["kind"] == "possibly_sent"
    with trading(tmp_path) as engine:
        original = plan["intents"][0]["client_order_id"]
        assert (
            engine.submit(plan, approval, partner, lambda: ctx(args, t(13)))["sent"]
            == 0
        )
        query = engine.query(original, partner, t(14))
        assert query["status"] == ("new" if point == "after_send" else "unknown")
        assert partner.calls["send"] == (1 if point == "after_send" else 0)
        assert engine.state()["locks"]


def test_m06_a2_t17_explicit_rejection_never_becomes_unknown(tmp_path):
    with trading(tmp_path) as engine:
        partner = venue(reject_order=True)
        args, plan, approval = opening(engine, tmp_path, partner)
        assert engine.state()["orders"][0]["status"] == "rejected"
        assert engine.state()["fills"] == engine.state()["open_orders"] == []
        assert (
            engine.submit(plan, approval, partner, lambda: ctx(args, t(14)))["sent"]
            == 0
        )
        assert engine.state()["collateral"] == "1000"


def test_m06_a3_t18_t34_partial_cancel_race_duplicate_terminal(tmp_path):
    with trading(tmp_path) as engine:
        partner = venue()
        _, plan, _ = opening(engine, tmp_path, partner)
        client = plan["intents"][0]["client_order_id"]
        first = partner.advance_until(t(15))[0]["reports"][0]
        engine.on_report(first)
        assert engine.state()["protection"][0]["quantity"] == "4"
        assert engine.cancel(client, partner, t(16))["status"] == "pending"
        assert engine.cancel(client, partner, t(16))["duplicate"]
        assert partner.calls["cancel"] == 1
        assert engine.state()["open_orders"][0]["cancel_pending"]
        second = partner.advance_until(t(17))[0]["reports"][0]
        engine.on_report(second)
        before = engine.state()
        assert before["open_orders"][0]["quantity"] == "4"
        assert before["risk_occupation"]["total"] == "12.5"
        terminal = partner.advance_until(t(18))[0]["reports"][0]
        engine.on_report(terminal)
        assert engine.on_report(second)["status"] == "duplicate"
        assert engine.on_report(first)["status"] == "duplicate"
        after = engine.state()
        assert after["risk_occupation"]["total"] == "7.5"
        assert after["protection"][0]["quantity"] == "6"
        assert after["open_orders"] == []
        assert after["orders"][0]["status"] == "canceled"
        assert len(after["fills"]) == 2
        assert Decimal(after["fees"]["USDT"]) == Decimal("0.30")
        assert after["locks"] == []


def test_m06_a3_t18_missing_report_arrives_after_terminal(tmp_path):
    partner = venue()
    with trading(tmp_path) as engine:
        _, plan, _ = opening(engine, tmp_path, partner)
        client = plan["intents"][0]["client_order_id"]
        engine.on_report(partner.advance_until(t(15))[0]["reports"][0])
        engine.cancel(client, partner, t(16))
        second, terminal = partner.advance_until(t(18))
        entry = engine.on_report(terminal["reports"][0])
        assert "order.detail_gap" in entry["reasons"]
        engine.on_report(second["reports"][0])
        assert engine.state()["contracts"] == "6"
        assert engine.state()["orders"][0]["status"] == "canceled"
        assert engine.state()["locks"]


@pytest.mark.parametrize(
    "fault",
    ["undersized", "missing", "direction", "reduce", "trigger", "source", "duplicate"],
)
def test_m06_a4_t15_t20_bad_protection_books_fill_and_blocks_new_risk(tmp_path, fault):
    with trading(tmp_path) as engine:
        partner = venue()
        opening(engine, tmp_path, partner)
        raw = partner.advance_until(t(15))[0]["reports"][0]
        if fault == "missing":
            del raw["protection"]
        elif fault == "duplicate":
            raw["protection"].append(dict(raw["protection"][0]))
        else:
            key, value = {
                "undersized": ("quantity", "3"),
                "direction": ("side", "buy"),
                "reduce": ("reduce_only", False),
                "trigger": ("trigger_price", "48000"),
                "source": ("trigger_source", "last_price"),
            }[fault]
            raw["protection"][0][key] = value
        reply = engine.on_report(raw)
        assert reply["reasons"] and engine.state()["locks"]
        assert engine.state()["contracts"] == "4"
        assert engine.state()["collateral"] == "999.8"
        assert engine.state()["protection"] == []


def test_m06_a4_t20_protection_fill_closes_position_once(tmp_path):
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
                "at": t(17),
                "event_id": "S1",
                "kind": "mark",
                "instrument_id": PERP,
                "price": "48950",
                "execution_price": "48930",
            },
        ]
    )
    with trading(tmp_path) as engine:
        opening(engine, tmp_path, partner)
        engine.on_report(partner.advance_until(t(15))[0]["reports"][0])
        triggered = partner.advance_until(t(17))[0]
        assert triggered["kind"] == "protection_fill"
        result = engine.apply_protection(
            triggered["fill"], protection=triggered["protection"]
        )
        assert result["status"] == "applied"
        assert (
            engine.apply_protection(triggered["fill"], protection=[])["status"]
            == "duplicate"
        )
        state = engine.state()
        assert state["contracts"] == "0" and not state["protection"]
        assert state["risk_occupation"]["total"] == "0"
        assert state["realized_pnl"] == "-10.7"
        assert Decimal(state["collateral"]) == Decimal("988.3107")
        assert (
            engine.reconcile(t(18), partner.read_account(t(18)))["status"] == "matched"
        )
        assert engine.state()["losses"] == {
            "daily_loss": "11.6893",
            "rolling_loss": "11.6893",
        }


def _contest(path, plan, decision, context, barrier, message):
    partner = venue(events=[])
    with TradingEngine(path, **IDENTITY) as contender:
        barrier.wait(timeout=30)
        result = contender.submit(plan, decision, partner, lambda: context)
    message.put((partner.calls["send"], result["sent"]))


def test_m06_a5_t22_two_processes_single_delivery(tmp_path):
    """T22 两个独立 Python 进程同一时刻争取同一客户号。"""
    runtime = get_context("spawn")
    barrier = runtime.Barrier(2)
    message = runtime.Queue()
    with trading(tmp_path) as engine:
        args, plan, decision = prepared(engine, tmp_path)
        context = ctx(args, t(13))
        partner = venue(events=[])
        worker = runtime.Process(
            target=_contest,
            args=(
                tmp_path / "trading.sqlite3",
                plan,
                decision,
                context,
                barrier,
                message,
            ),
        )
        worker.start()
        barrier.wait(timeout=30)
        owner = engine.submit(plan, decision, partner, lambda: context)
        worker.join(timeout=30)
        assert worker.exitcode == 0
        calls, sent = message.get(timeout=5)
        assert partner.calls["send"] + calls == 1
        assert owner["sent"] + sent == 1
        assert sum(item["kind"] == "possibly_sent" for item in engine.audit()) == 1


@pytest.mark.parametrize("point", ["registered", "possibly_sent"])
def test_m06_a5_t17_t22_disk_full_no_side_effects(tmp_path, point):
    with trading(tmp_path) as engine:
        args, plan, decision = prepared(engine, tmp_path)
        partner = venue(events=[])
        assert point in ("registered", "possibly_sent")
        engine.ledger.db.execute(f"""
            CREATE TEMP TRIGGER inject_write_failure BEFORE INSERT ON journal
            WHEN NEW.kind='{point}' BEGIN SELECT RAISE(ABORT,'test: full'); END
        """)
        result = engine.submit(plan, decision, partner, lambda: ctx(args, t(13)))
        assert result["sent"] == partner.calls["send"] == 0
        assert result["reasons"][0].startswith("storage.")
        assert not engine.state()["fills"]
        if point == "registered":
            assert engine.state()["open_orders"] == []


@pytest.mark.parametrize(
    "fault", ["offline", "environment", "account", "run", "mode", "credential"]
)
def test_t24_execution_identity_and_fake_secret(tmp_path, fault):
    partner = venue(events=[])
    with trading(tmp_path) as engine:
        args, plan, decision = prepared(engine, tmp_path)
        context = ctx(args, t(13))
        if fault == "offline":
            partner.offline = False
        elif fault == "environment":
            partner.environment = None
        elif fault == "account":
            partner.account_id = "sim-B"
        elif fault == "run":
            partner.run_id = "Y"
        elif fault == "mode":
            context["mode"] = "demo"
        elif fault == "credential":
            context["api_key"] = "fictional-do-not-save"
        outcome = engine.submit(plan, decision, partner, lambda: context)
        assert outcome["sent"] == partner.calls["send"] == 0
        assert "fictional-do-not-save" not in str(engine.audit())
        assert (
            b"fictional-do-not-save" not in (tmp_path / "trading.sqlite3").read_bytes()
        )


def test_t31_t32_t33_legacy_diagnostics_no_upgrade_or_reissue(tmp_path):
    original = {
        "decision_id": "legacy-D",
        "order_intent_id": "legacy-I",
        "product": "BTCUSDT-PERP",
        "side": "sell",
        "quantity": "2",
        "limit_price": "50000",
        "reduce_only": True,
        "created_at": t(11),
        "expires_at": t(40),
    }
    options = {"time_in_force": "gtc", "max_slippage_bps": "10"}
    with trading(tmp_path) as engine:
        mapped = engine.reserve_legacy_intent(original, **options)
        assert (
            mapped["instrument_id"] == PERP
            and mapped["quantity"] == "2"
            and mapped["side"] == "sell"
        )
        assert "client_order_id" in mapped
        old = {"order_intent_id": "legacy-I", "verdict": "allow"}
        assert not diagnose_legacy_approvals([mapped], [old])["can_submit"]
        denied = diagnose_legacy_approvals([mapped], [{**old, "verdict": "reject"}])
        assert "legacy.missing_or_denied.legacy-I" in denied["reasons"]
        for mode in ("NORMAL", "HALT", "RECOVERY"):
            assert map_mode(mode)["compatible"]
        for mode in ("CAUTION", "DELEVERAGING"):
            assert not map_mode(mode, origin="1.0", requested="NORMAL")["compatible"]
        first = engine.reconcile(t(9), account())["account"]
        prior = {
            "snapshot_id": "A0",
            "available_at": t(9),
            "equity": "1000",
            "reconciled": True,
            "positions": [],
        }
        assert not diagnose_account(prior, first)["execution_authorized"]
    with trading(tmp_path) as engine:
        assert engine.reserve_legacy_intent(original, **options) == mapped
        with pytest.raises(Rejection, match="conflict"):
            engine.reserve_legacy_intent({**original, "quantity": "3"}, **options)
        assert engine.state()["locks"]
        assert engine.state()["orders"] == []


def test_t30_legacy_risk_requires_real_estimation_horizon():
    old = {
        "snapshot_id": "r",
        "risk_version": "v1",
        "available_at": t(6),
        "expires_at": u(0),
        "volatility": "0.01",
        "covariance": "0.0001",
    }
    evidence = {
        "instrument_ids": [PERP],
        "risk_version": "v1",
        "estimator": "estimate-1",
        "sample_version": "s1",
        "estimation_window": 24,
        "effective_sample_size": 24,
        "missing_ratio": 0.0,
        "es_alpha": 0.95,
        "expected_shortfall": 0.03,
        "shrinkage_params": {},
        "estimator_config_version": "c",
        "as_of": t(5),
    }
    with pytest.raises(Rejection, match="horizon"):
        map_risk(old, evidence=evidence)
    assert map_risk(old, evidence={**evidence, "horizon": "1h"})["horizon"] == "1h"
