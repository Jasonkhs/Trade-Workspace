"""V4.2 本地 Demo 执行状态（只读、无网络）。

读取原 Demo 账本中的 ``safety_latches`` 与最近 ``demo_loop_cycle`` 事件，
供 8767 看板在交易所请求失败时显示最后状态。只使用 SQLite URI
``mode=ro``、短超时和同一读事务，不访问网络、不写库，也不返回异常文案、
订单号、路径或原始 payload。
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

STALE_SECONDS = 180
DB_TIMEOUT_SECONDS = 0.5
SYMBOL = "BTC-USDT-SWAP"
KNOWN_LOCK_REASONS = frozenset(
    {"demo_loop_repeated_errors", "demo_loop_safety_stop", "demo_daily_loss_limit"}
)

# 浏览器 Date 的安全范围，同时过滤明显错误的本地时间。
MIN_TS_MS = 946_684_800_000  # 2000-01-01T00:00:00Z
MAX_TS_MS = 4_102_444_800_000  # 2100-01-01T00:00:00Z


def unknown_status() -> dict:
    """稳定的降级结构；任何不确定都回落到这里。"""
    return {
        "state": "unknown",
        "blocked": None,
        "reason": None,
        "frozen_at_ms": None,
        "last_cycle_ms": None,
        "age_seconds": None,
        "stale_seconds": STALE_SECONDS,
        "mode": None,
        "action": None,
        "signal": None,
        "bar_ts_ms": None,
        "unknown_intents": None,
    }


def _parse_utc_ms(value: object) -> int | None:
    """按项目约定解析 SQLite UTC 文本时间，并限制在浏览器安全范围。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        number = int(parsed.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return None
    return number if MIN_TS_MS <= number <= MAX_TS_MS else None


def _read_latch(connection: sqlite3.Connection):
    """返回 (状态, blocked, reason, frozen_at_ms)；active 只接受整数 0/1。"""
    try:
        row = connection.execute(
            "SELECT active, reason, updated_at FROM safety_latches WHERE latch_id=1"
        ).fetchone()
    except sqlite3.Error:
        return "unknown", None, None, None
    if row is None:
        return "unlocked", False, None, None
    active = row[0]
    if type(active) is not int or active not in (0, 1):
        return "unknown", None, None, None
    if active == 0:
        return "unlocked", False, None, None
    raw_reason = row[1]
    reason = raw_reason.strip() if isinstance(raw_reason, str) else None
    if reason not in KNOWN_LOCK_REASONS:
        reason = "other"
    return "active", True, reason, _parse_utc_ms(row[2])


def _safe_bar_ts(value: object) -> int | None:
    if type(value) is not int:
        return None
    return value if MIN_TS_MS <= value <= MAX_TS_MS else None


def _map_action(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if value in ("hold", "opened", "closed"):
        return value
    if value.startswith("opened:"):
        return "opened"
    if value.startswith("closed:"):
        return "closed"
    return None


def _read_cycle(connection: sqlite3.Connection) -> dict | None:
    """读取最近一条 demo_loop_cycle；payload 损坏时只保留可解析的时间。"""
    try:
        row = connection.execute(
            "SELECT ts, payload FROM events "
            "WHERE kind='demo_loop_cycle' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None

    result = {
        "ts_ms": _parse_utc_ms(row[0]),
        "mode": None,
        "action": None,
        "signal": None,
        "bar_ts_ms": None,
    }
    try:
        payload = row[1]
        if not isinstance(payload, str):
            return result
        payload = json.loads(payload)
        if not isinstance(payload, dict):
            return result
        mode = payload.get("mode")
        if isinstance(mode, str) and mode in ("demo", "observe"):
            result["mode"] = mode
        result["action"] = _map_action(payload.get("action"))
        instruments = payload.get("instruments")
        if isinstance(instruments, dict):
            btc = instruments.get(SYMBOL)
            if isinstance(btc, dict):
                signal = btc.get("signal")
                if type(signal) is int and signal in (-1, 0, 1):
                    result["signal"] = signal
                result["bar_ts_ms"] = _safe_bar_ts(btc.get("bar_ts_ms"))
    except Exception:
        # 坏 JSON、超长整数等解析错误：时间仍保留，字段保持 null。
        return result
    return result


def _read_unknown_intents(connection: sqlite3.Connection) -> int | None:
    try:
        row = connection.execute(
            "SELECT COUNT(*) FROM unknown_order_intents"
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    count = row[0]
    if type(count) is not int or count < 0:
        return None
    return count


def read_status(db_path, *, now_ms: int | None = None) -> dict:
    """读取本机 Demo 执行状态；任何损坏或不确定都降级为 unknown。"""
    status = unknown_status()
    try:
        path = Path(db_path)
        if not path.is_file():
            return status
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        uri = path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=DB_TIMEOUT_SECONDS)
    except Exception:
        return status

    latch_state, blocked, reason, frozen_at_ms = "unknown", None, None, None
    cycle = None
    unknown_intents = None
    try:
        try:
            connection.execute("BEGIN")
        except sqlite3.Error:
            return unknown_status()
        latch_state, blocked, reason, frozen_at_ms = _read_latch(connection)
        cycle = _read_cycle(connection)
        unknown_intents = _read_unknown_intents(connection)
    except Exception:
        # 保住已经读到的活动锁；事件/意图异常只会让状态继续降级。
        pass
    finally:
        try:
            connection.close()
        except Exception:
            pass

    status["blocked"] = blocked
    status["reason"] = reason if latch_state == "active" else None
    status["frozen_at_ms"] = frozen_at_ms
    status["unknown_intents"] = unknown_intents

    if cycle is not None:
        status["last_cycle_ms"] = cycle["ts_ms"]
        status["mode"] = cycle["mode"]
        status["action"] = cycle["action"]
        status["signal"] = cycle["signal"]
        status["bar_ts_ms"] = cycle["bar_ts_ms"]

    future = False
    if status["last_cycle_ms"] is not None:
        delta_ms = now - status["last_cycle_ms"]
        if delta_ms >= 0:
            status["age_seconds"] = delta_ms // 1000
        else:
            future = True

    try:
        if latch_state == "active":
            status["state"] = "frozen"
        elif latch_state != "unlocked":
            status["state"] = "unknown"
        elif (
            cycle is None
            or cycle["ts_ms"] is None
            or cycle["mode"] is None
            or cycle["signal"] is None
            or cycle["bar_ts_ms"] is None
            or future
            or unknown_intents is None
            or unknown_intents > 0
        ):
            status["state"] = "unknown"
        elif cycle["mode"] == "observe":
            status["state"] = "observe"
        elif status["age_seconds"] >= STALE_SECONDS:
            status["state"] = "stale"
        else:
            status["state"] = "recent"
    except Exception:
        # 理论上的意外也不能丢掉已确认的活动锁。
        status["state"] = "frozen" if latch_state == "active" else "unknown"
    return status
