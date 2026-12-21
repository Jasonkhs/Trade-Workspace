"""V4.2 实时 Demo 看板测试：客户端、适配器、路由全部使用假对象。"""

import io
import json
from pathlib import Path
import sys
import time
import types
from threading import Lock
from types import SimpleNamespace

import pytest
import requests

from dashboard import demo_monitor


def _prepared(
    method: str = "GET",
    url: str = "https://www.okx.com/api/v5/account/config",
    headers=None,
):
    if headers is None:
        headers = {"x-simulated-trading": "1"}
    return requests.Request(method, url, headers=headers).prepare()


class _FakeSocket:
    """足够驱动 BaseHTTPRequestHandler 的内存套接字。"""

    def __init__(self, raw: bytes) -> None:
        self._reader = io.BytesIO(raw)
        self.output = bytearray()

    def makefile(self, mode, *args, **kwargs):
        return self._reader

    def sendall(self, data: bytes) -> None:
        self.output.extend(data)


def _handle(server, path: str, host: str = "127.0.0.1:8767", headers=()):
    lines = [f"GET {path} HTTP/1.1", f"Host: {host}"]
    lines += [f"{name}: {value}" for name, value in headers]
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    sock = _FakeSocket(raw)
    demo_monitor.Handler(sock, ("127.0.0.1", 10000), server)
    response = bytes(sock.output)
    head, _, body = response.partition(b"\r\n\r\n")
    status_line, *header_lines = head.split(b"\r\n")
    status = int(status_line.split(b" ")[1])
    parsed: dict[str, str] = {}
    for line in header_lines:
        name, _, value = line.decode("latin-1").partition(":")
        parsed[name.strip().lower()] = value.strip()
    return status, parsed, body


def _server(client=None):
    return SimpleNamespace(
        server_port=8767,
        lock=Lock(),
        cache={},
        client=client if client is not None else object(),
        db=Path("orders.sqlite3"),
        profile="test-profile",
    )


class _FakeSession:
    def __init__(self) -> None:
        self.mounts: list[tuple[str, object]] = []

    def mount(self, prefix: str, adapter) -> None:
        self.mounts.append((prefix, adapter))


class _FakeSDKClient:
    demo = True
    base_url = "https://www.okx.com"
    timeout = 15
    seen_env: list[Path] = []

    def __init__(self) -> None:
        self.session = _FakeSession()

    @classmethod
    def from_demo_env(cls, path):
        cls.seen_env.append(Path(path))
        return cls()


def test_default_paths_and_port():
    assert demo_monitor.DEFAULT_PORT == 8767
    assert demo_monitor.CACHE_SECONDS <= 15
    assert demo_monitor.DEMO_ENV == demo_monitor.ROOT.parent / "okx_v3" / ".env.demo"
    assert demo_monitor.DEMO_DB == (
        demo_monitor.ROOT.parent
        / "okx_V4"
        / "storage"
        / "okx_demo_auto_20261212"
        / "orders.sqlite3"
    )
    assert demo_monitor.SDK_PATH == (
        demo_monitor.ROOT.parent / "okx_V4" / "execution" / "okx_client.py"
    )


def test_load_client_uses_adjacent_sdk_and_demo_env(monkeypatch):
    _FakeSDKClient.seen_env = []
    seen_sdk: list[Path] = []

    def fake_loader(path):
        seen_sdk.append(Path(path))
        return _FakeSDKClient

    monkeypatch.setattr(demo_monitor, "_load_sdk_class", fake_loader)

    client = demo_monitor.load_client()

    assert seen_sdk == [demo_monitor.SDK_PATH]
    assert _FakeSDKClient.seen_env == [demo_monitor.DEMO_ENV]
    assert isinstance(client, demo_monitor.RestrictedDemoClient)
    assert client.demo is True
    mounted = client._client.session.mounts
    assert {prefix for prefix, _ in mounted} == {"http://", "https://"}
    assert all(isinstance(a, demo_monitor._ReadOnlyHTTPAdapter) for _, a in mounted)
    assert client._client.timeout == 6


def test_load_client_rejects_non_demo(monkeypatch):
    class NonDemo(_FakeSDKClient):
        demo = False

    monkeypatch.setattr(demo_monitor, "_load_sdk_class", lambda path: NonDemo)

    with pytest.raises(RuntimeError, match="Demo"):
        demo_monitor.load_client()


