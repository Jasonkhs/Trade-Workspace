"""M08 模拟端独立检查。不给 M08 传入交易核心生成的余额或其他被测结果。"""

from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path

import pytest

from v5.replay import AmbiguousEvents, SimulatedVenue, barrier_path, first_difference
from v5.replay.common import PERP, SPOT, header


ROOT = Path(__file__).resolve().parents[1]
CHAPTER = json.loads((ROOT / "examples" / "chapter08.json").read_text(encoding="utf-8"))
EXPECTED = json.loads((ROOT / "acceptance" / "golden.json").read_text(encoding="utf-8"))
RUN = {"account_id": "local-A", "run_id": "venue-test"}
SCOPE = {**RUN, "environment": "offline"}


def at(seconds=13, hour=7):
    return f"2026-01-01T{hour:02d}:00:{seconds:02d}Z"


def venue(events=None, *, initial=None, **options):
    return SimulatedVenue(
        **RUN,
        initial={**CHAPTER["initial"], **(initial or {})},
        events=CHAPTER["events"] if events is None else events,
        **{**CHAPTER["execution"], **options},
    )


def request(
    *,
    client="C1",
    quantity="10",
    side="buy",
    product=PERP,
    reduce=False,
    send_at=None,
    price="50000",
    limit="50000",
    tif="gtc",
    stop=None,
):
    send = send_at or at()
    intent = {
        **header(send),
        "valid_until": at(59, int(send[11:13])),
        "order_intent_id": f"{client}-I",
        "decision_id": f"{client}-D",
        "client_order_id": client,
        "instrument_id": product,
        "quantity": quantity,
        "side": side,
        "reduce_only": reduce,
        "price_limit": limit,
        "max_slippage_bps": None,
        "created_at": send,
        "time_in_force": tif,
    }
    return {
        **SCOPE,
        "send_at": send,
        "client_order_id": client,
        "instrument_id": product,
        "intent": intent,
        "trade_plan": {
            "entry_price": price,
            "stop_price": stop or ("49000" if side == "buy" else "51000"),
            "exit_signal": "stop",
        },
    }


def reference(when=at(16), order_id="O1"):
    return {
        **SCOPE,
        "send_at": when,
        "client_order_id": "C1",
        "instrument_id": PERP,
        "order_id": order_id,
    }


def settle(book):
    assert book.cancel_order(reference()) == {"accepted": True}
    return book.advance_until(at(9, 8))


def test_t18_t19_independent_chapter08_script():
    """T18 T19 T34 核对两笔费用、撤单竞态与独立账户。"""
    simulated = venue()
    assert simulated.read_account(at(9))["contracts"] == "0"
    ack = simulated.send_order(request())
    assert ack["update"]["event_time"] == at(14)
    assert ack["fills"] == []
    first = simulated.advance_until(at(15))[0]["reports"][0]
    assert first["update"]["status"] == "partially_filled"
    assert first["protection"][0]["quantity"] == "4"
    assert Decimal(simulated.read_account(at(15))["collateral"]) == Decimal("999.8")
    second, canceled, funding = settle(simulated)
    assert second["reports"][0]["fills"][0]["quantity"] == "2"
    assert canceled["reports"][0]["update"]["filled_quantity"] == "6"
    assert canceled["reports"][0]["update"]["status"] == "canceled"
    assert Decimal(funding["bill"]["amount"]) == Decimal("-0.03")
    external = simulated.read_account(at(9, 8))
    expected = EXPECTED["chapter08"]["expected"]
    for key, expected_key in [
        ("collateral", "collateral"),
        ("cash", "spot_cash"),
        ("contracts", "held"),
    ]:
        assert Decimal(external[key]) == Decimal(expected[expected_key])
    assert external["protection"][0]["quantity"] == expected["protection"]
    assert Decimal(external["used_margin"]) == 60 and Decimal(
        external["maintenance_margin"]
    ) == Decimal("1.5")
    assert Decimal(external["available_balance"]) == Decimal("939.67")
    assert len(external["funding"]) == 1
    assert [item["fill_id"] for item in external["fills"]] == ["F1", "F2"]
    assert Decimal(simulated.cost_attribution()["totals"]["fee"]) == Decimal("0.30")
    assert simulated.cost_attribution()["totals"]["spread"] is None
    # 读取账户和回报得到副本，交接方无法反向改账。
    external["protection"].clear()
    first["fills"][0]["quantity"] = "999"
    assert simulated.read_account(at(10, 8))["protection"][0]["quantity"] == "6"
    assert simulated.read_account(at(10, 8))["fills"][0]["quantity"] == "4"


