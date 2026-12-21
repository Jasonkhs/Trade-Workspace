"""V4.2 显式只读的模拟账户实时看板（Demo Monitor）。

这是 V4.2 中唯一允许访问 OKX 的入口，且只能以 Demo 模式执行只读 GET：

* 通过相邻 ``okx_V4/execution/okx_client.py`` 原样加载 V4 SDK；
* 专用适配器只放行 ``GET``、``www.okx.com`` 与精确端点白名单；
* 业务层只暴露 ``snapshot`` 需要的 6 个方法和 probe 的只读 ``_request``；
* 不提供任何下单、撤单、改杠杆或平仓入口。

其他页面仍由 ``dashboard.offline`` 的独立离线服务提供，本模块不修改它。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import socket
import sqlite3
import sys
import time
import webbrowser
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

from dashboard import offline, runner_status
from dashboard.launcher import profile_id, ready
from dashboard.server import ASSETS, BARS, SYMBOL, ledger, snapshot
from execution.demo_live_data import HOUR, HOUR_MS, WINDOW, _load_engine
from runtime import cli as runtime_cli

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

DEFAULT_PORT = 8767
CACHE_SECONDS = 10.0
OKX_HOST = "www.okx.com"
OKX_BASE_URL = f"https://{OKX_HOST}"

DEMO_ENV = ROOT.parent / "okx_v3" / ".env.demo"
DEMO_DB = (
    ROOT.parent / "okx_V4" / "storage" / "okx_demo_auto_20261212" / "orders.sqlite3"
)
SDK_PATH = ROOT.parent / "okx_V4" / "execution" / "okx_client.py"

APP_CSP = "default-src 'self'; frame-ancestors 'none'"
OFFLINE_CSP = offline._CSP  # 与离线页保持一致，页面含内联脚本。
_MISSING_MONITOR = ROOT / "storage" / "v42-offline" / "missing" / "monitor.sqlite3"

SNAPSHOT_ENDPOINTS = frozenset(
    {
        "/api/v5/account/positions",
        "/api/v5/public/instruments",
        "/api/v5/account/trade-fee",
        "/api/v5/trade/orders-algo-pending",
        "/api/v5/public/mark-price",
        "/api/v5/market/candles",
    }
)
PROBE_ENDPOINTS = frozenset(
    {
        "/api/v5/account/config",
        "/api/v5/account/balance",
        "/api/v5/account/leverage-info",
        "/api/v5/public/position-tiers",
        "/api/v5/public/instruments",
        "/api/v5/trade/orders-pending",
    }
)
ALLOWED_ENDPOINTS = SNAPSHOT_ENDPOINTS | PROBE_ENDPOINTS

# 测试可注入；None 时延迟导入 dashboard.demo_probe.probe。
probe = None


class DemoMonitorBlocked(RuntimeError):
    """只读看板拒绝越权的方法、地址或端点。"""


class _ReadOnlyHTTPAdapter(HTTPAdapter):
    """只允许对 www.okx.com 的白名单端点发 GET，并拒绝重定向。"""

    def send(self, request, **kwargs):
        self._validate(request)
        response = super().send(request, **kwargs)
        if 300 <= response.status_code < 400:
            response.close()
            raise DemoMonitorBlocked("redirects are disabled")
        return response

    @staticmethod
    def _validate(request) -> None:
        if request.method != "GET":
            raise DemoMonitorBlocked("only GET is allowed")
        parsed = urlsplit(request.url)
        if (
            parsed.scheme != "https"
            or (parsed.hostname or "").lower() != OKX_HOST
            or parsed.port not in (None, 443)
        ):
            raise DemoMonitorBlocked("only https://www.okx.com is allowed")
        if parsed.path not in ALLOWED_ENDPOINTS:
            raise DemoMonitorBlocked("endpoint is not whitelisted")
        if request.headers.get("x-simulated-trading") != "1":
            raise DemoMonitorBlocked("Demo trading header is required")


class RestrictedDemoClient:
    """只暴露 snapshot 的 6 个方法和 probe 的只读 ``_request``。"""

    def __init__(self, client) -> None:
        self._client = client

    @property
    def demo(self) -> bool:
        return self._client.demo

    def positions(self, *args, **kwargs):
        return self._client.positions(*args, **kwargs)

    def instruments(self, *args, **kwargs):
        return self._client.instruments(*args, **kwargs)

    def trade_fee(self, *args, **kwargs):
        return self._client.trade_fee(*args, **kwargs)

    def pending_algo_orders(self, *args, **kwargs):
        return self._client.pending_algo_orders(*args, **kwargs)

    def mark_price(self, *args, **kwargs):
        return self._client.mark_price(*args, **kwargs)

    def candles(self, *args, **kwargs):
        return self._client.candles(*args, **kwargs)

    def _request(
        self,
        method,
        path,
        params=None,
        body=None,
        private=False,
        *,
        exp_time=None,
    ):
        if str(method).upper() != "GET":
            raise DemoMonitorBlocked("probe only allows GET")
        if path not in PROBE_ENDPOINTS:
            raise DemoMonitorBlocked("probe endpoint is not whitelisted")
        if body is not None or exp_time is not None:
            raise DemoMonitorBlocked("probe request cannot carry a body")
        return self._client._request("GET", path, params=params, private=private)


def _load_sdk_class(sdk_path: Path | None = None):
    """按相邻原 V4 文件加载 SDK，避免复用 V4.2 默认禁网客户端。"""
    path = Path(SDK_PATH if sdk_path is None else sdk_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    spec = importlib.util.spec_from_file_location("okx_v4_demo_sdk", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.OKXClient


def load_client(env_path: Path | None = None, sdk_path: Path | None = None):
    """加载原 V4 Demo 客户端并套上只读适配器与受限代理。"""
    okx_client = _load_sdk_class(SDK_PATH if sdk_path is None else sdk_path)
    env = Path(DEMO_ENV if env_path is None else env_path)
    client = okx_client.from_demo_env(env)
    if getattr(client, "demo", None) is not True:
        raise RuntimeError("only OKX Demo mode is allowed")
    if getattr(client, "base_url", None) != OKX_BASE_URL:
        raise RuntimeError("only https://www.okx.com is allowed")
    session = getattr(client, "session", None)
    if session is None:
        raise RuntimeError("OKX client has no HTTP session")
    client.timeout = 6
    adapter = _ReadOnlyHTTPAdapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return RestrictedDemoClient(client)


def _attach_probe(client, snap):
    """probe 失败只返回 null，不拖垮行情。"""
    function = probe
    if function is None:
        try:
            from dashboard.demo_probe import probe as function
        except Exception:
            # demo_probe 缺失或导入失败时仍保留行情，只把 probe 置空。
            return None
    try:
        result = function(client, snap)
    except Exception:
        return None
    return result if isinstance(result, dict) else None


def _snapshot_bytes(server, bar: str) -> bytes:
    """短缓存约 10 秒，返回 snapshot + probe 的 JSON。"""
    with server.lock:
        cached = server.cache.get(bar)
        now = time.monotonic()
        if cached is None or now - cached[0] > CACHE_SECONDS:
            data = snapshot(server.client, bar, server.db)
            data["probe"] = _attach_probe(server.client, data)
            try:
                encoded = json.dumps(data, allow_nan=False).encode()
            except (TypeError, ValueError):
                data["probe"] = None
                encoded = json.dumps(data, allow_nan=False).encode()
            server.cache[bar] = (now, encoded)
        else:
            encoded = cached[1]
    return encoded


def _status_bytes() -> bytes:
    latest = runtime_cli.latest_monitor()
    status = offline.build_status(latest if latest is not None else _MISSING_MONITOR)
    return json.dumps(status, ensure_ascii=False, allow_nan=False).encode()


def _history_bytes(orders: Path, now: datetime) -> bytes:
    """只读最后连续的已确认小时线。历史数据不进入实时快照缓存。"""
    engine, canonicalize, stamp = _load_engine()
    instrument = f"OKX:perpetual:{SYMBOL}"
    cutoff = stamp(now)
    uri = orders.with_name("market.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
        db.row_factory = sqlite3.Row
        # 只能调用数据引擎的静态查询，初始化 DataEngine 实例会建表。
        db.execute("BEGIN")
        latest = db.execute(
            "SELECT MAX(event_time) FROM published_versions WHERE kind='bar' "
            "AND instrument_id=? AND eligible=1 AND availability_basis='observed' "
            "AND available_at<=? AND event_time<=?",
            (instrument, cutoff, stamp(now - HOUR)),
        ).fetchone()[0]
        if not latest:
            raise ValueError("no observed hourly history")
        end = datetime.fromisoformat(latest) + HOUR
        rows = engine.visible(
            db, "bar", [instrument], now, ["observed"], start=end - WINDOW * HOUR, end=end
        )

    candles = []
    for raw in reversed(rows):
        if raw["price_type"] != "trade" or raw["calendar_id"] != "UTC":
            continue
        row, _, _ = canonicalize(raw)
        if (
            row["instrument_id"] != instrument or row["exchange_symbol"] != SYMBOL
            or row["source_id"] != "okx_demo_rest_candles" or not row["is_final"]
            or row["quality_status"] != "valid" or row["availability_basis"] != "observed"
            or row["available_at"] > cutoff or row["close_time"] > cutoff
        ):
            raise ValueError("invalid local history")
        ts = int(datetime.fromisoformat(row["open_time"]).timestamp() * 1000)
        if candles and candles[-1][0] - ts != HOUR_MS:
            break
        volume = float(row["source_row"]["volume_contracts"])
        prices = [float(row[k]) for k in ("open", "high", "low", "close")]
        if not math.isfinite(volume) or volume < 0 or not all(
            math.isfinite(px) and px > 0 for px in prices
        ):
            raise ValueError("invalid local candle")
        candles.append([ts, *prices, volume])
    if not candles:
        raise ValueError("no hourly trade candles")
    candles.reverse()
    result = {
        "source": "local_history", "bar": "1H", "duration": HOUR_MS,
        "until": candles[-1][0] + HOUR_MS, "candles": candles, "fills": ledger(orders)["fills"],
    }
    return json.dumps(result, allow_nan=False).encode()


def _host_allowed(host, port) -> bool:
    return host in {f"127.0.0.1:{port}", f"localhost:{port}"}


def _classify_market_error(exc) -> str:
    """只按类型分类，绝不拼接异常文案。"""
    if isinstance(exc, DemoMonitorBlocked):
        return "blocked"
    cause = exc
    for _ in range(8):
        if isinstance(cause, socket.gaierror):
            return "dns"
        cause = cause.__cause__ or cause.__context__
        if cause is None:
            break
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, (requests.RequestException, ConnectionError)):
        return "request"
    if isinstance(exc, sqlite3.Error):
        return "ledger"
    if isinstance(exc, ValueError):
        return "invalid"
    if isinstance(exc, (KeyError, TypeError, IndexError)):
        return "contract"
    if isinstance(exc, OSError):
        return "io"
    return "unexpected"


def _log_market_failure(exc, bar: str = "unknown") -> str:
    """固定字段的脱敏诊断：UTC 时间、阶段、有效周期与异常分类。"""
    category = _classify_market_error(exc)
    cycle = bar if isinstance(bar, str) and bar in BARS else "unknown"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(
        f"{stamp} stage=market_snapshot cycle={cycle} class={category}",
        flush=True,
    )
    return category


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "V42DemoMonitor/1.0"
    sys_version = ""

    def log_message(self, format, *args) -> None:
        """不输出逐条访问日志。"""

    def do_GET(self) -> None:
        port = self.server.server_port
        if not _host_allowed(self.headers.get("Host"), port):
            return self.send_error(403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.send_error(403)

        csp = APP_CSP
        if self.path in ASSETS:
            filename, mime = ASSETS[self.path]
            try:
                body = (HERE / filename).read_bytes()
            except OSError:
                return self.send_error(500)
        elif self.path == "/offline":
            try:
                body = (HERE / "offline.html").read_bytes()
            except OSError:
                return self.send_error(500)
            mime = "text/html"
            csp = OFFLINE_CSP
        elif self.path == "/api/status":
            try:
                body = _status_bytes()
            except Exception:
                return self.send_error(503)
            mime = "application/json"
            csp = OFFLINE_CSP
        elif self.path == "/api/runner":
            try:
                status = runner_status.read_status(getattr(self.server, "db", DEMO_DB))
                if not isinstance(status, dict):
                    status = runner_status.unknown_status()
                body = json.dumps(status, ensure_ascii=False, allow_nan=False).encode()
            except Exception:
                body = json.dumps(
                    runner_status.unknown_status(),
                    ensure_ascii=False,
                    allow_nan=False,
                ).encode()
            mime = "application/json"
        elif self.path == "/api/history":
            try:
                body = _history_bytes(self.server.db, datetime.now(timezone.utc))
            except Exception:
                return self._send(503, "application/json", b'{"error":"history"}', csp)
            mime = "application/json"
        elif self.path.startswith("/api/") and self.path[len("/api/") :] in BARS:
            bar = self.path.split("/")[-1]
            try:
                body = _snapshot_bytes(self.server, bar)
            except Exception as exc:
                category = _log_market_failure(exc, bar)
                return self._send(503, "application/json", json.dumps({"error": category}).encode(), csp)
            mime = "application/json"
        else:
            return self.send_error(404)

        self._send(200, mime, body, csp)

    def _send(self, code: int, mime: str, body: bytes, csp: str) -> None:
        self.send_response(code)
        profile = getattr(self.server, "profile", "")
        if profile:
            self.send_header("X-Dashboard-Profile", profile)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        self.wfile.write(body)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(client, port: int = DEFAULT_PORT, db: Path | None = None) -> _Server:
    """构造只监听 127.0.0.1 的服务器；测试可直接传入假客户端。"""
    server = _Server(("127.0.0.1", int(port)), Handler)
    server.client = client
    server.db = Path(DEMO_DB if db is None else db).resolve()
    server.profile = profile_id(server.db, Path(DEMO_ENV))
    server.lock = Lock()
    server.cache = {}
    return server


def _open_browser(url: str) -> None:
    try:
        opened = webbrowser.open(url)
    except Exception:
        opened = False
    if not opened:
        print(f"未能自动打开浏览器，请手动访问 {url}", flush=True)


def serve(port: int = DEFAULT_PORT, open_browser: bool = True) -> None:
    """阻塞运行实时只读看板；这是 V4.2 唯一显式允许联网的入口。"""
    db = Path(DEMO_DB)
    if not db.is_file():
        raise FileNotFoundError(f"模拟账户账本不存在：{db}")
    client = load_client()
    server = make_server(client, port, db)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"V4.2 实时模拟盘看板: {url}", flush=True)
    print("仅监听 127.0.0.1；只读 Demo 行情，按 Ctrl+C 停止。", flush=True)
    if open_browser:
        _open_browser(url)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -B -m dashboard.demo_monitor",
        description="V4.2 显式只读的 OKX Demo 实时看板。",
    )
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    if not 0 < args.port < 65536:
        parser.error("--port 必须在 1..65535 之间")
    try:
        if not args.no_browser and ready(args.port, profile_id(DEMO_DB, DEMO_ENV)):
            _open_browser(f"http://127.0.0.1:{args.port}/")
            return 0
        serve(args.port, not args.no_browser)
    except (OSError, RuntimeError, ImportError) as exc:
        print(f"实时看板启动失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