def test_load_client_rejects_non_www_host(monkeypatch):
    class OtherHost(_FakeSDKClient):
        base_url = "https://aws.okx.com"

    monkeypatch.setattr(demo_monitor, "_load_sdk_class", lambda path: OtherHost)

    with pytest.raises(RuntimeError, match="www.okx.com"):
        demo_monitor.load_client()


def test_adapter_allows_whitelisted_get(monkeypatch):
    marker = SimpleNamespace(status_code=200)
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter, "send", lambda self, request, **kwargs: marker
    )

    assert demo_monitor._ReadOnlyHTTPAdapter().send(_prepared()) is marker


@pytest.mark.parametrize(
    "request_obj",
    [
        _prepared(method="POST"),
        _prepared(url="http://www.okx.com/api/v5/account/config"),
        _prepared(url="https://api.okx.com/api/v5/account/config"),
        _prepared(url="https://www.okx.com:8443/api/v5/account/config"),
        _prepared(url="https://www.okx.com/api/v5/trade/order"),
        _prepared(headers={}),
        _prepared(headers={"x-simulated-trading": "0"}),
    ],
)
def test_adapter_rejects_method_host_endpoint_and_header(request_obj):
    adapter = demo_monitor._ReadOnlyHTTPAdapter()

    with pytest.raises(demo_monitor.DemoMonitorBlocked):
        adapter.send(request_obj)


def test_adapter_rejects_redirect(monkeypatch):
    class _Redirect:
        status_code = 302

        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    response = _Redirect()
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter, "send", lambda self, request, **kwargs: response
    )

    with pytest.raises(demo_monitor.DemoMonitorBlocked, match="redirect"):
        demo_monitor._ReadOnlyHTTPAdapter().send(_prepared())

    assert response.closed


class _RawClient:
    demo = True

    def __init__(self) -> None:
        self.calls: list = []

    def positions(self, *args, **kwargs):
        self.calls.append(("positions", args, kwargs))
        return ["position"]

    def instruments(self, *args, **kwargs):
        self.calls.append(("instruments", args, kwargs))
        return ["instrument"]

    def trade_fee(self, *args, **kwargs):
        self.calls.append(("trade_fee", args, kwargs))
        return ["fee"]

    def pending_algo_orders(self, *args, **kwargs):
        self.calls.append(("pending_algo_orders", args, kwargs))
        return ["algo"]

    def mark_price(self, *args, **kwargs):
        self.calls.append(("mark_price", args, kwargs))
        return ["mark"]

    def candles(self, *args, **kwargs):
        self.calls.append(("candles", args, kwargs))
        return ["candle"]

    def _request(self, method, path, **kwargs):
        self.calls.append(("_request", method, path, kwargs))
        return {"path": path, "method": method, "kwargs": kwargs}

    def place_order(self, **kwargs):
        raise AssertionError("trading must never be reachable")


def test_restricted_client_exposes_only_snapshot_surface():
    client = demo_monitor.RestrictedDemoClient(_RawClient())

    for name in (
        "positions",
        "instruments",
        "trade_fee",
        "pending_algo_orders",
        "mark_price",
        "candles",
        "_request",
    ):
        assert callable(getattr(client, name))
    assert client.demo is True
    assert not hasattr(client, "place_order")
    assert not hasattr(client, "cancel_order")
    assert not hasattr(client, "session")
    assert not hasattr(client, "base_url")


def test_restricted_client_delegates_snapshot_methods():
    raw = _RawClient()
    client = demo_monitor.RestrictedDemoClient(raw)

    assert client.positions() == ["position"]
    assert client.instruments(inst_id="BTC-USDT-SWAP") == ["instrument"]
    assert client.trade_fee("BTC-USDT") == ["fee"]
    assert client.pending_algo_orders("conditional") == ["algo"]
    assert client.mark_price("BTC-USDT-SWAP") == ["mark"]
    assert client.candles("BTC-USDT-SWAP", "15m", 200) == ["candle"]

    assert [call[0] for call in raw.calls] == [
        "positions",
        "instruments",
        "trade_fee",
        "pending_algo_orders",
        "mark_price",
        "candles",
    ]


