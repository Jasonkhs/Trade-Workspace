"""V4.2 离线小时运行循环（S1–S3 集成实现）。

把运行管理（``runtime.supervisor``）、对账（``runtime.reconcile``）和日志内核
（``runtime.journal``）接成一个可重复的离线小时循环：

1. 每轮只读抓取账户快照（可注入适配器；断网时按只读探测重连）；
2. 每轮把 local/remote 全量交给 ``Reconciler.reconcile`` 做比对；
3. 比对结果交给 ``Supervisor.reconcile``，由它给出五态、冻结与开仓许可；
4. 只有在 ``Supervisor.can_open()`` 为真且对账 ``matched`` 时才调用
   ``journal.demo_cycle(can_open=True)`` 执行一次模拟开仓；其余情况（旧锁、
   差异、恢复态、断网）完全不调用 Journal，只写一条“跳过”审计行，确保证
   “先核验、后发送”。
5. 把状态、心跳、冻结原因、开仓许可和对账差异投影到
   ``v42_monitor(id=1, payload TEXT)``，供独立离线看板读取。

边界（与 V4.2 草案 §5、§8 的离线门槛一致）：

- 数据源只有合成夹具：``sample_snapshots()`` 的两份匹配快照和 Journal 的
  ``demo_inputs`` 合成信号；不导入凭据、不访问网络、账户、原始运行库或真实
  进程。
- 数据库连接由调用方创建和关闭；本模块只写自己的 ``v42_engine_*`` 表和
  ``v42_monitor``，其余 ``v42_*`` 表由同伴模块按各自接口写入。
- 每轮结束显式提交，保证看板能读到已提交快照；调用方应为本引擎提供独占的
  写连接（草案 §3 的“单进程单写入者”）。
- ``exercise_cycle(db)`` 需要专用演练库（空库或只含合成夹具）；它依次演练
  “旧锁阻断 → 逐锁人工批准 → 获准开仓一次 → 三次掉线 → 只读重连 →
  同小时去重”，并留下可审计的证据。演练使用固定的“整点 + 30–35 秒”
  合成时刻，与当前分钟无关；检测到真实运行库、V4 旧库或真实旧锁时直接
  拒绝，绝不在真实库上演练解锁。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from runtime import journal as journal_module
from runtime.reconcile import Reconciler, sample_snapshots
from runtime.supervisor import Supervisor

try:  # policy 与 supervisor 同批交付；缺失时保留最小脱敏兜底
    from runtime.policy import sanitize as _policy_sanitize
except ImportError:  # pragma: no cover - 仅在依赖不完整时触发
    _policy_sanitize = None

HOUR_MS = 3_600_000
"""一个小时的毫秒数，与 Journal 的小时键一致。"""

JOURNAL_DECISION_OFFSET_MS = 120_000
"""Journal 决策时钟固定在整点后 2 分钟。

草案与 Journal 把决策有效期定为整点后 5 分钟（``DECISION_VALID_MS``）。
离线演练可能在任意时刻启动，因此把“决策时刻”固定在整点附近，避免在
小时末尾运行时被误判为过期；引擎自身的心跳、对账和审计仍用真实时间。
"""

MONITOR_ID = 1
MONITOR_KEYS = (
    "mode",
    "updated_ms",
    "heartbeat_ms",
    "market_ms",
    "state",
    "blocked",
    "reasons",
    "reconciliation",
    "differences",
    "protection",
    "alerts",
    "scenario_results",
    "cycle_id",
    "decision_id",
)
"""看板契约字段，顺序即 JSON 中的顺序；只增不改需同步看板。"""

RECONCILE_STATUSES = ("matched", "mismatch", "pending")

DRILL_LATCH_PREFIX = "v42_offline_drill:"
"""演练旧锁的原因前缀：既是硬冻结原因（含 loss），又能与真实旧锁区分。"""

LEGACY_LATCH_REASON = f"{DRILL_LATCH_PREFIX}demo_daily_loss_limit"
"""草案 §4 迁移表里的旧停止原因：必须人工复核，禁止按日期自动清除。"""

DRILL_ROUND_OFFSETS_MS = (30_000, 31_000, 32_000, 33_000, 34_000, 35_000)
"""演练六轮的固定“小时内”时刻（整点后 30–35 秒）。

