"""使用假 HTTP 会话验证模拟盘行情读取与下单；测试不会连接 OKX。"""

import base64
import hashlib
import hmac
import json
import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from execution.demo_runner import HOUR_MS, _confirmed_bars
from execution.okx_client import OKXAPIError, OKXClient
from execution.order_manager import OrderManager
from storage.database import Store


INSTRUMENT = "BTC-USDT-SWAP"
REQUEST_TIME = "2026-01-01T00:00:00.000Z"


class FakeResponse:
    def __init__(self, payload):
        self.status_code = 200
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    """只允许显式列出的请求，防止测试意外访问网络。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected HTTP request: {method} {url}")
        return FakeResponse(self.responses.pop(0))


def make_demo_client(monkeypatch, responses):
    """返回使用假会话和固定凭据的 Demo 客户端及会话。"""
    monkeypatch.setattr("execution.okx_client.load_dotenv", lambda *args, **kwargs: None)
    session = FakeSession(responses)
    monkeypatch.setattr("execution.okx_client.requests.Session", lambda: session)
    client = OKXClient(
        api_key="test-demo-key", api_secret="test-demo-secret",
        passphrase="test-demo-passphrase", demo=True,
        base_url="https://www.okx.com",
    )
    monkeypatch.setattr(client, "_timestamp", lambda: REQUEST_TIME)
    return client, session


def test_demo_reads_only_confirmed_hourly_candles(monkeypatch):
    now_ms = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 300_000
    current_open = now_ms // HOUR_MS * HOUR_MS
    candles = []
    for offset in (2, 1):
        candles.append([str(current_open - offset * HOUR_MS), "100", "102",
                        "99", "101", "10", "0", "0", "1"])
    candles.append([str(current_open), "101", "103", "100", "102", "1",
                    "0", "0", "0"])
    client, session = make_demo_client(
        monkeypatch, [{"code": "0", "data": list(reversed(candles))}],
    )

    bars = _confirmed_bars(client.candles(INSTRUMENT, bar="1H", limit=3),
                           now_ms, min_rows=2)

    assert bars["ts"].tolist() == [current_open - 2 * HOUR_MS,
                                  current_open - HOUR_MS]
    method, url, options = session.calls[0]
    assert method == "GET"
    assert urlsplit(url).path == "/api/v5/market/candles"
    assert parse_qs(urlsplit(url).query) == {
        "instId": [INSTRUMENT], "bar": ["1H"], "limit": ["3"],
    }
    assert options["headers"]["x-simulated-trading"] == "1"
    assert session.responses == []


def test_demo_book_reader_uses_public_get(monkeypatch):
    client, session = make_demo_client(
        monkeypatch, [{"code": "0", "data": [{"bids": [], "asks": [], "ts": "1"}]}],
    )

    assert len(client.books(INSTRUMENT, depth=5)) == 1
    method, url, options = session.calls[0]
    assert method == "GET"
    assert urlsplit(url).path == "/api/v5/market/books"
    assert parse_qs(urlsplit(url).query) == {"instId": [INSTRUMENT], "sz": ["5"]}
    assert options["headers"]["x-simulated-trading"] == "1"
    with pytest.raises(ValueError):
        client.books(INSTRUMENT, depth=0)
    assert len(session.calls) == 1


def test_demo_fee_reader_uses_private_get(monkeypatch):
    client, session = make_demo_client(
        monkeypatch, [{"code": "0", "data": [{"feeGroup": [], "ts": "1"}]}],
    )

    assert len(client.trade_fee("BTC-USDT")) == 1
    method, url, options = session.calls[0]
    assert method == "GET"
    assert urlsplit(url).path == "/api/v5/account/trade-fee"
    assert parse_qs(urlsplit(url).query) == {
        "instType": ["SWAP"], "instFamily": ["BTC-USDT"],
    }
    assert options["headers"]["x-simulated-trading"] == "1"
    assert "OK-ACCESS-SIGN" in options["headers"]


def test_demo_order_is_signed_and_persisted(monkeypatch, tmp_path):
    client, session = make_demo_client(monkeypatch, [{
        "code": "0", "data": [{"sCode": "0", "clOrdId": "demo-test-1",
                               "ordId": "order-1", "state": "live"}],
    }])
    store = Store(str(tmp_path / "demo-orders.db"))
    manager = OrderManager(client, store=store)
    order = {
        "instId": INSTRUMENT, "tdMode": "isolated", "side": "buy",
        "ordType": "market", "sz": "0.01", "clOrdId": "demo-test-1",
    }

    result = manager.submit_order_idempotent(order)

    assert result["ordId"] == "order-1"
    assert store.load_snapshot()["orders"]["demo-test-1"]["state"] == "submitted"
    assert len(session.calls) == 1
    method, url, options = session.calls[0]
    assert (method, urlsplit(url).path) == ("POST", "/api/v5/trade/order")
    assert json.loads(options["data"]) == order
    headers = options["headers"]
    assert headers["x-simulated-trading"] == "1"
    assert headers["OK-ACCESS-KEY"] == "test-demo-key"
    expected_signature = base64.b64encode(hmac.new(
        b"test-demo-secret",
        (REQUEST_TIME + "POST/api/v5/trade/order" + options["data"]).encode(),
        hashlib.sha256,
    ).digest()).decode()
    assert headers["OK-ACCESS-SIGN"] == expected_signature
    assert session.responses == []


def test_demo_order_api_error_blocks_new_entries(monkeypatch, tmp_path):
    client, session = make_demo_client(monkeypatch, [{
        "code": "50101", "msg": "simulated account error", "data": [],
    }])
    store = Store(str(tmp_path / "rejected-order.db"))
    manager = OrderManager(client, store=store)
    order = {"instId": INSTRUMENT, "side": "buy", "sz": "0.01",
             "clOrdId": "demo-test-error"}

    with pytest.raises(OKXAPIError, match="50101"):
        manager.submit_order_idempotent(order)

    assert len(session.calls) == 1
    assert store.load_snapshot()["orders"]["demo-test-error"]["state"] == "submitting"
    assert OrderManager(client, store=store).unknown_orders
    assert store.entry_latch()["active"]
    assert session.responses == []