@pytest.mark.parametrize("path", sorted(demo_monitor.PROBE_ENDPOINTS))
def test_restricted_request_allows_probe_endpoints(path):
    raw = _RawClient()
    client = demo_monitor.RestrictedDemoClient(raw)

    assert client._request("GET", path, params={"a": "1"}, private=True) == {
        "path": path,
        "method": "GET",
        "kwargs": {"params": {"a": "1"}, "private": True},
    }


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("POST", "/api/v5/account/config", {}),
        ("GET", "/api/v5/trade/order", {}),
        ("GET", "/api/v5/account/positions", {}),
        ("GET", "/api/v5/account/config", {"body": {}}),
        ("GET", "/api/v5/account/config", {"exp_time": 1}),
    ],
)
def test_restricted_request_rejects_non_readonly_calls(method, path, kwargs):
    client = demo_monitor.RestrictedDemoClient(_RawClient())

    with pytest.raises(demo_monitor.DemoMonitorBlocked):
        client._request(method, path, **kwargs)


def test_attach_probe_imports_demo_probe_module(monkeypatch):
    module = types.ModuleType("dashboard.demo_probe")
    module.probe = lambda client, snap: {"from": "module"}
    monkeypatch.setitem(sys.modules, "dashboard.demo_probe", module)

    assert demo_monitor._attach_probe(object(), {"x": 1}) == {"from": "module"}


def test_attach_probe_failure_and_non_dict_become_null(monkeypatch):
    def boom(client, snap):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(demo_monitor, "probe", boom)
    assert demo_monitor._attach_probe(object(), {}) is None

    monkeypatch.setattr(demo_monitor, "probe", lambda client, snap: "not a dict")
    assert demo_monitor._attach_probe(object(), {}) is None


def test_snapshot_bytes_attaches_probe(monkeypatch):
    server = _server()
    monkeypatch.setattr(
        demo_monitor,
        "snapshot",
        lambda client, bar, db: {"bar": bar, "candles": [[1, 2, 3, 4, 5, 6]]},
    )
    monkeypatch.setattr(demo_monitor, "probe", lambda client, snap: {"ok": True})

    data = json.loads(demo_monitor._snapshot_bytes(server, "15m"))

    assert data["bar"] == "15m"
    assert data["candles"] == [[1, 2, 3, 4, 5, 6]]
    assert data["probe"] == {"ok": True}


def test_probe_failure_keeps_market_snapshot(monkeypatch):
    server = _server()

    def boom(client, snap):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(
        demo_monitor, "snapshot", lambda client, bar, db: {"bar": bar, "mark": 1.0}
    )
    monkeypatch.setattr(demo_monitor, "probe", boom)

    data = json.loads(demo_monitor._snapshot_bytes(server, "1H"))

    assert data["bar"] == "1H"
    assert data["mark"] == 1.0
    assert data["probe"] is None


def test_unserializable_probe_is_replaced_with_null(monkeypatch):
    server = _server()
    monkeypatch.setattr(
        demo_monitor, "snapshot", lambda client, bar, db: {"bar": bar, "mark": 2.0}
    )
    monkeypatch.setattr(demo_monitor, "probe", lambda client, snap: {"bad": object()})

    data = json.loads(demo_monitor._snapshot_bytes(server, "1Dutc"))

    assert data["mark"] == 2.0
    assert data["probe"] is None


def test_snapshot_cache_is_short_lived(monkeypatch):
    server = _server()
    calls: list[str] = []

    def fake_snapshot(client, bar, db):
        calls.append(bar)
        return {"bar": bar, "mark": 1.0}

    monkeypatch.setattr(demo_monitor, "snapshot", fake_snapshot)
    monkeypatch.setattr(demo_monitor, "probe", lambda client, snap: None)

    demo_monitor._snapshot_bytes(server, "15m")
    demo_monitor._snapshot_bytes(server, "15m")
    assert calls == ["15m"]

    server.cache["15m"] = (
        time.monotonic() - demo_monitor.CACHE_SECONDS - 1,
        server.cache["15m"][1],
    )
    demo_monitor._snapshot_bytes(server, "15m")
    assert calls == ["15m", "15m"]


def test_status_bytes_uses_latest_monitor(monkeypatch, tmp_path):
    monitor = tmp_path / "monitor.sqlite3"
    seen: dict[str, Path] = {}
    monkeypatch.setattr(demo_monitor.runtime_cli, "latest_monitor", lambda: monitor)

    def fake_status(path):
        seen["path"] = path
        return {"ok": True, "data": {"state": "NORMAL"}}

    monkeypatch.setattr(demo_monitor.offline, "build_status", fake_status)

    data = json.loads(demo_monitor._status_bytes())

    assert data["ok"] is True
    assert seen["path"] == monitor