def test_t17_t33_lost_ack_query_no_duplicate(tmp_path):
    """T17 T33 受理回执丢失后按原号补查。"""
    simulated = venue(drop_ack=True, empty_queries=1)
    with pytest.raises(TimeoutError):
        simulated.send_order(request())
    path = tmp_path / "pending.json"
    simulated.checkpoint(path)
    restored = SimulatedVenue.restore(path, **RUN, manifest_id=simulated.manifest_id)
    assert restored.query_order(reference(at(14), None)) is None
    assert (
        restored.query_order(reference(at(14), None))[0]["update"]["order_id"] == "O1"
    )
    assert restored.send_order(request())["update"]["status"] == "new"
    with pytest.raises(ValueError, match="客户号"):
        restored.send_order(request(quantity="11"))
    assert restored.calls == {"send": 1, "cancel": 0, "query": 2}
    restored.advance_until(at(15))
    settle(restored)
    assert len(restored.query_order(reference(at(10, 8), None))) == 4
    assert restored.read_account(at(11, 8))["contracts"] == "6"


def test_t24_unknown_scope_rejected():
    """T24 身份或离线标记不符的请求不进入模拟账户。"""
    simulated = venue()
    for key, bad in (
        ("environment", "live"),
        ("account_id", "other"),
        ("run_id", "unknown"),
    ):
        with pytest.raises(ValueError):
            simulated.send_order({**request(), key: bad})
    for key, bad in (
        ("quantity", "-1"),
        ("quantity", "0.5"),
        ("quantity", 1),
        ("quantity", "NaN"),
        ("side", "invalid"),
        ("schema_version", "2.0"),
        ("valid_until", at()),
    ):
        malformed = request()
        malformed["intent"][key] = bad
        with pytest.raises(ValueError):
            simulated.send_order(malformed)
    assert simulated.calls["send"] == 0
    assert simulated.read_account(at())["orders"] == []


def test_t07_t24_invalid_reference_cannot_reach_venue():
    """T07 T24 有滑点边界但缺可靠的参考价，拒绝整份委托且不推进发送时钟。"""
    simulated = venue()
    for trade_plan in (
        None,
        [],
        {},
        *({"entry_price": value} for value in (None, "", "0", "-1", "NaN", 1)),
    ):
        malformed = request()
        malformed["intent"]["max_slippage_bps"] = 0
        if trade_plan is None:
            del malformed["trade_plan"]
        else:
            malformed["trade_plan"] = trade_plan
        with pytest.raises(ValueError):
            simulated.send_order(malformed)
    assert simulated.now is None and simulated.calls["send"] == 0
    assert not simulated.requests and not simulated.orders
    valid = request()
    valid["intent"]["max_slippage_bps"] = 0
    simulated.send_order(valid)
    assert (
        simulated.advance_until(at(15))[0]["reports"][0]["fills"][0]["price"] == "50000"
    )
    with pytest.raises(ValueError, match="未知回放事件"):
        venue([{"kind": "unknown", "order": 1, "at": at(16)}])


