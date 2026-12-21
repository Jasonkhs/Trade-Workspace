"""M07 以独立手算、模拟外部明细及事务故障核验真实账本。"""

from decimal import Decimal
import sqlite3

import pytest

from v5.trading import PERP, SPOT, Rejection, select_funding

from trade_cases.support import (
    account,
    complete,
    fill,
    funding,
    protection,
    t,
    trading,
    u,
    venue,
)


def test_m07_a1_t18_t34_two_fills_cash_and_collateral(tmp_path):
    """T18、T34 只按逐笔量入账。累计和撤单不增加本金。"""
    partner = venue(initial={"cash": "120"})
    with trading(tmp_path, cash="120") as engine:
        first = fill()
        second = fill("F2", qty="2", fee="0.10", at=t(17), sequence=3)
        assert engine.apply_event(first)["cursor"] == 1
        assert Decimal(engine.state()["collateral"]) == Decimal("999.80")
        assert engine.apply_event(second)["cursor"] == 2
        assert Decimal(engine.state()["collateral"]) == Decimal("999.70")
        assert engine.apply_event(second)["entries"] == []
        event, bill = funding()
        assert engine.settle(event, bill, source="scenario")["cursor"] == 3
        state = engine.state()
        assert state["cash"] == "120"
        assert state["contracts"] == "6"
        assert state["collateral"] == "999.67"
        assert state["fees"] == {"USDT": "0.3", "BTC": "0"}
        assert state["funding"] == "-0.03"
        assert [
            (row["event_type"], row["source_id"], row["amount"])
            for row in state["entries"]
        ] == [
            ("fill", "F1", "4"),
            ("fee", "F1", "-0.2"),
            ("fill", "F2", "2"),
            ("fee", "F2", "-0.1"),
            ("funding", "B1", "-0.03"),
        ]
        assert len({item["idempotency_key"] for item in state["entries"]}) == 5
        assert partner.calls["send"] == 0


@pytest.mark.parametrize(
    "contracts,side,amount,ending",
    [
        ("6", "sell", "-0.03", "999.97"),
        ("-6", "buy", "0.03", "1000.03"),
        ("0", None, "0", "1000"),
    ],
)
def test_m07_a2_t19_t29_funding_sign_and_single_source(
    tmp_path, contracts, side, amount, ending
):
    """T19、T29 正费率多头支付、空头收入，空仓无现金流；重复账单只保留一次。"""
    stops = (
        [protection(side=side, trigger="49000" if side == "sell" else "51000")]
        if side
        else []
    )
    with trading(
        tmp_path,
        contracts=contracts,
        perp_entry="50000" if side else "0",
        protection=stops,
    ) as engine:
        event, bill = funding(amount=amount)
        source, selected = select_funding(database=[event], scenario=[])
        assert selected == [event] and source == "database"
        with pytest.raises(Rejection, match="funding.source_conflict"):
            select_funding(database=[event], scenario=[event])
        assert engine.state()["entries"] == []
        first = engine.settle(event, bill, source=source)
        same = engine.settle(event, bill, source=source)
        assert first["status"] == "applied" and same["status"] == "duplicate"
        assert engine.state()["collateral"] == ending
        assert len(engine.state()["entries"]) == 1
        assert engine.state()["funding_differences"] == []
        with pytest.raises(Rejection, match="source_conflict"):
            engine.settle(event, bill, source="scenario")
        assert engine.state()["collateral"] == ending


def test_m07_a3_t17_t22_t38_crash_during_projection_and_after_commit(tmp_path):
    """T17、T22、T38 在分录写入以后余额更新以前强制事务失败，另模拟成功应答丢失。"""
    with trading(tmp_path) as engine:
        db = engine.ledger.db
        db.execute("""
            CREATE TEMP TRIGGER block_after_entry BEFORE UPDATE ON settings
            WHEN NEW.name = 'balances' BEGIN SELECT RAISE(ABORT, 'test: full'); END
        """)
        with pytest.raises(sqlite3.Error, match="full"):
            engine.apply_event(fill())
        state = engine.state()
        assert (
            state["cursor"],
            state["entries"],
            state["fills"],
            state["collateral"],
        ) == (0, [], [], "1000")
    with trading(tmp_path) as engine:
        engine.apply_event(fill())
    with trading(tmp_path) as engine:
        assert engine.apply_event(fill())["status"] == "duplicate"
        actual = engine.state()
    with trading(tmp_path / "control") as engine:
        engine.apply_event(fill())
        assert actual == engine.state()


def test_m07_a4_t20_t36_pending_mismatch_and_missing_detail(tmp_path, monkeypatch):
    """T20、T36 不完整截面不发布已核实账户，完整但漏一笔时明确定位差异。"""
    with trading(tmp_path) as engine:
        partner = venue()
        complete(engine, tmp_path, partner)
        observed = partner.read_account(u(9))
        for fault in (
            {"complete": False},
            {"cursor": "page2"},
            {"watermark_after": 99},
        ):
            check = engine.reconcile(u(9), {**observed, **fault})
            assert check["status"] == "pending"
            assert check["account"] is None
        check = engine.reconcile(u(9), observed)
        assert check["status"] == "matched"
        assert check["account"]["available_balance"] == "939.67"
        assert check["account"]["drawdown"] == "0.00033"
        # 模拟读取本地逐笔明细时遗失 F2。物化余额、累计回报和保护仍然是 6 张。
        read = engine.ledger.fact_rows

        def without_second(kind=None):
            return [row for row in read(kind) if row["content"].get("fill_id") != "F2"]

        monkeypatch.setattr(engine.ledger, "fact_rows", without_second)
        result = engine.reconcile(u(9), observed)
        assert result["status"] == "mismatch"
        assert any(
            d.get("identity") == [PERP, "O1", "F2"] and d["local"] is None
            for d in result["differences"]
        )
        assert engine.state()["collateral"] == "999.67"