def test_status_bytes_without_monitor_uses_missing_path(monkeypatch):
    seen: dict[str, Path] = {}
    monkeypatch.setattr(demo_monitor.runtime_cli, "latest_monitor", lambda: None)

    def fake_status(path):
        seen["path"] = path
        return {"ok": False}

    monkeypatch.setattr(demo_monitor.offline, "build_status", fake_status)

    assert json.loads(demo_monitor._status_bytes()) == {"ok": False}
    assert isinstance(seen["path"], Path)
    assert seen["path"].name == "monitor.sqlite3"


def test_static_pages_and_headers(monkeypatch):
    server = _server()

    status, headers, body = _handle(server, "/")

    assert status == 200
    assert body == (demo_monitor.HERE / "index.html").read_bytes()
    assert headers["content-type"].startswith("text/html")
    assert "default-src 'self'" in headers["content-security-policy"]
    assert headers["cache-control"] == "no-store"
    assert headers["x-dashboard-profile"] == "test-profile"
    assert headers["x-content-type-options"] == "nosniff"

    status, headers, body = _handle(server, "/app.js")
    assert status == 200
    assert body == (demo_monitor.HERE / "app.js").read_bytes()
    assert "javascript" in headers["content-type"]

    status, headers, body = _handle(server, "/style.css")
    assert status == 200
    assert body == (demo_monitor.HERE / "style.css").read_bytes()
    assert "text/css" in headers["content-type"]


def test_offline_page_uses_offline_csp():
    status, headers, body = _handle(_server(), "/offline")

    assert status == 200
    assert body == (demo_monitor.HERE / "offline.html").read_bytes()
    assert headers["content-security-policy"] == demo_monitor.offline._CSP
    assert "unsafe-inline" in headers["content-security-policy"]


def test_api_status_route(monkeypatch, tmp_path):
    monitor = tmp_path / "monitor.sqlite3"
    monkeypatch.setattr(demo_monitor.runtime_cli, "latest_monitor", lambda: monitor)
    monkeypatch.setattr(
        demo_monitor.offline,
        "build_status",
        lambda path: {"ok": True, "offline": True},
    )

    status, headers, body = _handle(_server(), "/api/status")

    assert status == 200
    assert json.loads(body) == {"ok": True, "offline": True}
    assert headers["content-type"].startswith("application/json")


def test_api_bar_route_returns_probe(monkeypatch):
    server = _server()
    monkeypatch.setattr(
        demo_monitor,
        "snapshot",
        lambda client, bar, db: {"bar": bar, "candles": [[1, 2, 3, 4, 5, 6]]},
    )
    monkeypatch.setattr(demo_monitor, "probe", lambda client, snap: {"state": "NORMAL"})

    status, headers, body = _handle(server, "/api/15m")

    assert status == 200
    payload = json.loads(body)
    assert payload["bar"] == "15m"
    assert payload["probe"] == {"state": "NORMAL"}
    assert headers["content-type"].startswith("application/json")
    assert headers["content-security-policy"] == demo_monitor.APP_CSP


def test_api_bar_failure_returns_503_without_probe(monkeypatch):
    called: list[bool] = []

    def boom(client, bar, db):
        raise RuntimeError("market unavailable")

    monkeypatch.setattr(demo_monitor, "snapshot", boom)
    monkeypatch.setattr(
        demo_monitor, "probe", lambda client, snap: called.append(True) or {}
    )

    status, _, _ = _handle(_server(), "/api/1H")

    assert status == 503
    assert called == []


def test_host_and_same_site_protection():
    server = _server()

    assert _handle(server, "/", host="evil.example:8767")[0] == 403
    assert _handle(server, "/", host="127.0.0.1:9999")[0] == 403
    assert _handle(server, "/", headers=(("Sec-Fetch-Site", "cross-site"),))[0] == 403
    assert _handle(server, "/", host="localhost:8767")[0] == 200
    assert _handle(server, "/", headers=(("Sec-Fetch-Site", "same-origin"),))[0] == 200


def test_unknown_routes_are_404():
    server = _server()

    assert _handle(server, "/api/5x")[0] == 404
    assert _handle(server, "/api/15m/extra")[0] == 404
    assert _handle(server, "/secret")[0] == 404
    assert _handle(server, "/api/trade")[0] == 404


def test_host_header_helper():
    assert demo_monitor._host_allowed("127.0.0.1:8767", 8767)
    assert demo_monitor._host_allowed("localhost:8767", 8767)
    assert not demo_monitor._host_allowed("127.0.0.1:8766", 8767)
    assert not demo_monitor._host_allowed(None, 8767)