def test_m08_a5_f1_checkpoint_and_absent_order(tmp_path):
    """M08-A5 T16 T38 交易审批拒绝的真实路径另由集成测试核验。"""
    continuous = venue()
    continuous.send_order(request())
    continuous.advance_until(at(15))
    path = tmp_path / "f1.json"
    continuous.checkpoint(path)
    with pytest.raises(FileExistsError):
        continuous.checkpoint(path)
    restored = SimulatedVenue.restore(path, **RUN, manifest_id=continuous.manifest_id)
    settle(continuous)
    settle(restored)
    assert continuous.read_account(at(9, 8)) == restored.read_account(at(9, 8))
    assert continuous.requests == restored.requests
    assert continuous.timeline == restored.timeline
    with pytest.raises(ValueError, match="清单"):
        SimulatedVenue.restore(path, **RUN, manifest_id="wrong")
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["state"]["cursor"] = 2
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(ValueError, match="指纹"):
        SimulatedVenue.restore(tampered, **RUN, manifest_id=continuous.manifest_id)
    never_sent = venue()
    no_order = never_sent.advance_until(at(10, 8))
    assert [event["kind"] for event in no_order] == ["skipped"] * 3 + ["funding"]
    assert no_order[-1]["bill"] is None
    assert never_sent.calls["send"] == 0
    assert never_sent.read_account(at(10, 8))["fills"] == []


def test_t36_settlement_order_requires_proof():
    """T36 T29 同秒顺序、未知结算先后、双源冲突和重投。"""
    buy, settlement = deepcopy(CHAPTER["events"][0]), deepcopy(CHAPTER["events"][-1])
    buy["at"] = settlement["at"]
    with pytest.raises(AmbiguousEvents) as error:
        venue([settlement, buy])
    assert error.value.events == [
        {**settlement, "event_id": "E1"},
        {**buy, "event_id": "E2"},
    ]
    for seq, expected in ((0, "999.78"), (2, "999.80")):
        timed = venue([{**buy, "sequence": seq}, {**settlement, "sequence": 1}])
        timed.send_order(request())
        timed.advance_until(at(0, 8))
        assert Decimal(timed.read_account(at(0, 8))["collateral"]) == Decimal(expected)
    with pytest.raises(ValueError, match="结算"):
        venue([settlement, {**settlement, "version": "db"}])
    event = {**settlement, "event_id": "repeated"}
    assert len(venue([event, event]).events) == 1
    with pytest.raises(ValueError, match="冲突"):
        venue([event, {**event, "mark_price": "60000"}])


def test_perpetual_short_funding_and_protection_exit():
    """T19 T20 空头方向、保护触发与部分平仓。"""
    buy, settlement = deepcopy(CHAPTER["events"][0]), deepcopy(CHAPTER["events"][-1])
    risk = {"kind": "mark", "instrument_id": PERP, "price": "51200"}
    simulated = venue(
        [
            {**buy, "quantity": "6"},
            settlement,
            {**risk, "at": at(2, 8)},
            {**risk, "at": at(3, 8), "execution_price": "51250", "quantity": "2"},
            {**risk, "at": at(4, 8), "execution_price": "51250"},
        ]
    )
    simulated.send_order(request(side="sell", quantity="6"))
    simulated.advance_until(at(0, 8))
    external = simulated.read_account(at(1, 8))
    assert Decimal(external["funding"][0]["amount"]) == Decimal("0.03")
    assert external["contracts"] == "-6"
    assert external["protection"][0]["side"] == "buy"
    assert simulated.advance_until(at(2, 8))[0]["kind"] == "protection_pending"
    partial = simulated.advance_until(at(3, 8))[0]
    assert partial["fill"]["order_id"] == external["protection"][0]["order_id"]
    assert partial["protection"][0]["quantity"] == "4"
    simulated.advance_until(at(4, 8))
    final = simulated.read_account(at(5, 8))
    assert final["contracts"] == "0" and final["protection"] == []
    # 空头在 51250 平仓，损失 7.5，买回费用 0.3075。
    assert Decimal(final["collateral"]) == Decimal("991.9225")


