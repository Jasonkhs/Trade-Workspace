"""V4.2 离线只读状态看板。

只读取本地 SQLite 中 ``v42_monitor`` 表 ``id = 1`` 的 JSON 快照，通过
``127.0.0.1`` 展示；不连接交易所，不写入数据库，也不读取账户凭据。
快照中的场景结果是历史离线试验，不代表在线账户或持仓。

启动示例::

    python -m dashboard.offline --db storage/v42_monitor.sqlite3

测试通过 :func:`make_server` 在临时端口短暂启动，不保留常驻服务。
"""

import argparse
import json
import math
import sqlite3
import time
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HOST = "127.0.0.1"
DEFAULT_PORT = 8766

MAX_PAYLOAD_BYTES = 512 * 1024
MAX_LIST_ITEMS = 20
MAX_ITEM_TEXT = 240
MAX_SCENARIOS = 50
MAX_SCENARIO_TITLE = 160

_READ_ATTEMPTS = 3
_READ_TIMEOUT_S = 0.2
_READ_BACKOFF_S = 0.05

_FRESH_MS = 30_000
_WARM_MS = 300_000
_CLOCK_SKEW_MS = 2_000
_MAX_EPOCH_MS = 4_102_444_800_000  # 2100-01-01T00:00:00Z

_STATES = frozenset({"NORMAL", "CAUTION", "DELEVERAGING", "HALT", "RECOVERY"})
_RECONCILIATION = frozenset({"matched", "mismatch", "pending"})

_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; connect-src 'self'; img-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