def test_m07_a4_t19_wrong_sign_is_six_cents(tmp_path):
    with trading(
        tmp_path, contracts="6", perp_entry="50000", protection=[protection()]
    ) as engine:
        event, bill = funding(amount="0.03")
        engine.settle(event, bill, source="scenario")
        actual = account(
            u(9),
            contracts="6",
            perp_entry="50000",
            collateral="1000.03",
            available_balance="940.03",
            used_margin="60",
            maintenance_margin="1.5",
            protection=[protection()],
            funding=[bill],
        )
        result = engine.reconcile(u(9), actual)
        assert result["status"] == "mismatch"
        assert result["differences"][0] == {
            "field": "funding.B1",
            "expected": "-0.03",
            "actual": "0.03",
            "delta": "0.06",
        }
        assert engine.state()["locks"]


def test_m07_a4_t36_same_time_unknown_order(tmp_path):
    with trading(tmp_path) as engine:
        engine.apply_event(fill(qty="6", fee="0.30"))
        event, bill = funding(at=t(15))
        result = engine.settle(event, bill, source="scenario")
        assert result["status"] == "pending"
        assert engine.state()["funding"] == "0"
        check = engine.reconcile(u(9), account(u(9)))
        assert check["status"] == "pending"
        assert check["differences"] == [{"field": "funding.ambiguous_order"}]
        assert any(row["kind"] == "pending_bill" for row in engine.audit())


def test_m07_a5_t16_t27_three_assets_and_reproducible_replay(tmp_path):
    """T16、T27 现货买卖的基础币手续费单独入账，错误单位不入账。"""
    buy = fill(instrument=SPOT, qty="0.02", fee="0.00002", asset="BTC")
    sell = fill(
        "F2",
        at=t(18),
        order="O2",
        side="sell",
        qty="0.01",
        price="51000",
        fee="0.00001",
        asset="BTC",
        instrument=SPOT,
    )
    states = []
    for root in (tmp_path, tmp_path / "duplicate"):
        with trading(root, cash="2000") as engine:
            engine.apply_event(buy, unit="BTC")
            engine.apply_event(sell, unit="BTC")
            state = engine.state()
            assert (state["cash"], state["btc"], state["fees"]["BTC"]) == (
                "1510",
                "0.00997",
                "0.00003",
            )
            assert state["collateral"] == "1000"
            assert state["realized_pnl"] == "10"
            assert len(state["entries"]) == 6
            states.append(state)
            for invalid in (
                {**sell, "fee_asset": "USD"},
                {**sell, "quantity": 0.01},
                {**sell, "schema_version": "2.0"},
                {**sell, "unit": "contract"},
            ):
                with pytest.raises(Rejection):
                    engine.apply_event(invalid)
            with pytest.raises(Rejection):
                engine.apply_event(sell, unit="contract")
            assert engine.state()["entries"] == state["entries"]
            assert engine.state()["btc"] == state["btc"]
            assert engine.state()["locks"]
    assert states[0] == states[1]


def test_t38_late_fill_preserves_order_and_realized_pnl(tmp_path):
    first = fill()
    closing = fill(
        "F2", at=t(19), order="O2", qty="2", side="sell", price="50500", fee="0.101"
    )
    results = []
    for idx, events in enumerate(((first, closing), (closing, first))):
        with trading(tmp_path / str(idx)) as engine:
            for event in events:
                engine.apply_event(event)
            state = engine.state()
            assert state["contracts"] == "2"
            assert state["realized_pnl"] == "1"
            assert state["collateral"] == "1000.699"
            results.append(state["entries"])
    assert results[0] == results[1]


def test_t19_funding_replay_uses_settlement_position(tmp_path):
    with trading(tmp_path) as engine:
        engine.apply_event(fill(qty="6", fee="0.30"))
        engine.apply_event(
            fill("F2", at=u(3), order="O2", side="sell", qty="6", fee="0.30")
        )
        engine.settle(*funding(), source="scenario")
        assert engine.state()["contracts"] == "0"
        assert engine.state()["collateral"] == "999.37"
        assert engine.state()["funding_differences"] == []


def test_t38_transfer_never_counts_as_profit_or_drawdown(tmp_path):
    with trading(tmp_path) as engine:
        first = engine.reconcile(t(9), account())
        assert first["account"]["peak_equity"] == "1000"
        transfer = {
            "transfer_id": "X1",
            "asset": "USDT",
            "wallet": "collateral",
            "amount": "-100",
            "event_time": t(11),
            "reference": "source-X1",
        }
        engine.apply_event(transfer, kind="transfer")
        result = engine.reconcile(
            t(15),
            account(
                t(15), collateral="900", available_balance="900", transfers=[transfer]
            ),
        )
        assert result["account"]["drawdown"] == "0"
        assert result["account"]["peak_equity"] == "1000"
        assert result["account"]["equity"] == "900"
        assert engine.state()["entries"][0]["decision_id"] is None