def test_spot_cash_and_no_naked_sale():
    first, second = [
        {
            "at": at(15, hour),
            "kind": "fill",
            "price": str(price),
            "order": index,
            "quantity": "0.01",
        }
        for index, (hour, price) in enumerate(((7, 50000), (8, 50500)), 1)
    ]
    simulated = venue(
        [first, second], initial={"cash": "1000", "marks": {SPOT: "50000"}}
    )
    simulated.send_order(request(product=SPOT, quantity="0.01"))
    simulated.advance_until(at(15))
    assert Decimal(simulated.read_account(at(15))["cash"]) == Decimal("499.5")
    simulated.send_order(
        request(
            product=SPOT,
            quantity="0.01",
            side="sell",
            reduce=True,
            client="C2",
            send_at=at(13, 8),
            price="50500",
        )
    )
    simulated.advance_until(at(15, 8))
    final = simulated.read_account(at(15, 8))
    assert final["btc"] == "0" and final["protection"] == []
    assert Decimal(final["cash"]) == Decimal("1003.995")
    assert Decimal(final["collateral"]) == 1000
    naked = venue([first])
    naked.send_order(request(product=SPOT, quantity="0.01", side="sell"))
    with pytest.raises(ValueError, match="裸卖空"):
        naked.advance_until(at(15))
    assert naked.wallet["fills"] == [] and naked.cursor == 0


def quote(*, version="Q1", timestamp=None, asks=None, bids=None):
    return {
        "at": timestamp or at(10),
        "valid_until": at(0, 9),
        "kind": "quote",
        "version": version,
        "instrument_id": PERP,
        "bids": [] if bids is None else bids,
        "asks": [["50000", "5"]] if asks is None else asks,
    }


def match(index=1, when=None):
    return {"at": when or at(15), "kind": "match", "order": index}


def test_m08_a2_t07_vanished_quote_and_ambiguous_bar():
    """M08-A2 T07 到单前撤走报价及同根高低价的两种行情路径。"""
    simulated = venue(
        [quote(), quote(version="Q2", timestamp=at(14), asks=[]), match()],
        acknowledgment_ms=0,
        arrival_delay_ms=2000,
    )
    simulated.advance_until(at(10))
    simulated.send_order(request(tif="ioc"))
    report = simulated.advance_until(at(15))[-1]
    assert report["reports"][0]["update"]["status"] == "canceled"
    assert report["unfilled"] == "10"
    assert simulated.wallet["fills"] == []
    early = venue([CHAPTER["events"][0]], arrival_delay_ms=3000)
    early.send_order(request())
    with pytest.raises(ValueError, match="早于到单"):
        early.advance_until(at(15))
    assert early.wallet["fills"] == [] and early.cursor == 0
    for side, stop, target in (("buy", "49000", "51000"), ("sell", "51000", "49000")):
        path = barrier_path(
            high="52000", low="48000", stop=stop, target=target, side=side
        )
        assert (
            path["ambiguous"]
            and path["trigger"] == "stop"
            and path["trigger_price"] == stop
        )
        assert path["fill_price"] is None


def test_m08_a3_shared_quote_depth_and_checkpoint(tmp_path):
    """M08-A3 T38 两笔买单共享五张卖量，恢复后不会重新生成已消耗的深度。"""
    recorded = quote()
    simulated = venue([recorded, match(), match(2, at(18))])
    simulated.advance_until(at(10))
    simulated.send_order(request(quantity="4", tif="ioc"))
    simulated.advance_until(at(15))
    path = tmp_path / "q.json"
    simulated.checkpoint(path)
    resumed = SimulatedVenue.restore(path, **RUN, manifest_id=simulated.manifest_id)
    assert vars(resumed.book) == vars(simulated.book)
    for item in (simulated, resumed):
        item.send_order(request(quantity="4", tif="ioc", client="C2", send_at=at(16)))
        second = item.advance_until(at(18))[0]
        assert second["unfilled"] == "3"
        assert second["reports"][-1]["update"]["status"] == "canceled"
        assert [f["quantity"] for f in item.wallet["fills"]] == ["4", "1"]
        assert item.book.publish(recorded) is False
        assert item.book.remaining[PERP + "/Q1"]["asks"][0][1] == "0"
        assert item.book.quote(PERP, at(18))["asks"][0][1] == "5"
    assert recorded["asks"][0][1] == "5"
    assert vars(resumed.book) == vars(simulated.book)
    assert resumed.timeline == simulated.timeline
    assert resumed.wallet == simulated.wallet


