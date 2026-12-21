"""验证 Demo 开仓只使用仓位审批参数，成交后必须能回查保护止损。"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from requests import HTTPError, Response

from execution import demo_pme_orders
from execution.demo_pme_orders import (
    DemoEntryUncertain,
    entry_client_order_id,
    submit_approved_entry,
)
from execution.okx_client import OKXAPIError, OKXClient
from position_engine.pme.contracts import (
    OrderIntent,
    Product,
    RiskDecision,
    Side,
    Verdict,
)


NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
STOP = Decimal("90")
TICK = Decimal("0.1")


@pytest.fixture
def approved_order(monkeypatch):
    monkeypatch.setattr(demo_pme_orders, "READ_RETRY_DELAYS", (0, 0))
    intent = OrderIntent(
        decision_id="D1",
        order_intent_id="I1",
        product=Product.PERP,
        side=Side.BUY,
        quantity=Decimal("2.5"),
        limit_price=Decimal("100.1"),
        reduce_only=False,
        created_at=NOW,
        expires_at=NOW + timedelta(seconds=20),
    )
    verdict = RiskDecision(
        verdict=Verdict.ALLOW,
        reasons=(),
        decision_id=intent.decision_id,
        order_intent_id=intent.order_intent_id,
        order_digest=intent.digest,
        snapshot_fingerprint="snapshot",
        config_version="config",
        rule_versions=("v1",),
        approved_at=NOW,
        expires_at=NOW + timedelta(seconds=15),
    )
    return intent, verdict


class FakeDemo:
    demo = True

    def __init__(
        self, *, fill="2.5", state="filled", stop_state="live", network_error=False
    ):
        self.fill = fill
        self.state = state
        self.stop_state = stop_state
        self.network_error = network_error
        self.requests = []
        self.entry = None
        self.stop = None
        self.position = fill
        self.close_count = 0

    def _request(self, method, path, **options):
        self.requests.append((method, path, options))
        if method == "GET":
            assert path == "/api/v5/trade/order-algo"
            assert options["params"] == {"algoClOrdId": self.stop["algoClOrdId"]}
            return [self.stop]
        assert path == "/api/v5/trade/order"
        body = options["body"]
        self.entry = {
            **body,
            "ordId": "order-id",
            "accFillSz": self.fill,
            "state": self.state,
            "avgPx": "100",
        }
        attached = body["attachAlgoOrds"][0]
        self.stop = {
            **attached,
            "algoClOrdId": attached["attachAlgoClOrdId"],
            "algoId": "stop-id",
            "instId": body["instId"],
            "tdMode": "isolated",
            "posSide": "net",
            "reduceOnly": "true",
            "side": "sell",
            "sz": self.fill,
            "state": self.stop_state,
        }
        if self.network_error:
            raise TimeoutError("fake lost response")
        return [{"ordId": "order-id", "clOrdId": body["clOrdId"], "sCode": "0"}]

    def order(self, instrument, *, cl_ord_id):
        if self.entry is None:
            return []
        assert instrument == self.entry["instId"]
        assert cl_ord_id == self.entry["clOrdId"]
        return [self.entry]

    def positions(self, instrument_type):
        assert instrument_type == "SWAP"
        return [
            {
                "instId": "BTC-USDT-SWAP",
                "mgnMode": "isolated",
                "posSide": "net",
                "pos": self.position,
            }
        ]

    def pending_orders(self, instrument_type):
        assert instrument_type == "SWAP"
        return []

    def close_position(self, instrument, **options):
        assert instrument == "BTC-USDT-SWAP"
        assert options == {"mgn_mode": "isolated", "pos_side": "net"}
        self.close_count += 1
        self.position = "0"


def test_approved_order_binds_price_size_expiry_and_stop(approved_order):
    intent, verdict = approved_order
    client = FakeDemo()
    result = submit_approved_entry(client, intent, verdict, STOP, NOW, tick_size=TICK)
    method, path, request = client.requests[0]
    assert (method, path, request["private"]) == ("POST", "/api/v5/trade/order", True)
    assert request["exp_time"] == int(verdict.expires_at.timestamp() * 1000)
    body = request["body"]
    assert body["ordType"] == "fok"
    assert body["px"] == "100.1"
    assert body["sz"] == "2.5"
    assert body["clOrdId"] == entry_client_order_id(intent)
    assert body["clOrdId"].isalnum() and len(body["clOrdId"]) <= 32
    (stop,) = body["attachAlgoOrds"]
    assert len(stop["attachAlgoClOrdId"]) <= 32
    assert stop["slTriggerPxType"] == "mark"
    assert stop["slTriggerPx"] == "90"
    assert stop["slOrdPx"] == "-1"
    assert result["status"] == "filled"
    assert result["algo_id"] == "stop-id"


def test_demo_fok_zero_fill_cancels_without_requesting_stop(approved_order):
    client = FakeDemo(fill="0", state="canceled")
    result = submit_approved_entry(client, *approved_order, STOP, NOW, tick_size=TICK)
    assert result["status"] == "canceled"
    assert len(client.requests) == 1


@pytest.mark.parametrize(
    "change",
    ("live", "expired", "modified_quantity", "bad_stop", "reject"),
)
def test_unauthorized_orders_do_not_reach_exchange(approved_order, change):
    client = FakeDemo()
    intent, verdict = approved_order
    now, stop = NOW, STOP
    if change == "live":
        client.demo = False
    if change == "expired":
        now = verdict.expires_at
    if change == "modified_quantity":
        intent = replace(intent, quantity=Decimal("4"))
    if change == "bad_stop":
        stop = Decimal("90.01")
    if change == "reject":
        verdict = replace(verdict, verdict=Verdict.REJECT)
    with pytest.raises(ValueError):
        submit_approved_entry(client, intent, verdict, stop, now, tick_size=TICK)
    assert client.requests == []


def test_timeout_recovers_by_id_and_retry_does_not_resubmit(approved_order):
    client = FakeDemo(network_error=True)
    first = submit_approved_entry(client, *approved_order, STOP, NOW, tick_size=TICK)
    second = submit_approved_entry(client, *approved_order, STOP, NOW, tick_size=TICK)
    assert first == second
    assert [method for method, _, _ in client.requests].count("POST") == 1


@pytest.mark.parametrize(
    "fake_entry",
    ({"stop_state": "order_failed"}, {"fill": "1", "state": "canceled"}),
)
def test_unprotected_fill_triggers_verified_flatten_and_halt(
    approved_order, fake_entry
):
    client = FakeDemo(**fake_entry)
    with pytest.raises(DemoEntryUncertain, match="已核实仓位为空"):
        submit_approved_entry(client, *approved_order, STOP, NOW, tick_size=TICK)
    assert client.close_count == 1


def test_unknown_submission_leaves_no_unverified_close(approved_order, monkeypatch):
    client = FakeDemo(network_error=True)
    monkeypatch.setattr(client, "order", lambda *args, **kwargs: [])
    with pytest.raises(DemoEntryUncertain) as err:
        submit_approved_entry(client, *approved_order, STOP, NOW, tick_size=TICK)
    assert err.value.client_order_id == entry_client_order_id(approved_order[0])
    assert client.close_count == 0
    assert len(client.requests) == 1


def test_server_expiry_uses_header_only_on_signed_demo_order(monkeypatch):
    monkeypatch.setattr(
        "execution.okx_client.load_dotenv", lambda *args, **kwargs: None
    )

    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"code": "0", "data": []}

    client = OKXClient(
        "key", "secret", "passphrase", demo=True, base_url="https://www.okx.com"
    )
    requests = []

    def record(*args, **kwargs):
        requests.append(kwargs)
        return Response()

    monkeypatch.setattr(client.session, "request", record)
    client._request("POST", "/api/v5/trade/order", body={}, private=True, exp_time=1000)
    assert requests[0]["headers"]["expTime"] == "1000"
    assert requests[0]["headers"]["x-simulated-trading"] == "1"
    assert requests[0]["data"] == "{}"
    with pytest.raises(ValueError):
        client._request("GET", "/api/v5/trade/order", private=True, exp_time=1000)


@pytest.mark.parametrize(
    "outcome", ("success-envelope", "failed-envelope", "HTTP-error")
)
def test_definitive_reject_without_order_id(approved_order, monkeypatch, outcome):
    client = FakeDemo()
    client_order_id = entry_client_order_id(approved_order[0])

    def refused(method, path, **options):
        assert method == "POST"
        if outcome == "HTTP-error":
            response = Response()
            response.status_code = 400
            monkeypatch.setattr(response, "json", lambda: {"code": "51000", "data": []})
            raise HTTPError(response=response)
        if outcome == "failed-envelope":
            raise OKXAPIError("50036", "expired", {"code": "50036", "data": []})
        return [{"sCode": "51008_1000", "ordId": "", "clOrdId": client_order_id}]

    monkeypatch.setattr(client, "_request", refused)
    result = submit_approved_entry(client, *approved_order, STOP, NOW, tick_size=TICK)
    assert result["status"] == "rejected"
    assert result["cl_ord_id"] == client_order_id


@pytest.mark.parametrize(
    ("order_code", "order_id", "wrong_clord_id"),
    (
        ("51016", "", False),
        ("50004", "", False),
        ("unknown", "", False),
        ("51008", "unexpected-ord-id", False),
        ("51008", "", True),
    ),
)
def test_ambiguous_order_error_still_halts(
    approved_order, monkeypatch, order_code, order_id, wrong_clord_id
):
    client = FakeDemo()
    client_order_id = entry_client_order_id(approved_order[0])
    monkeypatch.setattr(
        client,
        "_request",
        lambda *args, **kwargs: [
            {
                "sCode": order_code,
                "ordId": order_id,
                "clOrdId": "unrelated-order" if wrong_clord_id else client_order_id,
            }
        ],
    )
    with pytest.raises(DemoEntryUncertain):
        submit_approved_entry(client, *approved_order, STOP, NOW, tick_size=TICK)


def test_okx_order_not_found_means_new_intent_can_be_submitted(
    approved_order, monkeypatch
):
    client = FakeDemo()
    read_order = client.order

    def order(*args, **kwargs):
        if client.entry is None:
            raise OKXAPIError("51603", "Order does not exist")
        return read_order(*args, **kwargs)

    monkeypatch.setattr(client, "order", order)
    result = submit_approved_entry(client, *approved_order, STOP, NOW, tick_size=TICK)
    assert result["status"] == "filled"
    assert [method for method, _, _ in client.requests].count("POST") == 1