离线演练可能在任意分钟启动；所有轮次都落在固定偏移上，Journal 的决策时钟
再固定在整点后 2 分钟（见 ``JOURNAL_DECISION_OFFSET_MS``），因此不会因为
“当前已经过了 5 分钟有效期”而误判过期。真实时间只用于心跳、审计和看板
``updated_ms``。
"""

DRILL_FORBIDDEN_TABLES = frozenset(
    {
        "events",
        "orders",
        "positions",
        "algo_orders",
        "unknown_order_intents",
        "decision_checkpoints",
        "demo_risk_days",
        "ledger_orders",
        "ledger_fills",
        "ledger_positions",
        "ledger_marks",
        "ledger_funding",
    }
)
"""真实运行库/V4 旧库的表名；出现任意一个就说明不是专用演练库。"""

DRILL_FORBIDDEN_PATH_PARTS = frozenset(
    {"sealed", "backup", "backups", "original", "production", "prod", "release"}
)
DRILL_FORBIDDEN_FILE_NAMES = frozenset(
    {"orders.sqlite3", "market.sqlite3", "ledger.sqlite3", "trade_ledger.sqlite3"}
)

_ENGINE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS v42_engine_run ("
    "run_id TEXT PRIMARY KEY, started_ms INTEGER NOT NULL, mode TEXT NOT NULL, "
    "adapter TEXT NOT NULL, note TEXT)",
    "CREATE TABLE IF NOT EXISTS v42_engine_round ("
    "round_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, "
    "cycle_id TEXT NOT NULL, bar_ms INTEGER NOT NULL, attempt INTEGER NOT NULL, "
    "stage TEXT NOT NULL, ok INTEGER NOT NULL, error_class TEXT, detail_json TEXT, "
    "started_ms INTEGER NOT NULL, finished_ms INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS v42_engine_round_run "
    "ON v42_engine_round(run_id, attempt)",
    "CREATE TABLE IF NOT EXISTS v42_engine_evidence ("
    "evidence_id TEXT PRIMARY KEY, kind TEXT NOT NULL, created_ms INTEGER NOT NULL, "
    "payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS v42_monitor (id INTEGER PRIMARY KEY, payload TEXT)",
)


class EngineError(RuntimeError):
    """集成层自身的错误基类。"""


class EngineInterfaceError(EngineError, ValueError):
    """同伴模块返回了与约定不符的数据结构。

    继承 ``ValueError`` 是有意的：Supervisor 的错误分级会把 ValueError 归入
    契约故障并硬冻结，而不是当成可退避的网络故障。
    """


class DrillDatabaseError(EngineError, PermissionError):
    """调用方传入的不是专用离线演练库；拒绝在其上演练解锁。"""


# ---------------------------------------------------------------------------
# 小工具：脱敏、时间、指纹
# ---------------------------------------------------------------------------


def hour_start(ms: int) -> int:
    """返回毫秒时间戳所在整点。"""
    return (int(ms) // HOUR_MS) * HOUR_MS


def _sanitize(value: object, limit: int = 300) -> str:
    text = value if isinstance(value, str) else str(value)
    if _policy_sanitize is not None:
        return str(_policy_sanitize(text, limit=limit))
    return text if len(text) <= limit else text[:limit] + "...[截断]"


def _jsonable(value: Any, depth: int = 0) -> Any:
    """把任意对象转成可 JSON 序列化的结构，并截断过深嵌套。"""
    if depth > 6:
        return "..."
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item, depth + 1) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _fingerprint(local: Any, remote: Any, events: Sequence[Any]) -> str:
    """输入指纹只取 16 位十六进制，避免被密钥扫描规则误当成密钥哈希。"""
    canonical = json.dumps(
        [local, remote, list(events)],
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _iso(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(ms / 1000))


def _error_code(error: BaseException) -> str | None:
    for attribute in ("winerror", "errno", "code", "status"):
        value = getattr(error, attribute, None)
        if value is not None:
            return str(value)
    return None


# ---------------------------------------------------------------------------
# 账户适配器
# ---------------------------------------------------------------------------


def _accepts_keyword(function: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):  # 内建函数或 C 扩展没有可读签名
        return False
    if name in parameters:
        return True
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _snapshot_method(adapter: Any) -> Callable[..., Any]:
    method = getattr(adapter, "snapshot", None)
    if not callable(method):
        raise EngineInterfaceError(
            "账户适配器必须提供 snapshot(now_ms, *, read_only=False)"
        )
    return method


def _split_snapshot(payload: Any) -> tuple[Any, Any, list[Any]]:
    """把适配器返回值规范成 (local, remote, events)。"""
    if isinstance(payload, Mapping):
        if "local" not in payload or "remote" not in payload:
            raise EngineInterfaceError(
                "适配器快照必须是 (local, remote) 二元组，或含 local/remote 键的映射"
            )
        events = payload.get("events") or []
        return payload["local"], payload["remote"], _event_list(events)
    if isinstance(payload, (tuple, list)) and len(payload) in (2, 3):
        events = payload[2] if len(payload) == 3 else []
        return payload[0], payload[1], _event_list(events)
    raise EngineInterfaceError(
        "适配器快照必须是 (local, remote) 二元组，或含 local/remote 键的映射"
    )


def _event_list(events: Any) -> list[Any]:
    if isinstance(events, (list, tuple)):
        return list(events)
    raise EngineInterfaceError("适配器快照的 events 必须是列表")


class OfflineSyntheticAdapter:
    """离线合成账户适配器：只读、无凭据、按计划注入断网。

    ``plan`` 里的每个元素代表一次抓取尝试：``None`` 或 ``"ok"`` 表示成功，
    其它值若是异常实例则原样抛出，否则包装成 ``ConnectionError``。计划耗尽
    后全部成功。每次调用都记录在 ``calls`` 里，供证据断言“断网期间只读”。
    """

    name = "offline-synthetic"

    def __init__(
        self,
        *,
        plan: Sequence[Any] | None = None,
        provider: Callable[[], Any] | None = None,
    ) -> None:
        self._plan = list(plan or [])
        self._cursor = 0
        self._provider = provider or sample_snapshots
        self.calls: list[dict[str, Any]] = []

    def snapshot(
        self, now_ms: int, *, read_only: bool = False
    ) -> Mapping[str, Any] | tuple[Any, Any]:
        record: dict[str, Any] = {
            "now_ms": int(now_ms),
            "read_only": bool(read_only),
            "ok": False,
            "error": None,
        }
        self.calls.append(record)
        if self._cursor < len(self._plan):
            marker = self._plan[self._cursor]
            self._cursor += 1
            if marker is not None and marker != "ok":
                error = (
                    marker
                    if isinstance(marker, BaseException)
                    else ConnectionError(str(marker))
                )
                record["error"] = type(error).__name__
                raise error
        local, remote = self._provide()
        record["ok"] = True
        return {"local": local, "remote": remote, "events": []}

    def _provide(self) -> tuple[Any, Any]:
        value = self._provider()
        if isinstance(value, Mapping):
            return value["local"], value["remote"]
        local, remote = value
        return local, remote


# ---------------------------------------------------------------------------
# 对账结果规范化与摘要
# ---------------------------------------------------------------------------


def _normalize_reconcile(result: Any) -> dict[str, Any]:
    if not isinstance(result, Mapping):
        raise EngineInterfaceError("Reconciler.reconcile 必须返回映射")
    status = str(result.get("status", "")).strip().lower()
    if status not in RECONCILE_STATUSES:
        raise EngineInterfaceError(f"未知对账状态: {status!r}")
    differences = result.get("differences") or []
    if isinstance(differences, Mapping):
        differences = [differences]
    if not isinstance(differences, (list, tuple)):
        raise EngineInterfaceError("对账差异必须是列表")
    return {"status": status, "differences": list(differences)}


def _format_difference(item: Any) -> str:
    """把差异行压成看板可直接显示的一行字符串，两边原值都保留。"""
    if isinstance(item, Mapping):
        parts: list[str] = []
        for key in ("code", "field", "key"):
            value = item.get(key)
            if value not in (None, ""):
                parts.append(str(value))
                break
        for key in ("kind", "local", "remote", "exchange", "detail", "blocking"):
            value = item.get(key)
            if value not in (None, ""):
                parts.append(f"{key}={value}")
        text = (
            "; ".join(parts)
            if parts
            else json.dumps(_jsonable(item), ensure_ascii=False, sort_keys=True)
        )
    else:
        text = str(item)
    return _sanitize(text)


def protection_summary(remote: Any) -> str:
    """从远端快照生成一行保护单摘要；无法识别时如实标注。"""
    if not isinstance(remote, Mapping):
        return "protection=unverified"
    algos = remote.get("algos")
    if isinstance(algos, (list, tuple)):
        live = [
            item
            for item in algos
            if isinstance(item, Mapping) and str(item.get("state")).lower() == "live"
        ]
        reduced = sum(
            1
            for item in live
            if item.get("reduce_only") in (True, 1, "true", "True", "1")
        )
        triggers = sorted(
            {
                str(item.get("sl_trigger_px"))
                for item in live
                if item.get("sl_trigger_px")
            }
        )
        return (
            f"algos={len(algos)};live={len(live)};reduce_only={reduced};"
            f"triggers={','.join(triggers) or 'none'}"
        )
    for key in ("protection", "protective_orders", "stop_orders"):
        if key in remote and remote[key] is not None:
            value = remote[key]
            if isinstance(value, (list, tuple)):
                return f"{key}=count:{len(value)}"
            if isinstance(value, Mapping):
                view = ";".join(
                    f"{name}={value[name]}"
                    for name in sorted(value, key=str)
                    if isinstance(value[name], (str, int, float, bool))
                )
                return _sanitize(f"{key}={view}") if view else f"{key}=present"
            return _sanitize(f"{key}={value}")
    return "protection=unverified"


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------


class OfflineEngine:
    """单进程、单写入者的离线小时循环。"""

    def __init__(
        self,
        db: sqlite3.Connection,
        adapter: Any | None = None,
        *,
        test_mode: bool = True,
        clock: Callable[[], float] = time.time,
        run_label: str = "offline",
        supervisor: Supervisor | None = None,
        reconciler: Reconciler | None = None,
    ) -> None:
        if not isinstance(db, sqlite3.Connection):
            raise TypeError("db 必须是 sqlite3.Connection")
        self.db = db
        self.adapter = adapter if adapter is not None else OfflineSyntheticAdapter()
        self.test_mode = bool(test_mode)
        self.clock = clock
        self._ensure_schema()
        self.run_id = f"{run_label}-{uuid.uuid4().hex[:12]}"
        self.supervisor = supervisor or Supervisor(db, test_mode=self.test_mode)
        self.reconciler = reconciler or Reconciler(db)
        self._attempt = 0
        self._offline = False
        self._protection = "protection=unverified"
        self._alerts: list[str] = []
        self._decision_by_bar: dict[int, str | None] = {}
        self._last_projection: dict[str, Any] | None = None
        self._last_projection_args: dict[str, Any] | None = None
        self.journal_calls = 0
        self.sent_total = 0
        self.journal_results: list[dict[str, Any]] = []
        self.rounds: list[dict[str, Any]] = []
        self.last_reconcile: dict[str, Any] | None = None
        self.last_input_fingerprint: str | None = None
        self.last_remote: Any = None
        self._record_run()

    # -- 持久化 ---------------------------------------------------------

    def _ensure_schema(self) -> None:
        for statement in _ENGINE_SCHEMA:
            self.db.execute(statement)
        self.db.commit()

    def _record_run(self) -> None:
        name = str(getattr(self.adapter, "name", type(self.adapter).__name__))
        self.db.execute(
            "INSERT INTO v42_engine_run (run_id, started_ms, mode, adapter, note) "
            "VALUES (?, ?, 'offline', ?, ?)",
            (self.run_id, int(self.clock() * 1000), _sanitize(name, 80), ""),
        )
        self.db.commit()

    def _record_round(
        self,
        *,
        cycle_id: str,
        stage: str,
        ok: bool,
        bar_ms: int,
        attempt: int,
        started_ms: int,
        finished_ms: int,
        error: BaseException | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] | None = None
        error_class: str | None = None
        if error is not None:
            error_class = type(error).__name__
            payload = {
                "type": error_class,
                "code": _error_code(error),
                "message": _sanitize(error),
            }
        elif detail:
            payload = _jsonable(dict(detail))
        self.db.execute(
            "INSERT INTO v42_engine_round "
            "(run_id, cycle_id, bar_ms, attempt, stage, ok, error_class, "
            "detail_json, started_ms, finished_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.run_id,
                cycle_id,
                int(bar_ms),
                int(attempt),
                stage,
                1 if ok else 0,
                error_class,
                json.dumps(payload, ensure_ascii=False)
                if payload is not None
                else None,
                int(started_ms),
                int(finished_ms),
            ),
        )
        self.db.commit()

    # -- 看板投影 -------------------------------------------------------

    def _alert(self, code: str) -> None:
        if code not in self._alerts:
            self._alerts.append(code)

    def _engine_reasons(self) -> list[str]:
        reasons: list[str] = []
        if self._offline:
            reasons.append("engine:offline")
            reasons.append("engine:read_only_reconnect")
        for item in self._journal_freeze_reasons():
            reasons.append(item)
        return reasons

    def _journal_freeze_reasons(self) -> list[str]:
        try:
            freezes = journal_module.Journal(self.db).active_freezes()
        except Exception:  # noqa: BLE001 - 看板投影不能因附加信息失败
            return []
        reasons: list[str] = []
        for item in freezes:
            code = item.get("reason_code") if isinstance(item, Mapping) else None
            if code:
                reasons.append(f"engine:journal_freeze:{code}")
        return reasons

    def _scenario_results(self) -> list[dict[str, Any]]:
        try:
            row = self.db.execute(
                "SELECT payload FROM v42_engine_evidence "
                "WHERE kind = 'exercise_cycle' ORDER BY created_ms DESC, rowid DESC "
                "LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            return []
        if row is None:
            return []
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            return []
        results = []
        for assertion in data.get("assertions", []):
            if isinstance(assertion, Mapping):
                results.append(
                    {
                        "name": assertion.get("name"),
                        "passed": bool(assertion.get("passed")),
                    }
                )
        return results

    def _protection_text(self) -> str:
        if self._offline:
            return f"{self._protection};connection=offline"
        return self._protection

    def _project(
        self,
        *,
        cycle_id: str,
        bar_ms: int,
        status: Mapping[str, Any],
        decision_id: str | None,
        now_ms: int,
        updated_ms: int | None = None,
    ) -> dict[str, Any]:
        """写入 v42_monitor(id=1)。

        ``updated_ms`` 是投影写入的真实时刻（看板据此计算数据年龄），
        ``market_ms`` 才是本轮使用的合成小时键；两者分开可以避免演练的
        固定合成时刻让看板误判“数据很旧/很新”。
        """
        reconcile = status.get("reconcile") or {}
        reconciliation = str(reconcile.get("status") or "pending").lower()
        if reconciliation not in RECONCILE_STATUSES:
            reconciliation = "pending"
        differences = [
            _format_difference(item) for item in (reconcile.get("differences") or [])
        ]
        reasons = [_sanitize(item) for item in (status.get("reasons") or [])]
        for extra in self._engine_reasons():
            if extra not in reasons:
                reasons.append(extra)
        heartbeat = status.get("heartbeat") or {}
        heartbeat_at = heartbeat.get("at")
        heartbeat_ms = (
            int(float(heartbeat_at) * 1000) if heartbeat_at is not None else int(now_ms)
        )
        payload: dict[str, Any] = {
            "mode": "offline",
            "updated_ms": int(self.clock() * 1000)
            if updated_ms is None
            else int(updated_ms),
            "heartbeat_ms": heartbeat_ms,
            "market_ms": int(bar_ms),
            "state": str(status.get("state") or "RECOVERY"),
            "blocked": bool(status.get("blocked", True)),
            "reasons": reasons,
            "reconciliation": reconciliation,
            "differences": differences,
            "protection": self._protection_text(),
            "alerts": list(self._alerts),
            "scenario_results": self._scenario_results(),
            "cycle_id": cycle_id,
            "decision_id": decision_id,
        }
        _validate_monitor(payload)
        self.db.execute(
            "INSERT INTO v42_monitor (id, payload) VALUES (?, ?) "
            "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
            (MONITOR_ID, json.dumps(payload, ensure_ascii=False)),
        )
        self.db.commit()
        self._last_projection = payload
        self._last_projection_args = {
            "cycle_id": cycle_id,
            "bar_ms": bar_ms,
            "status": dict(status),
            "decision_id": decision_id,
            "now_ms": now_ms,
        }
        return payload

    def publish_monitor(self) -> dict[str, Any] | None:
        """用最近一轮的状态重新投影，刷新 scenario_results 等派生字段。"""
        if self._last_projection_args is None:
            return None
        return self._project(**self._last_projection_args)

    # -- 单轮 -----------------------------------------------------------

    def run_round(
        self,
        *,
        now_ms: int | None = None,
        bar_ms: int | None = None,
    ) -> dict[str, Any]:
        """跑一轮“抓取 → 全量对账 → 许可 → 模拟开仓 → 投影”。"""
        now_ms = int(self.clock() * 1000) if now_ms is None else int(now_ms)
        bar_ms = hour_start(now_ms) if bar_ms is None else int(bar_ms)
        hour = hour_start(bar_ms)
        self._attempt += 1
        attempt = self._attempt
        cycle_id = f"{self.run_id}-{bar_ms}-{attempt:02d}"
        self._alerts = []
        self.supervisor.heartbeat()
        read_only = self._offline
        stage = "reconnect_probe" if read_only else "account_snapshot"
        result: dict[str, Any] = {
            "run_id": self.run_id,
            "cycle_id": cycle_id,
            "bar_ms": bar_ms,
            "now_ms": now_ms,
            "attempt": attempt,
            "stage": stage,
            "read_only": read_only,
            "status": "offline",
            "state": "RECOVERY",
            "blocked": True,
            "can_open": False,
            "reconciliation": "pending",
            "differences": [],
            "decision_id": None,
            "sent": 0,
            "journal_status": None,
            "journal_called": False,
            "error": None,
            "monitor": None,
        }
        method = _snapshot_method(self.adapter)
        try:
            if _accepts_keyword(method, "read_only"):
                payload = method(now_ms, read_only=read_only)
            else:
                payload = method(now_ms)
        except Exception as error:  # noqa: BLE001 - 依赖故障须分级后继续探测
            return self._offline_round(
                error=error,
                result=result,
                stage=stage,
                cycle_id=cycle_id,
                bar_ms=bar_ms,
                attempt=attempt,
                now_ms=now_ms,
            )

        local, remote, events = _split_snapshot(payload)
        self._offline = False
        self.last_remote = remote
        self._protection = protection_summary(remote)
        self.last_input_fingerprint = _fingerprint(local, remote, events)
        self._alert("reconnect_readonly" if read_only else "round_online")
        reconcile_result = self.reconciler.reconcile(
            local,
            remote,
            events,
            batch_id=f"rc-{cycle_id}",
            now_ms=now_ms,
        )
        normalized = _normalize_reconcile(reconcile_result)
        self.last_reconcile = normalized
        self.supervisor.reconcile(normalized)
        self._record_round(
            cycle_id=cycle_id,
            stage="reconcile",
            ok=True,
            bar_ms=bar_ms,
            attempt=attempt,
            started_ms=now_ms,
            finished_ms=now_ms,
            detail={
                "status": normalized["status"],
                "difference_count": len(normalized["differences"]),
                "difference_codes": _jsonable(reconcile_result.get("difference_codes")),
                "input_fingerprint": self.last_input_fingerprint,
                "batch_id": _sanitize(reconcile_result.get("batch_id", ""), 64),
            },
        )
        approved = (
            bool(self.supervisor.can_open()) and normalized["status"] == "matched"
        )
        decision_id, sent, journal_status, journal_error = self._journal_step(
            approved=approved,
            hour=hour,
            bar_ms=bar_ms,
            attempt=attempt,
            cycle_id=cycle_id,
            now_ms=now_ms,
        )
        status = self.supervisor.status()
        if approved:
            self.supervisor.mark_success()
        monitor = self._project(
            cycle_id=cycle_id,
            bar_ms=bar_ms,
            status=status,
            decision_id=decision_id,
            now_ms=now_ms,
        )
        result.update(
            {
                "status": normalized["status"],
                "state": status["state"],
                "blocked": bool(status["blocked"]),
                "can_open": approved,
                "journal_called": approved,
                "reconciliation": monitor["reconciliation"],
                "differences": monitor["differences"],
                "decision_id": decision_id,
                "sent": sent,
                "journal_status": journal_status,
                "error": journal_error,
                "monitor": monitor,
            }
        )
        self.rounds.append(result)
        return result

    def _offline_round(
        self,
        *,
        error: BaseException,
        result: dict[str, Any],
        stage: str,
        cycle_id: str,
        bar_ms: int,
        attempt: int,
        now_ms: int,
    ) -> dict[str, Any]:
        self._offline = True
        self._alert("network_down")
        self._record_round(
            cycle_id=cycle_id,
            stage=stage,
            ok=False,
            bar_ms=bar_ms,
            attempt=attempt,
            started_ms=now_ms,
            finished_ms=now_ms,
            error=error,
        )
        # 依赖故障统一记在 account_snapshot 阶段，便于“连续依赖故障”的退避计数。
        self.supervisor.failure("account_snapshot", error)
        status = self.supervisor.status()
        decision_id = self._decision_by_bar.get(bar_ms)
        monitor = self._project(
            cycle_id=cycle_id,
            bar_ms=bar_ms,
            status=status,
            decision_id=decision_id,
            now_ms=now_ms,
        )
        result.update(
            {
                "state": status["state"],
                "blocked": bool(status["blocked"]),
                "can_open": False,
                "reconciliation": monitor["reconciliation"],
                "differences": monitor["differences"],
                "decision_id": decision_id,
                "sent": 0,
                "journal_status": None,
                "error": f"{type(error).__name__}: {_sanitize(error)}",
                "monitor": monitor,
            }
        )
        self.rounds.append(result)
        return result

    # -- 审批后只调用 Journal 的模拟开仓 -------------------------------

    def _journal_step(
        self,
        *,
        approved: bool,
        hour: int,
        bar_ms: int,
        attempt: int,
        cycle_id: str,
        now_ms: int,
    ) -> tuple[str | None, int, str | None, str | None]:
        if not approved:
            # 核验未通过（含旧锁、差异、恢复态、断网）时绝不调用 Journal：
            # 不准备意图、不写发送日志、不产生决策号，只留审计行。
            self._alert("journal_skipped")
            self._record_round(
                cycle_id=cycle_id,
                stage="journal_skipped",
                ok=True,
                bar_ms=bar_ms,
                attempt=attempt,
                started_ms=now_ms,
                finished_ms=now_ms,
                detail={"reason": "verification_not_passed"},
            )
            return self._decision_by_bar.get(bar_ms), 0, None, None
        decision_now = max(hour + JOURNAL_DECISION_OFFSET_MS, int(bar_ms))
        try:
            outcome = journal_module.demo_cycle(
                self.db,
                can_open=approved,
                bar_ms=bar_ms,
                now_ms=decision_now,
            )
        except Exception as error:  # noqa: BLE001 - 写账失败转恢复，不让看板失去投影
            self.supervisor.failure("journal", error)
            self._alert("journal_error")
            self._record_round(
                cycle_id=cycle_id,
                stage="journal",
                ok=False,
                bar_ms=bar_ms,
                attempt=attempt,
                started_ms=now_ms,
                finished_ms=now_ms,
                error=error,
            )
            return (
                self._decision_by_bar.get(bar_ms),
                0,
                "ERROR",
                f"{type(error).__name__}: {_sanitize(error)}",
            )
        if not isinstance(outcome, Mapping):
            raise EngineInterfaceError("journal.demo_cycle 必须返回映射")
        decision_id = outcome.get("decision_id")
        if not decision_id:
            raise EngineInterfaceError("journal.demo_cycle 缺少 decision_id")
        decision_id = str(decision_id)
        sent = int(outcome.get("sent") or 0)
        journal_status = str(outcome.get("status") or "")
        self.journal_calls += 1
        self.sent_total += sent
        self._decision_by_bar[bar_ms] = decision_id
        self.journal_results.append(
            {
                "cycle_id": cycle_id,
                "decision_id": decision_id,
                "status": journal_status,
                "sent": sent,
                "cl_ord_id": outcome.get("cl_ord_id"),
                "reason": outcome.get("reason"),
            }
        )
        self._record_round(
            cycle_id=cycle_id,
            stage="journal",
            ok=True,
            bar_ms=bar_ms,
            attempt=attempt,
            started_ms=now_ms,
            finished_ms=now_ms,
            detail={
                "decision_id": decision_id,
                "status": journal_status,
                "sent": sent,
                "approved": approved,
            },
        )
        if sent:
            self._alert("open_sent")
        elif journal_status == "BLOCKED":
            self._alert("journal_blocked")
        else:
            self._alert("same_hour_dedupe")
        return decision_id, sent, journal_status, None

    # -- 循环 -----------------------------------------------------------

    def run_loop(
        self,
        *,
        cycles: int = 1,
        start_ms: int | None = None,
        step_ms: int = HOUR_MS,
        sleep: Callable[[float], None] | None = None,
    ) -> list[dict[str, Any]]:
        """按小时推进的循环；``sleep=None`` 时只推进合成时间，不阻塞。"""
        count = int(cycles)
        if count < 1:
            raise ValueError("cycles 必须 >= 1")
        base = int(self.clock() * 1000) if start_ms is None else int(start_ms)
        results: list[dict[str, Any]] = []
        for index in range(count):
            moment = base + index * int(step_ms)
            results.append(self.run_round(now_ms=moment, bar_ms=hour_start(moment)))
            if sleep is not None and index + 1 < count:
                sleep(int(step_ms) / 1000.0)
        return results


# ---------------------------------------------------------------------------
# 看板契约校验与读取
# ---------------------------------------------------------------------------


def _validate_monitor(payload: Mapping[str, Any]) -> None:
    keys = tuple(payload)
    if keys != MONITOR_KEYS:
        raise EngineError(f"v42_monitor 字段不符：{keys!r}")
    checks = (
        ("mode", isinstance(payload["mode"], str)),
        ("updated_ms", isinstance(payload["updated_ms"], int)),
        ("heartbeat_ms", isinstance(payload["heartbeat_ms"], int)),
        (
            "market_ms",
            payload["market_ms"] is None or isinstance(payload["market_ms"], int),
        ),
        ("state", isinstance(payload["state"], str)),
        ("blocked", isinstance(payload["blocked"], bool)),
        ("reasons", isinstance(payload["reasons"], list)),
        ("reconciliation", payload["reconciliation"] in RECONCILE_STATUSES),
        ("differences", isinstance(payload["differences"], list)),
        ("protection", isinstance(payload["protection"], str)),
        ("alerts", isinstance(payload["alerts"], list)),
        ("scenario_results", isinstance(payload["scenario_results"], list)),
        ("cycle_id", isinstance(payload["cycle_id"], str)),
        (
            "decision_id",
            payload["decision_id"] is None or isinstance(payload["decision_id"], str),
        ),
    )
    for name, ok in checks:
        if not ok:
            raise EngineError(f"v42_monitor 字段 {name} 类型不符")
    for name in ("reasons", "differences", "alerts"):
        if not all(isinstance(item, str) for item in payload[name]):
            raise EngineError(f"v42_monitor 字段 {name} 必须全是字符串")


def read_monitor(db: sqlite3.Connection) -> dict[str, Any] | None:
    """独立看板的最小读取接口：只读 id=1 一行。

    看板可能先于引擎打开数据库，表不存在时返回 ``None`` 而不是报错。
    """
    try:
        row = db.execute(
            "SELECT payload FROM v42_monitor WHERE id = ?", (MONITOR_ID,)
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError) as error:
        raise EngineError("v42_monitor 载荷不是合法 JSON") from error


# ---------------------------------------------------------------------------
# 演练：旧锁 → 批准 → 开仓 → 三次掉线 → 只读重连 → 同小时去重
# ---------------------------------------------------------------------------


def _main_db_path(db: sqlite3.Connection) -> str | None:
    try:
        rows = db.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        if str(row[1]) == "main":
            return str(row[2]) or None
    return None


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    rows = db.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(row[1]) for row in rows}


def _assert_drill_database(db: sqlite3.Connection) -> None:
    """拒绝在真实运行库或 V4 旧库上演练解锁。

    三条硬校验都只读：路径、真实表名、已有冻结锁的来源。任一命中即抛
    ``DrillDatabaseError``（同时是 ``PermissionError``），并且不写任何东西。
    """
    path = _main_db_path(db)
    if path:
        parts = {part.lower() for part in Path(path).parts}
        name = Path(path).name.lower()
        if parts & DRILL_FORBIDDEN_PATH_PARTS or name in DRILL_FORBIDDEN_FILE_NAMES:
            raise DrillDatabaseError(
                f"exercise_cycle 只允许专用离线演练库；路径被拒绝: {path}"
            )
    tables = {
        str(row[0])
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    forbidden = sorted(tables & DRILL_FORBIDDEN_TABLES)
    if forbidden:
        raise DrillDatabaseError(
            "exercise_cycle 只允许专用离线演练库；检测到真实运行表: "
            + ", ".join(forbidden)
        )
    if "safety_latches" in tables:
        columns = _table_columns(db, "safety_latches")
        if "latch_id" in columns or "id" not in columns:
            raise DrillDatabaseError(
                "safety_latches 是真实旧库结构，拒绝在其上演练解锁"
            )
        rows = db.execute(
            "SELECT reason FROM safety_latches WHERE CAST(active AS INTEGER) = 1"
        ).fetchall()
        for row in rows:
            reason = str(row[0] or "")
            if not reason.startswith(DRILL_LATCH_PREFIX):
                raise DrillDatabaseError(
                    "safety_latches 中存在真实旧锁，拒绝自动解除: " + _sanitize(reason)
                )
    if "v42_freeze_latches" in tables:
        rows = db.execute(
            "SELECT reason, inherited FROM v42_freeze_latches WHERE active = 1"
        ).fetchall()
        for row in rows:
            reason = str(row[0] or "")
            inherited = int(row[1] or 0)
            if not inherited or not reason.startswith(DRILL_LATCH_PREFIX):
                raise DrillDatabaseError(
                    "v42_freeze_latches 中存在非演练冻结锁，拒绝演练解锁: "
                    + _sanitize(reason)
                )


def _check(
    assertions: list[dict[str, Any]], name: str, condition: bool, detail: Any
) -> None:
    assertions.append(
        {"name": name, "passed": bool(condition), "detail": _jsonable(detail)}
    )


def _ensure_legacy_latch(db: sqlite3.Connection, created_ms: int) -> bool:
    """保证演练库里至少有一把“上一版本留下的 active 旧锁”。

    已有未解除的继承锁时直接复用；否则往旧表 ``safety_latches`` 追加一条
    带 ``DRILL_LATCH_PREFIX`` 前缀的 ``demo_daily_loss_limit`` 记录，让新启动的
    Supervisor 通过继承路径接管。前缀既保留 “loss” 触发的硬冻结语义，又能让
    ``_assert_drill_database`` 区分演练锁与真实旧锁。
    """
    db.execute(
        "CREATE TABLE IF NOT EXISTS safety_latches ("
        "id INTEGER PRIMARY KEY, reason TEXT, active INTEGER, created_at TEXT)"
    )
    table = db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'v42_freeze_latches'"
    ).fetchone()
    active = 0
    if table is not None:
        row = db.execute(
            "SELECT COUNT(*) FROM v42_freeze_latches WHERE active = 1 AND inherited = 1"
        ).fetchone()
        active = int(row[0]) if row else 0
    if active:
        db.commit()
        return False
    db.execute(
        "INSERT INTO safety_latches (reason, active, created_at) VALUES (?, 1, ?)",
        (LEGACY_LATCH_REASON, _iso(created_ms)),
    )
    db.commit()
    return True


def _table_count(db: sqlite3.Connection, table: str) -> int:
    row = db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
    return int(row[0]) if row else 0


def _safe_table_count(db: sqlite3.Connection, table: str) -> int:
    exists = db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return _table_count(db, table) if exists is not None else 0


def _failure_totals(db: sqlite3.Connection) -> dict[str, int]:
    exists = db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'v42_failures'"
    ).fetchone()
    if exists is None:
        return {}
    rows = db.execute(
        "SELECT retry_class, COUNT(*) FROM v42_failures GROUP BY retry_class"
    ).fetchall()
    return {str(row[0]): int(row[1]) for row in rows}


def _store_evidence(
    db: sqlite3.Connection,
    evidence_id: str,
    payload: Mapping[str, Any],
    created_ms: int,
) -> None:
    db.execute(
        "INSERT OR REPLACE INTO v42_engine_evidence "
        "(evidence_id, kind, created_ms, payload) VALUES (?, 'exercise_cycle', ?, ?)",
        (
            evidence_id,
            int(created_ms),
            json.dumps(_jsonable(payload), ensure_ascii=False),
        ),
    )
    db.commit()


def _pick_drill_hour(db: sqlite3.Connection, now_ms: int) -> int:
    """选一个尚未产生决策的小时作为演练小时。

    同一演练库可以反复演练：若当前小时已有决策（上一次演练或合成周期），
    就向前找一个空小时。所有轮次仍固定在该小时的 30–35 秒，与当前分钟无关。
    """
    tables = {
        str(row[0])
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    bar = hour_start(now_ms)
    if "v42_decision" not in tables:
        return bar
    for offset in range(24):
        candidate = bar - offset * HOUR_MS
        row = db.execute(
            "SELECT COUNT(*) FROM v42_decision WHERE hour_key = ?", (candidate,)
        ).fetchone()
        if not row or int(row[0]) == 0:
            return candidate
    raise DrillDatabaseError("演练库最近 24 小时都已有决策，请换一个专用演练库")


def exercise_cycle(db: sqlite3.Connection) -> dict:
    """在专用演练库上跑完整离线循环，返回证据与断言。

    演练顺序与草案 §2 的事故推演一致：旧锁必须阻断并逐锁人工批准；获批后
    同一小时只开一次；随后连续三次掉线只按依赖故障退避、不发送；第四次
    只读探测重连，全量对账匹配后再调用 Journal，仍因同小时唯一决策而零补单。

    两个硬约束：

    * 所有轮次使用“整点 + 固定秒数”的合成时刻（``DRILL_ROUND_OFFSETS_MS``），
      Journal 决策时钟固定在整点后 2 分钟，与当前运行分钟无关，不会误判过期。
    * 只接受专用离线演练库；真实运行库、V4 旧库、真实旧锁或非演练冻结锁
      一律拒绝（见 ``_assert_drill_database``），绝不在真实库上演练解锁。
    """
    _assert_drill_database(db)
    started_ms = int(time.time() * 1000)
    bar_ms = _pick_drill_hour(db, started_ms)
    round_ms = [bar_ms + offset for offset in DRILL_ROUND_OFFSETS_MS]
    assertions: list[dict[str, Any]] = []
    created_legacy = _ensure_legacy_latch(db, bar_ms)
    engine = OfflineEngine(
        db, OfflineSyntheticAdapter(), test_mode=True, run_label="exercise"
    )
    # 同一演练库可重跑：所有计数用“本轮增量”，避免把上一轮的数据算进来。
    baseline_rows = {
        name: _safe_table_count(db, name)
        for name in ("v42_decision", "v42_intent", "v42_fill")
    }
    baseline_failures = _failure_totals(db)
    _check(
        assertions,
        "fixed_intra_hour_clock",
        all(
            0 <= moment - bar_ms < int(journal_module.DECISION_VALID_MS)
            for moment in round_ms
        )
        and bar_ms + JOURNAL_DECISION_OFFSET_MS
        < bar_ms + int(journal_module.DECISION_VALID_MS),
        {
            "bar_ms": bar_ms,
            "round_ms": round_ms,
            "journal_decision_ms": bar_ms + JOURNAL_DECISION_OFFSET_MS,
            "decision_valid_until_ms": bar_ms + int(journal_module.DECISION_VALID_MS),
        },
    )

    # --- A. 旧锁阻断 ---------------------------------------------------
    first = engine.run_round(now_ms=round_ms[0], bar_ms=bar_ms)
    status = engine.supervisor.status()
    inherited = [
        item
        for item in status["freeze"]["latches"]
        if item.get("inherited") and item.get("latch_id")
    ]
    _check(
        assertions,
        "legacy_lock_blocks",
        bool(status["blocked"])
        and engine.supervisor.can_open() is False
        and status["freeze"]["inherited_active"] >= 1
        and status["freeze"]["auto_release_forbidden"] is True
        and first["sent"] == 0
        and first["journal_called"] is False
        and first["decision_id"] is None,
        {
            "state": status["state"],
            "blocked": status["blocked"],
            "inherited_active": status["freeze"]["inherited_active"],
            "auto_release_forbidden": status["freeze"]["auto_release_forbidden"],
            "journal_called": first["journal_called"],
            "decision_id": first["decision_id"],
            "sent": first["sent"],
            "created_legacy_row": created_legacy,
        },
    )

    # --- B. 逐锁人工批准（每把锁一枚一次性批准） -----------------------
    released: list[str] = []
    for latch in inherited:
        latch_id = str(latch["latch_id"])
        approval = engine.supervisor.grant_approval(
            "unfreeze",
            freeze_id=latch_id,
            approver="offline-owner",
            ttl_s=300,
            note="离线演练：人工复核旧锁",
        )
        if engine.supervisor.release_latch(
            latch_id, approval_id=approval, note="离线演练：逐锁解除"
        ):
            released.append(latch_id)
    after_release = engine.supervisor.status()
    _check(
        assertions,
        "legacy_lock_requires_manual_approval",
        len(released) == len(inherited)
        and after_release["freeze"]["active"] == 0
        and after_release["state"] == "RECOVERY",
        {
            "inherited": [item["latch_id"] for item in inherited],
            "released": released,
            "freeze_active": after_release["freeze"]["active"],
            "state": after_release["state"],
        },
    )

    # --- C. 获准后只调用 Journal 的模拟开仓 ---------------------------
    second = engine.run_round(now_ms=round_ms[1], bar_ms=bar_ms)
    status = engine.supervisor.status()
    _check(
        assertions,
        "approved_open_sent_once",
        second["sent"] == 1
        and second["journal_status"] == "FILLED"
        and status["state"] == "CAUTION"
        and engine.supervisor.can_open() is True
        and bool(second["decision_id"]),
        {
            "state": status["state"],
            "sent": second["sent"],
            "status": second["journal_status"],
            "decision_id": second["decision_id"],
        },
    )

    # --- D. 三次掉线 ---------------------------------------------------
    engine.adapter = OfflineSyntheticAdapter(
        plan=["synthetic drop 1", "synthetic drop 2", "synthetic drop 3"]
    )
    drops = [
        engine.run_round(now_ms=round_ms[2 + index], bar_ms=bar_ms)
        for index in range(3)
    ]
    failure_totals = _failure_totals(db)
    by_class = {
        name: int(count) - int(baseline_failures.get(name, 0))
        for name, count in failure_totals.items()
    }
    by_class.setdefault("logic", 0)
    _check(
        assertions,
        "three_offline_drops",
        len(drops) == 3
        and by_class.get("dependency") == 3
        and by_class.get("logic", 0) == 0
        and engine.supervisor.status()["freeze"]["active"] == 0
        and all(item["status"] == "offline" for item in drops)
        and all(item["state"] in {"RECOVERY", "HALT"} for item in drops),
        {
            "dependency": by_class.get("dependency"),
            "logic": by_class.get("logic", 0),
            "freeze_active": engine.supervisor.status()["freeze"]["active"],
            "states": [item["state"] for item in drops],
        },
    )
    _check(
        assertions,
        "offline_rounds_do_not_send",
        all(item["sent"] == 0 for item in drops)
        and all(item["can_open"] is False for item in drops)
        and all(item["journal_called"] is False for item in drops)
        and engine.journal_calls == 1
        and engine.sent_total == 1,
        {
            "sent": [item["sent"] for item in drops],
            "can_open": [item["can_open"] for item in drops],
            "journal_calls": engine.journal_calls,
            "sent_total": engine.sent_total,
        },
    )

    # --- E. 只读重连 + 全量对账 + 同小时去重 --------------------------
    reconnect = engine.run_round(now_ms=round_ms[5], bar_ms=bar_ms)
    adapter_calls = list(engine.adapter.calls)
    probes = [item for item in adapter_calls if item["read_only"]]
    status = engine.supervisor.status()
    _check(
        assertions,
        "read_only_reconnect",
        reconnect["read_only"] is True
        and len(probes) == 3
        and probes[-1]["ok"] is True
        and all(item["ok"] is False for item in adapter_calls[:3])
        and reconnect["status"] == "matched",
        {
            "read_only_calls": len(probes),
            "calls": [
                {"read_only": item["read_only"], "ok": item["ok"]}
                for item in adapter_calls
            ],
            "reconnect_status": reconnect["status"],
        },
    )
    _check(
        assertions,
        "reconnect_full_reconcile_matched",
        reconnect["status"] == "matched"
        and reconnect["reconciliation"] == "matched"
        and status["state"] == "CAUTION"
        and status["reconcile"]["status"] == "matched"
        and not reconnect["differences"],
        {
            "status": reconnect["status"],
            "state": status["state"],
            "differences": reconnect["differences"],
        },
    )
    dedupe = {
        "decision_rows": _safe_table_count(db, "v42_decision")
        - baseline_rows["v42_decision"],
        "intent_rows": _safe_table_count(db, "v42_intent")
        - baseline_rows["v42_intent"],
        "fill_rows": _safe_table_count(db, "v42_fill") - baseline_rows["v42_fill"],
        "first_decision_id": second["decision_id"],
        "replay_decision_id": reconnect["decision_id"],
        "replay_sent": reconnect["sent"],
        "journal_calls": engine.journal_calls,
        "sent_total": engine.sent_total,
    }
    _check(
        assertions,
        "same_hour_dedupe",
        dedupe["replay_sent"] == 0
        and dedupe["replay_decision_id"] == dedupe["first_decision_id"]
        and dedupe["decision_rows"] == 1
        and dedupe["intent_rows"] == 1
        and dedupe["fill_rows"] == 1
        and dedupe["sent_total"] == 1
        and dedupe["journal_calls"] == 2,
        dedupe,
    )
    _check(
        assertions,
        "journal_only_after_verification",
        first["journal_called"] is False
        and second["journal_called"] is True
        and reconnect["journal_called"] is True
        and all(item["journal_called"] is False for item in drops),
        {
            "blocked_round": first["journal_called"],
            "approved_round": second["journal_called"],
            "offline_rounds": [item["journal_called"] for item in drops],
            "reconnect_round": reconnect["journal_called"],
            "journal_calls": engine.journal_calls,
        },
    )

    # --- F. 审计与看板 -------------------------------------------------
    assert_rows = [
        {
            "attempt": row[0],
            "stage": row[1],
            "ok": bool(row[2]),
        }
        for row in db.execute(
            "SELECT attempt, stage, ok FROM v42_engine_round "
            "WHERE run_id = ? ORDER BY round_id",
            (engine.run_id,),
        ).fetchall()
    ]
    _check(
        assertions,
        "audit_trail_recorded",
        len(assert_rows) >= len(engine.rounds) + 2
        and {
            "account_snapshot",
            "reconnect_probe",
            "reconcile",
            "journal",
        }.issubset({row["stage"] for row in assert_rows}),
        {"rows": len(assert_rows), "rounds": len(engine.rounds), "stages": assert_rows},
    )

    monitor = engine.publish_monitor()
    _check(
        assertions,
        "monitor_contract_projected",
        monitor is not None
        and tuple(monitor) == MONITOR_KEYS
        and monitor["mode"] == "offline"
        and monitor["blocked"] is False
        and monitor["state"] == "CAUTION"
        and monitor["reconciliation"] == "matched"
        and monitor["decision_id"] == second["decision_id"]
        and monitor["market_ms"] == bar_ms
        and isinstance(monitor["differences"], list)
        and monitor["protection"].startswith("algos=")
        and isinstance(monitor["scenario_results"], list),
        {
            "state": monitor["state"] if monitor else None,
            "blocked": monitor["blocked"] if monitor else None,
            "reconciliation": monitor["reconciliation"] if monitor else None,
            "decision_id": monitor["decision_id"] if monitor else None,
        },
    )

    passed = all(item["passed"] for item in assertions)
    finished_ms = int(time.time() * 1000)
    evidence_id = f"exercise_cycle-{engine.run_id}"
    result: dict[str, Any] = {
        "scenario": "cycle",
        "kind": "exercise_cycle",
        "mode": "offline",
        "passed": passed,
        "started_ms": started_ms,
        "finished_ms": finished_ms,
        "run_id": engine.run_id,
        "bar_ms": bar_ms,
        "input_fingerprint": engine.last_input_fingerprint,
        "assertions": assertions,
        "evidence": {
            "clock": {
                "bar_ms": bar_ms,
                "round_ms": round_ms,
                "observed_ms": [
                    first["now_ms"],
                    second["now_ms"],
                    *[item["now_ms"] for item in drops],
                    reconnect["now_ms"],
                ],
                "journal_decision_ms": bar_ms + JOURNAL_DECISION_OFFSET_MS,
                "decision_valid_until_ms": bar_ms
                + int(journal_module.DECISION_VALID_MS),
            },
            "legacy_lock": {
                "created": created_legacy,
                "latches": [item["latch_id"] for item in inherited],
                "released": released,
                "blocked_state": first["state"],
                "journal_called": first["journal_called"],
                "decision_id": first["decision_id"],
            },
            "open": {
                "decision_id": second["decision_id"],
                "sent": second["sent"],
                "status": second["journal_status"],
            },
            "drops": [
                {
                    "cycle_id": item["cycle_id"],
                    "stage": item["stage"],
                    "read_only": item["read_only"],
                    "status": item["status"],
                    "state": item["state"],
                    "sent": item["sent"],
                    "journal_called": item["journal_called"],
                    "error": item["error"],
                }
                for item in drops
            ],
            "reconnect": {
                "cycle_id": reconnect["cycle_id"],
                "read_only": reconnect["read_only"],
                "status": reconnect["status"],
                "state": reconnect["state"],
                "sent": reconnect["sent"],
                "journal_called": reconnect["journal_called"],
                "decision_id": reconnect["decision_id"],
            },
            "dedupe": dedupe,
            "failures": {
                "dependency": by_class.get("dependency"),
                "logic": by_class.get("logic", 0),
                "freeze_active": engine.supervisor.status()["freeze"]["active"],
            },
            "probes": {
                "read_only_calls": len(probes),
                "failed": sum(1 for item in adapter_calls if not item["ok"]),
                "succeeded": sum(1 for item in adapter_calls if item["ok"]),
            },
        },
        "monitor": monitor,
    }
    _store_evidence(db, evidence_id, result, finished_ms)
    # scenario_results 依赖上面写入的证据，再投影一次让看板拿到本次断言摘要。
    result["monitor"] = engine.publish_monitor()
    _store_evidence(db, evidence_id, result, finished_ms)
    return result


# ---------------------------------------------------------------------------
# 便捷入口（单轮 / 按小时循环）
# ---------------------------------------------------------------------------


def run_cycle(
    db: sqlite3.Connection,
    *,
    adapter: Any | None = None,
    now_ms: int | None = None,
    bar_ms: int | None = None,
    test_mode: bool = True,
) -> dict[str, Any]:
    """单轮便捷入口；需要跨轮保持同一 Supervisor 时请直接用 OfflineEngine。"""
    engine = OfflineEngine(db, adapter, test_mode=test_mode)
    return engine.run_round(now_ms=now_ms, bar_ms=bar_ms)


def run_hourly_loop(
    db: sqlite3.Connection,
    *,
    cycles: int = 1,
    adapter: Any | None = None,
    start_ms: int | None = None,
    step_ms: int = HOUR_MS,
    sleep: Callable[[float], None] | None = None,
    test_mode: bool = True,
) -> list[dict[str, Any]]:
    """按小时推进的离线循环；``sleep`` 由调用方决定是否真的等待。"""
    engine = OfflineEngine(db, adapter, test_mode=test_mode)
    return engine.run_loop(
        cycles=cycles, start_ms=start_ms, step_ms=step_ms, sleep=sleep
    )


__all__ = [
    "HOUR_MS",
    "JOURNAL_DECISION_OFFSET_MS",
    "MONITOR_KEYS",
    "DRILL_ROUND_OFFSETS_MS",
    "OfflineEngine",
    "OfflineSyntheticAdapter",
    "EngineError",
    "EngineInterfaceError",
    "DrillDatabaseError",
    "exercise_cycle",
    "hour_start",
    "protection_summary",
    "read_monitor",
    "run_cycle",
    "run_hourly_loop",
]