class SnapshotError(Exception):
    """快照不可用时对外的稳定错误码与中文说明。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _text(value: object, limit: int = MAX_ITEM_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    return value[:limit]


def _epoch_ms(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (
        not math.isfinite(value) or not value.is_integer()
    ):
        return None
    number = int(value)
    if number <= 0 or number > _MAX_EPOCH_MS:
        return None
    return number


def _string_list(value: object, limit: int = MAX_LIST_ITEMS) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    items: list[str] = []
    for entry in value[:limit]:
        text = _text(entry)
        if text is not None:
            items.append(text)
    return items


def _scenario_results(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    scenarios: list[dict[str, object]] = []
    for entry in value[:MAX_SCENARIOS]:
        if not isinstance(entry, dict):
            continue
        scenario_id = entry.get("id")
        passed = entry.get("passed")
        title = _text(entry.get("title"), MAX_SCENARIO_TITLE)
        if isinstance(scenario_id, bool) or not isinstance(scenario_id, int):
            continue
        if not isinstance(passed, bool) or title is None:
            continue
        scenarios.append({"id": scenario_id, "passed": passed, "title": title})
    return scenarios


def sanitize_payload(payload: dict[str, object]) -> dict[str, object]:
    """只保留看板白名单字段，并归一化长度与类型。"""
    state = _text(payload.get("state"), 32)
    state = state.upper() if state else None
    if state is not None and state not in _STATES:
        state = "UNKNOWN"

    reconciliation = _text(payload.get("reconciliation"), 32)
    reconciliation = reconciliation.lower() if reconciliation else None
    if reconciliation is not None and reconciliation not in _RECONCILIATION:
        reconciliation = "unknown"

    blocked = payload.get("blocked")
    if not isinstance(blocked, bool):
        blocked = None

    return {
        "mode": _text(payload.get("mode"), 32),
        "updated_ms": _epoch_ms(payload.get("updated_ms")),
        "heartbeat_ms": _epoch_ms(payload.get("heartbeat_ms")),
        "market_ms": _epoch_ms(payload.get("market_ms")),
        "state": state,
        "blocked": blocked,
        "reasons": _string_list(payload.get("reasons")),
        "reconciliation": reconciliation,
        "differences": _string_list(payload.get("differences")),
        "protection": _text(payload.get("protection"), 500),
        "alerts": _string_list(payload.get("alerts")),
        "scenario_results": _scenario_results(payload.get("scenario_results")),
        "cycle_id": _text(payload.get("cycle_id"), 128),
        "decision_id": _text(payload.get("decision_id"), 128),
    }


def _is_locked(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _translate_sqlite_error(exc: sqlite3.OperationalError) -> SnapshotError:
    text = str(exc).lower()
    if _is_locked(exc):
        return SnapshotError(
            "locked",
            "状态库正被写入或锁定，本次读取未完成；看板会自动重试。",
        )
    if "no such table" in text:
        return SnapshotError(
            "table_missing",
            "状态库中缺少 v42_monitor 表，可能是版本不匹配。",
        )
    if "unable to open" in text or "readonly" in text:
        return SnapshotError(
            "db_unreadable",
            "状态库无法以只读方式打开，请检查文件权限。",
        )
    return SnapshotError("db_error", "状态库读取失败，看板会自动重试。")


def _decode_payload(raw: object) -> dict[str, object]:
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise SnapshotError("bad_payload", "payload 不是 UTF-8 文本。") from None
    if not isinstance(raw, str) or not raw.strip():
        raise SnapshotError("bad_payload", "payload 为空或类型不正确。")
    try:
        encoded = raw.encode("utf-8")
    except UnicodeEncodeError:
        raise SnapshotError("bad_payload", "payload 不是有效的 UTF-8 文本。") from None
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise SnapshotError(
            "payload_too_large",
            "payload 超出只读看板允许的大小。",
        )
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        raise SnapshotError("bad_json", "payload 不是合法 JSON。") from None
    if not isinstance(payload, dict):
        raise SnapshotError("bad_payload", "payload 顶层必须是 JSON 对象。")
    return payload


def _fetch_payload(uri: str) -> object:
    with closing(sqlite3.connect(uri, uri=True, timeout=_READ_TIMEOUT_S)) as database:
        row = database.execute(
            "SELECT payload FROM v42_monitor WHERE id = 1"
        ).fetchone()
    if row is None:
        raise SnapshotError(
            "row_missing",
            "v42_monitor 中还没有 id = 1 的快照记录。",
        )
    return row[0]


def read_payload(path: Path) -> dict[str, object]:
    """以 ``mode=ro`` 读取快照；遇到短暂锁定时有限重试。"""
    database_path = Path(path)
    if not database_path.is_file():
        raise SnapshotError(
            "db_missing",
            "状态库尚未生成；看板只读，请等待写入者创建快照。",
        )
    uri = database_path.resolve().as_uri() + "?mode=ro"
    for attempt in range(_READ_ATTEMPTS):
        try:
            raw = _fetch_payload(uri)
        except sqlite3.OperationalError as exc:
            if _is_locked(exc) and attempt + 1 < _READ_ATTEMPTS:
                time.sleep(_READ_BACKOFF_S * (attempt + 1))
                continue
            raise _translate_sqlite_error(exc) from None
        except sqlite3.DatabaseError:
            raise SnapshotError("db_unreadable", "状态库文件无法读取。") from None
        return _decode_payload(raw)
    raise SnapshotError(
        "locked",
        "状态库正被写入或锁定，本次读取未完成；看板会自动重试。",
    )


def _ages(data: dict[str, object], now_ms: int) -> dict[str, int | None]:
    fields = {
        "data": "updated_ms",
        "heartbeat": "heartbeat_ms",
        "market": "market_ms",
    }
    ages: dict[str, int | None] = {}
    for name, field in fields.items():
        timestamp = data[field]
        ages[name] = now_ms - timestamp if isinstance(timestamp, int) else None
    return ages


def _freshness(age_ms: int | None) -> str:
    if age_ms is None:
        return "unknown"
    if age_ms < -_CLOCK_SKEW_MS:
        return "skew"
    if age_ms <= _FRESH_MS:
        return "fresh"
    if age_ms <= _WARM_MS:
        return "warm"
    return "stale"


def build_status(path: Path, now_ms: int | None = None) -> dict[str, object]:
    """构造 ``/api/status`` 的响应；失败也返回可解析的结构。"""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    status: dict[str, object] = {
        "ok": False,
        "offline": True,
        "readonly": True,
        "source": "v42_monitor",
        "generated_ms": now,
    }
    try:
        payload = read_payload(Path(path))
    except SnapshotError as exc:
        status["error"] = {"code": exc.code, "message": exc.message}
        return status

    data = sanitize_payload(payload)
    ages = _ages(data, now)
    status.update(
        ok=True,
        data=data,
        ages=ages,
        freshness={name: _freshness(age) for name, age in ages.items()},
        clock_skew=any(
            age is not None and age < -_CLOCK_SKEW_MS for age in ages.values()
        ),
    )
    return status


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        db_path: Path,
    ) -> None:
        self.db_path = Path(db_path)
        super().__init__(address, handler)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "V42Offline/1.0"
    sys_version = ""

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._handle(head=False)

    def do_HEAD(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._handle(head=True)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._send_body(
            405,
            "text/plain; charset=utf-8",
            "只读看板仅支持 GET 和 HEAD。\n".encode(),
            head=False,
            extra_headers={"Allow": "GET, HEAD"},
        )

    def log_message(self, format: str, *args: object) -> None:
        """默认访问日志过于频繁，正常请求不逐条输出。"""

    def _handle(self, head: bool) -> None:
        port = self.server.server_port
        host = self.headers.get("Host", "")
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self.send_error(403, "Forbidden")
            return
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            self.send_error(403, "Forbidden")
            return

        route = urlsplit(self.path).path
        if route == "/":
            try:
                body = (Path(__file__).with_name("offline.html")).read_bytes()
            except OSError:
                self.send_error(500, "Dashboard page unavailable")
                return
            self._send_body(200, "text/html; charset=utf-8", body, head)
        elif route == "/api/status":
            status = build_status(self.server.db_path)
            body = json.dumps(
                status,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            self._send_body(200, "application/json; charset=utf-8", body, head)
        else:
            self.send_error(404, "Not Found")

    def _send_body(
        self,
        code: int,
        content_type: str,
        body: bytes,
        head: bool,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if head:
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def make_server(path: Path, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """绑定 ``127.0.0.1`` 的短生命周期服务器，供命令行和测试共用。"""
    return _Server((HOST, int(port)), _Handler, Path(path))


def _open_browser(url: str) -> None:
    try:
        opened = webbrowser.open(url)
    except Exception:
        opened = False
    if not opened:
        print(f"未能自动打开浏览器，请手动访问 {url}", flush=True)


def serve(path: Path, port: int = DEFAULT_PORT, open_browser: bool = True) -> str:
    """在 ``127.0.0.1`` 上启动只读看板，阻塞直到 Ctrl+C。"""
    server = make_server(path, port)
    url = f"http://{HOST}:{server.server_port}/"
    print(f"V4.2 离线只读看板: {url}", flush=True)
    print("仅监听 127.0.0.1；按 Ctrl+C 停止。", flush=True)
    if open_browser:
        _open_browser(url)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="V4.2 离线只读状态看板")
    parser.add_argument("--db", type=Path, required=True, help="v42_monitor 状态库路径")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args(argv)
    serve(args.db, args.port, not args.no_browser)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