def test_depth_costs_limits_and_failed_second_level_are_atomic():
    raw = quote(asks=[["50002", "2"], ["50010", "2"]], bids=[["50000", "4"]])
    simulated = venue([raw, match()])
    simulated.advance_until(at(10))
    simulated.send_order(request(quantity="4", limit=None, tif="fok", price="49999"))
    simulated.advance_until(at(15))
    values = simulated.cost_attribution()["totals"]
    assert Decimal(values["slippage"]) == Decimal("0.016")
    assert Decimal(values["spread"]) == Decimal("0.004")
    assert Decimal(values["delay"]) == Decimal("0.008")
    assert Decimal(values["execution_difference"]) == Decimal("0.028")
    for tif, filled in (("ioc", "2"), ("gtc", "2"), ("fok", "0")):
        limited = venue([raw, match()])
        limited.advance_until(at(10))
        limited.send_order(request(quantity="4", limit="50002", tif=tif))
        limited.advance_until(at(15))
        assert limited.wallet["contracts"] == filled
    partial_failure = venue([raw, match()], initial={"collateral": "30"})
    partial_failure.advance_until(at(10))
    partial_failure.send_order(request(quantity="4", limit=None))
    with pytest.raises(ValueError, match="保证金不足"):
        partial_failure.advance_until(at(15))
    assert (
        partial_failure.wallet["contracts"] == "0"
        and partial_failure.wallet["fills"] == []
    )
    assert partial_failure.book.remaining[PERP + "/Q1"]["asks"] == raw["asks"]
    assert partial_failure.orders["C1"]["filled"] == "0"


def test_m08_a4_t08_fee_delay_capacity_funding_and_wrong_fill():
    """M08-A4 T08 T09 同一委托分别改变费用、延迟、深度和资金费。"""

    def run(fee="0.001", delay=1000, depth="5", rate="0.0001"):
        settlement = {**CHAPTER["events"][-1], "funding_rate": rate, "at": at(0, 9)}
        events = [
            quote(asks=[["50000", depth]]),
            quote(version="Q2", timestamp=at(10, 8), asks=[["50010", depth]]),
            match(when=at(15, 8) if delay > 1000 else at(15)),
            settlement,
        ]
        result = venue(events, initial={"fee_rate": fee}, arrival_delay_ms=delay)
        result.advance_until(at(10))
        result.send_order(request(quantity="4", limit=None, tif="ioc"))
        result.advance_until(at(0, 9))
        return result

    normal = run()
    double = run(fee="0.002")
    delayed = run(delay=3_601_000)
    thin = run(depth="2")
    higher = run(rate="0.0003")
    assert Decimal(double.cost_attribution()["totals"]["fee"]) == 2 * Decimal(
        normal.cost_attribution()["totals"]["fee"]
    )
    assert delayed.wallet["fills"][0]["price"] == "50010"
    assert Decimal(
        delayed.cost_attribution()["totals"]["execution_difference"]
    ) == Decimal("0.04")
    assert thin.wallet["contracts"] == "2"
    assert Decimal(higher.wallet["funding"][0]["amount"]) == Decimal("-0.06")
    invalid = deepcopy(normal.wallet["fills"])
    invalid[0]["quantity"] = "3"
    diff = first_difference(normal.wallet["fills"], invalid)
    assert (
        diff["index"] == 0
        and diff["before"]["quantity"] == "4"
        and diff["after"]["quantity"] == "3"
    )
    assert first_difference([1, 2], [1])["previous"] == 1
    assert first_difference([1, 2], [1, 2]) is None
