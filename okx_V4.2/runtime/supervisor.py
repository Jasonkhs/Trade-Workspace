"""V4.2 运行管理（S1）：五态、冻结锁、心跳、对账入口与离线演练。

本模块只操作调用方传入的 SQLite 连接，不访问网络、账户、密钥或原始运行
目录，也不启动、停止任何既有系统。所有表以 v42_ 为前缀；旧 safety_latches
表只读复制，不修改原表。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid

try:  # 包内导入（tests 以 runtime.supervisor 导入）
    from . import policy
except ImportError:  # 允许以顶层模块方式导入
    import policy  # type: ignore[no-redef]

FIVE_STATES = policy.FIVE_STATES

_ALLOWED_TRANSITIONS = {
    "": {"RECOVERY"},
    "RECOVERY": {"CAUTION", "HALT", "RECOVERY"},
    "CAUTION": {"NORMAL", "DELEVERAGING", "HALT", "RECOVERY"},
    "NORMAL": {"CAUTION", "DELEVERAGING", "HALT", "RECOVERY"},
    "DELEVERAGING": {"RECOVERY", "HALT"},
    "HALT": {"RECOVERY"},
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS v42_runs (
    run_id TEXT PRIMARY KEY,
    generation INTEGER NOT NULL,
    started_at REAL NOT NULL,
    heartbeat_at REAL,
    heartbeat_seq INTEGER NOT NULL DEFAULT 0,
    last_success_at REAL,
    state TEXT NOT NULL,
    test_mode INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_runtime_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state TEXT NOT NULL,
    blocked INTEGER NOT NULL DEFAULT 1,
    clock_trusted INTEGER NOT NULL DEFAULT 1,
    last_reconcile_status TEXT NOT NULL DEFAULT 'none',
    last_reconcile_batch TEXT,
    updated_at REAL NOT NULL,
    rule_version TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_state_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    from_state TEXT,
    to_state TEXT,
    reason TEXT,
    rule_version TEXT,
    evidence_json TEXT,
    approval_id TEXT,
    expires_at REAL,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS v42_freeze_latches (
    latch_id TEXT PRIMARY KEY,
    reason TEXT,
    source TEXT,
    severity TEXT,
    active INTEGER NOT NULL,
    inherited INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT,
    created_at REAL,
    released_at REAL,
    released_by TEXT,
    release_note TEXT,
    rule_version TEXT
);

CREATE TABLE IF NOT EXISTS v42_reconcile_batches (
    batch_id TEXT PRIMARY KEY,
    run_id TEXT,
    status TEXT,
    differences_json TEXT,
    started_at REAL,
    finished_at REAL,
    fingerprint TEXT,
    watermarks_json TEXT
);

CREATE TABLE IF NOT EXISTS v42_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    stage TEXT,
    retry_class TEXT,
    error_type TEXT,
    error_code TEXT,
    chain_json TEXT,
    consecutive INTEGER,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS v42_retry_state (
    stage TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL DEFAULT 0,
    consecutive_dependency INTEGER NOT NULL DEFAULT 0,
    consecutive_logic INTEGER NOT NULL DEFAULT 0,
    next_delay_s REAL NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    last_class TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS v42_alerts (
    alert_id TEXT PRIMARY KEY,
    dedup_key TEXT UNIQUE,
    accident TEXT,
    stage TEXT,
    channel TEXT,
    status TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    resends INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    payload_json TEXT,
    created_at REAL,
    last_attempt_at REAL,
    delivered_at REAL
);

CREATE TABLE IF NOT EXISTS v42_notification_channels (
    channel TEXT PRIMARY KEY,
    healthy INTEGER NOT NULL DEFAULT 1,
    failures INTEGER NOT NULL DEFAULT 0,
    last_failure_at REAL,
    last_success_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS v42_clock_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    offset_ms REAL,
    uncertainty_ms REAL,
    drift_ms REAL,
    local_wall REAL,
    monotonic REAL,
    rollback INTEGER,
    hibernation INTEGER,
    trusted INTEGER,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS v42_connection_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host TEXT,
    event TEXT,
    ok INTEGER,
    pool_size INTEGER,
    created_total INTEGER,
    reused_total INTEGER,
    failed_acquire INTEGER,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS v42_connection_pool (
    host TEXT PRIMARY KEY,
    created INTEGER NOT NULL DEFAULT 0,
    reused INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS v42_approvals (
    approval_id TEXT PRIMARY KEY,
    freeze_id TEXT,
    action TEXT,
    approver TEXT,
    expires_at REAL,
    consumed_at REAL,
    created_at REAL,
    note TEXT
);
"""

_SCENARIO_TITLES = {
    1: "连续断网三次后恢复：继续探测、逻辑错误不增、核验前零新单",
    8: "端口分配失败重复周期：依赖退避、连接存量有界",
    9: "时钟偏移/回拨/休眠/迟到响应：统一时钟校验",
    12: "伪密钥注入：日志、数据库、状态与告警明文零命中",
    14: "通知通道中断恢复：失败可见、对账继续、同阶段只补发一次",
}


class Supervisor:
    """单一交易写入者的运行管理对象。

    构造时建表、生成运行号，并把状态置为 RECOVERY；默认参数下不批准任何
    风险动作，因此 can_open() 恒为 False。只有 test_mode 的合成参数在
    全量对账匹配后才进入 CAUTION。
    """

    def __init__(self, db: sqlite3.Connection, *, test_mode: bool = False) -> None:
        if not isinstance(db, sqlite3.Connection):
            raise TypeError("db 必须是 sqlite3.Connection")
        self.db = db
        self.test_mode = bool(test_mode)
        self.policy = policy
        self.rule_version = policy.RULE_VERSION
        self.thresholds = policy.thresholds(self.test_mode)
        self.pool = policy.ConnectionBudget(self.thresholds["max_pool"])
        self._write_failed = False

        self._create_schema()
        self.run_id = f"run-{uuid.uuid4().hex[:12]}"
        self.generation = self._next_generation()
        now = time.time()
        self._exec(
            "INSERT INTO v42_runs "
            "(run_id, generation, started_at, heartbeat_at, heartbeat_seq, "
            "last_success_at, state, test_mode) "
            "VALUES (?, ?, ?, ?, 0, ?, 'RECOVERY', ?)",
            (self.run_id, self.generation, now, now, now, int(self.test_mode)),
        )

        existing = self._rows("SELECT * FROM v42_runtime_state WHERE id = 1")
        if not existing:
            self._exec(
                "INSERT INTO v42_runtime_state "
                "(id, state, blocked, clock_trusted, last_reconcile_status, "
                "last_reconcile_batch, updated_at, rule_version) "
                "VALUES (1, 'RECOVERY', 1, 1, 'none', NULL, ?, ?)",
                (now, self.rule_version),
            )
            self._record_transition("", "RECOVERY", "startup_recovery", None)
        else:
            previous = existing[0]
            last_status = previous["last_reconcile_status"]
            if last_status == "matched":
                self._exec(
                    "UPDATE v42_runtime_state SET last_reconcile_status = 'stale', "
                    "updated_at = ? WHERE id = 1",
                    (now,),
                )
            self._set_state("RECOVERY", "restart_recovery", {"previous": last_status})

        self._inherit_legacy_latches()
        self._refresh_blocked()
        self._commit()

    # --- 基础访问 -------------------------------------------------------

    def _rows(self, sql: str, params: tuple = ()) -> list[dict]:
        cursor = self.db.execute(sql, params)
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def _row(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    def _exec(self, sql: str, params: tuple = ()) -> None:
        self.db.execute(sql, params)

    def _commit(self) -> None:
        try:
            self.db.commit()
        except sqlite3.Error:
            self._write_failed = True
            raise

    def _create_schema(self) -> None:
        self.db.executescript(_SCHEMA)

    def _next_generation(self) -> int:
        row = self._row("SELECT COALESCE(MAX(generation), 0) AS n FROM v42_runs")
        return int(row["n"] if row else 0) + 1

    def _runtime(self) -> dict:
        row = self._row("SELECT * FROM v42_runtime_state WHERE id = 1")
        if row is None:  # 理论上构造后必然存在
            raise RuntimeError("运行状态未初始化")
        return row

    def _latest_run(self) -> dict:
        row = self._row("SELECT * FROM v42_runs WHERE run_id = ?", (self.run_id,))
        if row is None:
            raise RuntimeError("运行记录缺失")
        return row

    def _record_transition(
        self,
        from_state: str,
        to_state: str,
        reason: str,
        evidence: dict | None,
        approval_id: str | None = None,
        expires_at: float | None = None,
    ) -> None:
        self._exec(
            "INSERT INTO v42_state_transitions "
            "(run_id, from_state, to_state, reason, rule_version, evidence_json, "
            "approval_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.run_id,
                from_state,
                to_state,
                reason,
                self.rule_version,
                json.dumps(policy.sanitize_value(evidence or {}), ensure_ascii=False),
                approval_id,
                expires_at,
                time.time(),
            ),
        )

    def _set_state(
        self, to_state: str, reason: str, evidence: dict | None = None
    ) -> bool:
        if to_state not in FIVE_STATES:
            raise ValueError(f"未知状态：{to_state}")
        runtime = self._runtime()
        from_state = str(runtime["state"])
        if from_state == to_state:
            return False
        allowed = _ALLOWED_TRANSITIONS.get(from_state, set())
        if to_state not in allowed:
            raise RuntimeError(f"非法状态转换：{from_state} -> {to_state} ({reason})")
        self._exec(
            "UPDATE v42_runtime_state SET state = ?, blocked = ?, updated_at = ? "
            "WHERE id = 1",
            (
                to_state,
                1 if to_state in {"RECOVERY", "HALT", "DELEVERAGING"} else 0,
                time.time(),
            ),
        )
        self._exec(
            "UPDATE v42_runs SET state = ? WHERE run_id = ?", (to_state, self.run_id)
        )
        self._record_transition(from_state, to_state, reason, evidence)
        return True

    def _enter_recovery(self, reason: str, evidence: dict | None = None) -> bool:
        # 停止态不因软故障自动降级；只有人工清锁或重启核验才可转恢复。
        if self._runtime()["state"] == "HALT":
            return False
        return self._set_state("RECOVERY", reason, evidence)

    def _refresh_blocked(self) -> None:
        state = str(self._runtime()["state"])
        self._exec(
            "UPDATE v42_runtime_state SET blocked = ? WHERE id = 1",
            (1 if state in {"RECOVERY", "HALT", "DELEVERAGING"} else 0,),
        )

    # --- 旧锁继承 -------------------------------------------------------

    def _inherit_legacy_latches(self) -> int:
        table = self._row(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'safety_latches'"
        )
        if table is None:
            return 0
        info = self._rows("PRAGMA table_info('safety_latches')")
        columns = {str(item["name"]) for item in info}
        if "active" not in columns:
            return 0
        reason_column = next(
            (
                name
                for name in ("reason", "latch_reason", "reason_text", "name", "note")
                if name in columns
            ),
            None,
        )
        rows = self._rows(
            "SELECT rowid AS _legacy_rowid, * FROM safety_latches "
            "WHERE CAST(active AS INTEGER) = 1"
        )
        inherited = 0
        for row in rows:
            latch_id = f"legacy-{row['_legacy_rowid']}"
            existing = self._row(
                "SELECT latch_id FROM v42_freeze_latches WHERE latch_id = ?",
                (latch_id,),
            )
            if existing is not None:
                continue
            raw_reason = row.get(reason_column) if reason_column else None
            reason = policy.sanitize(str(raw_reason or "legacy_safety_latch"))
            severity = _severity_for_reason(reason)
            evidence = {
                "legacy_table": "safety_latches",
                "row": policy.sanitize_value(
                    {key: value for key, value in row.items() if key != "_legacy_rowid"}
                ),
            }
            self._exec(
                "INSERT INTO v42_freeze_latches "
                "(latch_id, reason, source, severity, active, inherited, "
                "evidence_json, created_at, rule_version) "
                "VALUES (?, ?, 'legacy:safety_latches', ?, 1, 1, ?, ?, ?)",
                (
                    latch_id,
                    reason,
                    severity,
                    json.dumps(evidence, ensure_ascii=False),
                    time.time(),
                    self.rule_version,
                ),
            )
            inherited += 1
            if severity == "hard" and self._runtime()["state"] != "HALT":
                self._set_state(
                    "HALT", f"inherited_freeze:{reason}", {"latch_id": latch_id}
                )
        if inherited:
            self._commit()
        return inherited

    # --- 心跳 -----------------------------------------------------------

    def heartbeat(self, at: float | None = None) -> dict:
        """记录一次心跳；默认使用本地墙钟。"""
        moment = time.time() if at is None else float(at)
        run = self._latest_run()
        seq = int(run["heartbeat_seq"]) + 1
        self._exec(
            "UPDATE v42_runs SET heartbeat_at = ?, heartbeat_seq = ? WHERE run_id = ?",
            (moment, seq, self.run_id),
        )
        self._commit()
        return {"at": moment, "seq": seq}

    def mark_success(self, at: float | None = None) -> None:
        """记录最后一次成功周期。"""
        moment = time.time() if at is None else float(at)
        self._exec(
            "UPDATE v42_runs SET last_success_at = ? WHERE run_id = ?",
            (moment, self.run_id),
        )
        self._commit()

    # --- 冻结与审批 -----------------------------------------------------

    def _active_latches(self) -> list[dict]:
        return self._rows(
            "SELECT * FROM v42_freeze_latches WHERE active = 1 ORDER BY created_at"
        )

    def _add_latch(
        self,
        reason: str,
        *,
        evidence: dict | None = None,
        severity: str | None = None,
        source: str = "supervisor",
    ) -> str:
        reason = policy.sanitize(reason)
        severity = severity or _severity_for_reason(reason)
        existing = self._row(
            "SELECT latch_id FROM v42_freeze_latches WHERE active = 1 AND reason = ?",
            (reason,),
        )
        if existing is not None:
            return str(existing["latch_id"])
        latch_id = f"latch-{uuid.uuid4().hex[:12]}"
        payload = json.dumps(policy.sanitize_value(evidence or {}), ensure_ascii=False)
        self._exec(
            "INSERT INTO v42_freeze_latches "
            "(latch_id, reason, source, severity, active, inherited, evidence_json, "
            "created_at, rule_version) VALUES (?, ?, ?, ?, 1, 0, ?, ?, ?)",
            (
                latch_id,
                reason,
                source,
                severity,
                payload,
                time.time(),
                self.rule_version,
            ),
        )
        if severity == "hard":
            self._set_state(
                "HALT", f"freeze:{reason}", {"latch_id": latch_id, "detail": evidence}
            )
        else:
            self._enter_recovery(
                f"freeze:{reason}", {"latch_id": latch_id, "detail": evidence}
            )
        return latch_id

    def freeze(self, reason: str) -> str:
        """写入持久冻结锁；不提供自动清除路径。"""
        latch_id = self._add_latch(reason)
        self._commit()
        return latch_id

    def grant_approval(
        self,
        action: str,
        *,
        freeze_id: str | None = None,
        approver: str,
        ttl_s: float = 300.0,
        note: str = "",
    ) -> str:
        """登记一次性人工批准；批准不可复用。"""
        if not str(approver or "").strip():
            raise ValueError("批准人不能为空")
        now = time.time()
        approval_id = f"appr-{uuid.uuid4().hex[:12]}"
        self._exec(
            "INSERT INTO v42_approvals "
            "(approval_id, freeze_id, action, approver, expires_at, consumed_at, "
            "created_at, note) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
            (
                approval_id,
                freeze_id,
                policy.sanitize(action),
                policy.sanitize(approver),
                now + max(1.0, float(ttl_s)),
                now,
                policy.sanitize(note),
            ),
        )
        self._commit()
        return approval_id

    def consume_approval(self, approval_id: str, at: float | None = None) -> bool:
        """消费批准；过期或已消费返回 False。"""
        moment = time.time() if at is None else float(at)
        row = self._row(
            "SELECT * FROM v42_approvals WHERE approval_id = ?", (approval_id,)
        )
        if row is None or row["consumed_at"] is not None:
            return False
        if row["expires_at"] is not None and float(row["expires_at"]) <= moment:
            return False
        self._exec(
            "UPDATE v42_approvals SET consumed_at = ? WHERE approval_id = ? "
            "AND consumed_at IS NULL",
            (moment, approval_id),
        )
        self._commit()
        return True

    def release_latch(self, latch_id: str, *, approval_id: str, note: str = "") -> bool:
        """显式人工解除单个锁；继承锁也只能走此路径。"""
        latch = self._row(
            "SELECT * FROM v42_freeze_latches WHERE latch_id = ? AND active = 1",
            (latch_id,),
        )
        if latch is None:
            raise ValueError("锁不存在或已解除")
        approval = self._row(
            "SELECT * FROM v42_approvals WHERE approval_id = ?", (approval_id,)
        )
        if approval is None:
            raise ValueError("批准不存在")
        if approval["consumed_at"] is not None:
            raise ValueError("批准已被消费")
        if (
            approval["expires_at"] is not None
            and float(approval["expires_at"]) <= time.time()
        ):
            raise ValueError("批准已过期")
        if approval["action"] not in {"unfreeze", "release_latch"}:
            raise ValueError("批准动作不匹配")
        if approval["freeze_id"] and approval["freeze_id"] != latch_id:
            raise ValueError("批准未指向该锁")
        now = time.time()
        self._exec(
            "UPDATE v42_approvals SET consumed_at = ? WHERE approval_id = ?",
            (now, approval_id),
        )
        self._exec(
            "UPDATE v42_freeze_latches SET active = 0, released_at = ?, "
            "released_by = ?, release_note = ? WHERE latch_id = ?",
            (now, approval["approver"], policy.sanitize(note), latch_id),
        )
        if not self._active_latches():
            self._set_state(
                "RECOVERY", "latches_cleared_recovery", {"latch_id": latch_id}
            )
        self._refresh_blocked()
        self._commit()
        return True

    # --- 失败、重试与连接 -----------------------------------------------

    def _retry_row(self, stage: str) -> dict | None:
        return self._row("SELECT * FROM v42_retry_state WHERE stage = ?", (stage,))

    def failure(self, stage: str, error: Exception) -> None:
        """记录一次阶段失败，按依赖/认证/契约/逻辑分级。"""
        info = policy.classify_failure(stage, error)
        retry_class = info["retry_class"]
        previous = self._retry_row(stage)
        attempts = int(previous["attempts"]) + 1 if previous else 1
        dep = int(previous["consecutive_dependency"]) if previous else 0
        logic = int(previous["consecutive_logic"]) if previous else 0
        if retry_class == policy.RETRY_DEPENDENCY:
            dep += 1
            logic = 0
        elif retry_class == policy.RETRY_LOGIC:
            logic += 1
            dep = 0
        else:
            dep = 0
            logic = 0
        delay = policy.backoff_delay(
            attempts,
            base_s=self.thresholds["retry_base_s"],
            cap_s=self.thresholds["retry_cap_s"],
            seed=f"{stage}|{retry_class}|{info['error_type']}",
        )
        now = time.time()
        consecutive = dep if retry_class == policy.RETRY_DEPENDENCY else logic
        self._exec(
            "INSERT INTO v42_failures "
            "(run_id, stage, retry_class, error_type, error_code, chain_json, "
            "consecutive, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.run_id,
                policy.sanitize(stage),
                retry_class,
                info["error_type"],
                info["error_code"],
                json.dumps(info["chain"], ensure_ascii=False),
                consecutive,
                now,
            ),
        )
        self._exec(
            "INSERT INTO v42_retry_state "
            "(stage, attempts, consecutive_dependency, consecutive_logic, "
            "next_delay_s, next_attempt_at, last_class, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(stage) DO UPDATE SET attempts = excluded.attempts, "
            "consecutive_dependency = excluded.consecutive_dependency, "
            "consecutive_logic = excluded.consecutive_logic, "
            "next_delay_s = excluded.next_delay_s, "
            "next_attempt_at = excluded.next_attempt_at, "
            "last_class = excluded.last_class, updated_at = excluded.updated_at",
            (
                stage,
                attempts,
                dep,
                logic,
                delay,
                now + delay,
                retry_class,
                now,
            ),
        )

        evidence = {
            "stage": stage,
            "retry_class": retry_class,
            "error_type": info["error_type"],
            "error_code": info["error_code"],
            "chain": info["chain"],
            "attempts": attempts,
        }
        if retry_class == policy.RETRY_DEPENDENCY:
            # 依赖故障只退避探测，不叠加持久逻辑锁。
            self._enter_recovery(f"dependency_failure:{stage}", evidence)
        elif retry_class in {policy.RETRY_AUTH, policy.RETRY_CONTRACT}:
            self._add_latch(
                f"{retry_class}_failure:{stage}", evidence=evidence, severity="hard"
            )
        elif retry_class == policy.RETRY_LOGIC:
            if logic >= int(self.thresholds["logic_freeze_after"]):
                self._add_latch(
                    f"logic_failure:{stage}", evidence=evidence, severity="hard"
                )
            else:
                self._enter_recovery(f"logic_failure:{stage}", evidence)
        else:
            self._add_latch(
                f"unknown_failure:{stage}", evidence=evidence, severity="hard"
            )
        self._refresh_blocked()
        self._commit()

    def connection_attempt(self, host: str, *, error: Exception | None = None) -> dict:
        """登记一次连接获取；失败不增加连接存量。"""
        result = self.pool.acquire(host, fail=error is not None)
        snapshot = self.pool.snapshot()
        host_stats = snapshot["hosts"].get(host, {})
        self._exec(
            "INSERT INTO v42_connection_events "
            "(host, event, ok, pool_size, created_total, reused_total, "
            "failed_acquire, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                policy.sanitize(host),
                result["event"],
                1 if result["ok"] else 0,
                snapshot["pool_size"],
                snapshot["created_total"],
                snapshot["reused_total"],
                snapshot["failed_acquire"],
                time.time(),
            ),
        )
        self._exec(
            "INSERT INTO v42_connection_pool "
            "(host, created, reused, failed, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(host) DO UPDATE SET created = excluded.created, "
            "reused = excluded.reused, failed = excluded.failed, "
            "updated_at = excluded.updated_at",
            (
                policy.sanitize(host),
                int(host_stats.get("created", 0)),
                int(host_stats.get("reused", 0)),
                int(host_stats.get("failed", 0)),
                time.time(),
            ),
        )
        self._commit()
        if error is not None:
            self.failure("connect", error)
        return {
            "host": host,
            "event": result["event"],
            "ok": result["ok"],
            "connections": self.pool.snapshot(),
        }

    def connection_release(self, host: str) -> None:
        self.pool.release(host)
        snapshot = self.pool.snapshot()
        host_stats = snapshot["hosts"].get(host, {})
        self._exec(
            "INSERT INTO v42_connection_pool "
            "(host, created, reused, failed, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(host) DO UPDATE SET created = excluded.created, "
            "reused = excluded.reused, failed = excluded.failed, "
            "updated_at = excluded.updated_at",
            (
                policy.sanitize(host),
                int(host_stats.get("created", 0)),
                int(host_stats.get("reused", 0)),
                int(host_stats.get("failed", 0)),
                time.time(),
            ),
        )
        self._commit()

    # --- 时钟 -----------------------------------------------------------

    def sample_clock(
        self,
        exchange_time_s: float,
        *,
        local_wall_s: float | None = None,
        monotonic_s: float | None = None,
        rtt_s: float = 0.0,
    ) -> dict:
        """记录一次校时；偏差、回拨或休眠唤醒会立即禁止新增。"""
        local_wall = time.time() if local_wall_s is None else float(local_wall_s)
        monotonic = time.monotonic() if monotonic_s is None else float(monotonic_s)
        previous = self._row("SELECT * FROM v42_clock_samples ORDER BY id DESC LIMIT 1")
        offset, uncertainty = policy.clock_offset(
            float(exchange_time_s), local_wall, float(rtt_s)
        )
        drift = offset - float(previous["offset_ms"]) / 1000.0 if previous else 0.0
        rollback = False
        hibernation = False
        if previous is not None:
            rollback = bool(
                monotonic < float(previous["monotonic"]) - 1e-6
                or local_wall < float(previous["local_wall"]) - 1e-6
            )
            wall_delta = local_wall - float(previous["local_wall"])
            hibernation = wall_delta >= float(self.thresholds["hibernation_gap_s"])
        previous_trusted = bool(previous["trusted"]) if previous else False
        drift_exceeded = bool(
            previous_trusted
            and abs(drift) > float(self.thresholds["clock_drift_limit_s"])
        )
        trusted = bool(
            abs(offset) <= float(self.thresholds["clock_offset_limit_s"])
            and not rollback
            and not hibernation
            and not drift_exceeded
        )
        now = time.time()
        self._exec(
            "INSERT INTO v42_clock_samples "
            "(run_id, offset_ms, uncertainty_ms, drift_ms, local_wall, monotonic, "
            "rollback, hibernation, trusted, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.run_id,
                offset * 1000.0,
                uncertainty * 1000.0,
                drift * 1000.0,
                local_wall,
                monotonic,
                1 if rollback else 0,
                1 if hibernation else 0,
                1 if trusted else 0,
                now,
            ),
        )
        self._exec(
            "UPDATE v42_runtime_state SET clock_trusted = ? WHERE id = 1",
            (1 if trusted else 0,),
        )
        result = {
            "offset_ms": round(offset * 1000.0, 3),
            "uncertainty_ms": round(uncertainty * 1000.0, 3),
            "drift_ms": round(drift * 1000.0, 3),
            "trusted": trusted,
            "rollback": rollback,
            "hibernation_suspected": hibernation,
            "drift_exceeded": drift_exceeded,
            "limit_ms": round(
                float(self.thresholds["clock_offset_limit_s"]) * 1000.0, 3
            ),
            "sampled_at": now,
        }
        if not trusted:
            self._enter_recovery("clock_untrusted", result)
        self._refresh_blocked()
        self._commit()
        return result

    def check_response_freshness(
        self,
        exchange_time_s: float,
        *,
        received_wall_s: float | None = None,
        rtt_s: float = 0.0,
    ) -> dict:
        """按往返不确定度判断响应是否可信，避免把合法迟到响应判为未来。"""
        received = time.time() if received_wall_s is None else float(received_wall_s)
        tolerance = float(self.thresholds["response_tolerance_s"])
        lag = received - float(exchange_time_s)
        future = policy.response_is_future(
            float(exchange_time_s), received, float(rtt_s), tolerance
        )
        return {
            "future": future,
            "late": lag > float(self.thresholds["old_latency_window_s"]),
            "acceptable": not future,
            "lag_s": round(lag, 3),
            "uncertainty_ms": round(max(0.0, float(rtt_s)) / 2.0 * 1000.0, 3),
            "tolerance_s": tolerance,
        }

    # --- 对账 -----------------------------------------------------------

    def reconcile(self, result: dict) -> dict:
        """接收对账结果：matched 才可能降额恢复，其余保持限制。"""
        if not isinstance(result, dict):
            raise ValueError("对账结果必须是字典")
        status = result.get("status")
        if status not in policy.SUPPORTED_RECONCILE_STATUS:
            raise ValueError(f"不支持的对账状态：{status!r}")
        # 旧库若在本进程启动后才出现 active=1 的锁，也在对账前补一次继承。
        self._inherit_legacy_latches()
        differences_raw = result.get("differences") or []
        if not isinstance(differences_raw, list):
            raise ValueError("differences 必须是列表")
        differences = policy.sanitize_value(differences_raw)
        started_at = float(result.get("started_at") or time.time())
        finished_at = time.time()
        batch_id = f"recon-{uuid.uuid4().hex[:12]}"
        fingerprint = hashlib.sha256(
            json.dumps(
                {"status": status, "differences": differences},
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]
        watermarks = policy.sanitize_value(result.get("watermarks") or {})
        self._exec(
            "INSERT INTO v42_reconcile_batches "
            "(batch_id, run_id, status, differences_json, started_at, finished_at, "
            "fingerprint, watermarks_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_id,
                self.run_id,
                status,
                json.dumps(differences, ensure_ascii=False),
                started_at,
                finished_at,
                fingerprint,
                json.dumps(watermarks, ensure_ascii=False),
            ),
        )
        self._exec(
            "UPDATE v42_runtime_state SET last_reconcile_status = ?, "
            "last_reconcile_batch = ?, updated_at = ? WHERE id = 1",
            (status, batch_id, finished_at),
        )

        runtime = self._runtime()
        if status == "matched":
            self._reset_retry_on_success()
            latches = self._active_latches()
            if latches:
                # 旧锁或冻结存在时，匹配也不能自动解除。
                if runtime["state"] != "HALT":
                    self._set_state(
                        "RECOVERY",
                        "reconcile_matched_but_latched",
                        {"active_latches": [item["latch_id"] for item in latches]},
                    )
            elif not int(runtime["clock_trusted"]):
                self._enter_recovery(
                    "reconcile_matched_but_clock_untrusted", {"batch_id": batch_id}
                )
            elif not self._evaluate()["heartbeat_fresh"]:
                self._enter_recovery(
                    "reconcile_matched_but_heartbeat_stale", {"batch_id": batch_id}
                )
            elif self.test_mode:
                self._set_state(
                    "CAUTION",
                    "reconcile_matched_reduced",
                    {"batch_id": batch_id, "differences": differences},
                )
            else:
                self._enter_recovery("risk_params_unapproved", {"batch_id": batch_id})
        elif status == "mismatch":
            self._add_latch(
                "reconcile_mismatch",
                evidence={"batch_id": batch_id, "differences": differences},
                severity="soft",
            )
            self._enter_recovery("reconcile_mismatch", {"batch_id": batch_id})
        else:
            self._enter_recovery("reconcile_pending", {"batch_id": batch_id})

        self._refresh_blocked()
        self._commit()
        return {
            "batch_id": batch_id,
            "status": status,
            "fingerprint": fingerprint,
            "state": self._runtime()["state"],
            "differences": differences,
        }

    def _reset_retry_on_success(self) -> None:
        self._exec(
            "UPDATE v42_retry_state SET consecutive_dependency = 0, "
            "consecutive_logic = 0, next_delay_s = 0, next_attempt_at = NULL, "
            "updated_at = ?",
            (time.time(),),
        )

    # --- 告警与通道 -----------------------------------------------------

    def _channel_healthy(self, channel: str) -> bool:
        row = self._row(
            "SELECT healthy FROM v42_notification_channels WHERE channel = ?",
            (channel,),
        )
        return True if row is None else bool(row["healthy"])

    def mark_channel_failed(self, channel: str, error: Exception | None = None) -> None:
        """记录通道失效本身；只记事故，不递归发送告警。"""
        now = time.time()
        self._exec(
            "INSERT INTO v42_notification_channels "
            "(channel, healthy, failures, last_failure_at, last_success_at, "
            "updated_at) VALUES (?, 0, 1, ?, NULL, ?) "
            "ON CONFLICT(channel) DO UPDATE SET healthy = 0, "
            "failures = v42_notification_channels.failures + 1, "
            "last_failure_at = excluded.last_failure_at, updated_at = excluded.updated_at",
            (policy.sanitize(channel), now, now),
        )
        dedup = policy.alert_dedup_key("channel_failure", channel, channel)
        existing = self._row(
            "SELECT alert_id FROM v42_alerts WHERE dedup_key = ?", (dedup,)
        )
        if existing is None:
            self._exec(
                "INSERT INTO v42_alerts "
                "(alert_id, dedup_key, accident, stage, channel, status, attempts, "
                "resends, message, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'channel_incident', 0, 0, ?, ?, ?)",
                (
                    f"alert-{uuid.uuid4().hex[:12]}",
                    dedup,
                    "channel_failure",
                    "notify",
                    policy.sanitize(channel),
                    policy.sanitize(
                        f"通知通道失效：{type(error).__name__ if error else 'unknown'}"
                    ),
                    json.dumps(
                        policy.sanitize_value(
                            {"error_type": type(error).__name__ if error else None}
                        ),
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
        self._commit()

    def mark_channel_healthy(self, channel: str) -> None:
        now = time.time()
        self._exec(
            "INSERT INTO v42_notification_channels "
            "(channel, healthy, failures, last_failure_at, last_success_at, "
            "updated_at) VALUES (?, 1, 0, NULL, ?, ?) "
            "ON CONFLICT(channel) DO UPDATE SET healthy = 1, "
            "last_success_at = excluded.last_success_at, updated_at = excluded.updated_at",
            (policy.sanitize(channel), now, now),
        )
        self._commit()

    def alert(
        self,
        accident: str,
        stage: str,
        channel: str = "dashboard",
        *,
        message: str | None = None,
        payload: dict | None = None,
    ) -> dict:
        """按事故、阶段与通道去重；通道健康时立即投递一次。"""
        dedup = policy.alert_dedup_key(accident, stage, channel)
        existing = self._row("SELECT * FROM v42_alerts WHERE dedup_key = ?", (dedup,))
        if existing is not None:
            return existing
        now = time.time()
        healthy = self._channel_healthy(channel)
        alert_id = f"alert-{uuid.uuid4().hex[:12]}"
        status = "pending" if healthy else "queued"
        self._exec(
            "INSERT INTO v42_alerts "
            "(alert_id, dedup_key, accident, stage, channel, status, attempts, "
            "resends, message, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)",
            (
                alert_id,
                dedup,
                policy.sanitize(accident),
                policy.sanitize(stage),
                policy.sanitize(channel),
                status,
                policy.sanitize(message or ""),
                json.dumps(policy.sanitize_value(payload or {}), ensure_ascii=False),
                now,
            ),
        )
        if healthy:
            self._exec(
                "UPDATE v42_alerts SET status = 'delivered', attempts = 1, "
                "last_attempt_at = ?, delivered_at = ? WHERE alert_id = ?",
                (now, now, alert_id),
            )
        self._commit()
        return self._row("SELECT * FROM v42_alerts WHERE alert_id = ?", (alert_id,))

    def deliver_pending(self, channel: str) -> int:
        """通道恢复后补发排队告警；同一告警最多补发一次。"""
        if not self._channel_healthy(channel):
            return 0
        pending = self._rows(
            "SELECT * FROM v42_alerts WHERE channel = ? "
            "AND status IN ('queued', 'pending') ORDER BY created_at",
            (channel,),
        )
        delivered = 0
        now = time.time()
        for item in pending:
            if int(item["resends"]) >= 1:
                continue
            self._exec(
                "UPDATE v42_alerts SET status = 'delivered', attempts = attempts + 1, "
                "resends = 1, last_attempt_at = ?, delivered_at = ? "
                "WHERE alert_id = ?",
                (now, now, item["alert_id"]),
            )
            delivered += 1
        self._commit()
        return delivered

    # --- 状态与开仓许可 -------------------------------------------------

    def _evaluate(self) -> dict:
        runtime = self._runtime()
        run = self._latest_run()
        state = str(runtime["state"])
        latches = self._active_latches()
        retry_rows = self._rows("SELECT * FROM v42_retry_state ORDER BY stage")
        now = time.time()
        heartbeat_at = run["heartbeat_at"]
        heartbeat_timeout = float(self.thresholds["heartbeat_timeout_s"])
        heartbeat_age = (
            None
            if heartbeat_at is None
            else round(max(0.0, now - float(heartbeat_at)), 3)
        )
        heartbeat_fresh = (
            heartbeat_age is not None and heartbeat_age <= heartbeat_timeout
        )
        clock_trusted = bool(runtime["clock_trusted"])
        last_reconcile = str(runtime["last_reconcile_status"])
        risk_approved = self.test_mode
        inherited_active = sum(1 for item in latches if item["inherited"])

        reasons: list[str] = []

        def add(reason: str) -> None:
            if reason not in reasons:
                reasons.append(reason)

        if state == "RECOVERY":
            add("startup_recovery" if last_reconcile == "none" else "recovery_required")
        elif state == "HALT":
            add("halt")
        elif state == "DELEVERAGING":
            add("deleveraging")
        for latch in latches:
            prefix = "inherited_freeze" if latch["inherited"] else "freeze"
            add(f"{prefix}:{latch['reason']}")
        if last_reconcile == "pending":
            add("reconcile_pending")
        elif last_reconcile == "mismatch":
            add("reconcile_mismatch")
        elif last_reconcile == "stale":
            add("reconcile_stale")
        elif last_reconcile == "none" and state != "RECOVERY":
            add("reconcile_pending")
        if not clock_trusted:
            add("clock_untrusted")
        if not heartbeat_fresh:
            add("heartbeat_stale")
        if not risk_approved:
            add("risk_params_unapproved")
        for item in retry_rows:
            if int(item["consecutive_dependency"]) > 0:
                add(f"dependency_failure:{item['stage']}")
        if self._write_failed:
            add("write_failed")

        blocked = bool(
            not risk_approved
            or not clock_trusted
            or not heartbeat_fresh
            or latches
            or state in {"RECOVERY", "HALT", "DELEVERAGING"}
            or last_reconcile != "matched"
            or self._write_failed
        )
        allowed = bool(blocked is False and state in {"NORMAL", "CAUTION"})
        return {
            "state": state,
            "blocked": blocked,
            "reasons": reasons,
            "risk_approved": risk_approved,
            "clock_trusted": clock_trusted,
            "heartbeat_fresh": heartbeat_fresh,
            "heartbeat_age": heartbeat_age,
            "heartbeat_timeout": heartbeat_timeout,
            "last_reconcile": last_reconcile,
            "latches": latches,
            "inherited_active": inherited_active,
            "retry_rows": retry_rows,
            "allowed": allowed,
        }

    def can_open(self) -> bool:
        """只有 test_mode 合成参数、无锁、对账匹配且时钟心跳正常才允许。"""
        return bool(self._evaluate()["allowed"] and self.test_mode)

    def status(self) -> dict:
        """返回可 JSON 序列化的完整状态快照。"""
        evaluation = self._evaluate()
        runtime = self._runtime()
        run = self._latest_run()

        last_batch = None
        if runtime["last_reconcile_batch"]:
            last_batch = self._row(
                "SELECT * FROM v42_reconcile_batches WHERE batch_id = ?",
                (runtime["last_reconcile_batch"],),
            )
        differences = []
        batch_status = None
        batch_finished = None
        batch_fingerprint = None
        if last_batch is not None:
            differences = json.loads(last_batch["differences_json"] or "[]")
            batch_status = last_batch["status"]
            batch_finished = last_batch["finished_at"]
            batch_fingerprint = last_batch["fingerprint"]

        last_clock = self._row(
            "SELECT * FROM v42_clock_samples ORDER BY id DESC LIMIT 1"
        )
        clock = {
            "trusted": evaluation["clock_trusted"],
            "offset_ms": None,
            "uncertainty_ms": None,
            "drift_ms": None,
            "rollback": False,
            "hibernation_suspected": False,
            "sampled_at": None,
        }
        if last_clock is not None:
            clock.update(
                {
                    "offset_ms": last_clock["offset_ms"],
                    "uncertainty_ms": last_clock["uncertainty_ms"],
                    "drift_ms": last_clock["drift_ms"],
                    "rollback": bool(last_clock["rollback"]),
                    "hibernation_suspected": bool(last_clock["hibernation"]),
                    "sampled_at": last_clock["created_at"],
                }
            )

        failures_total = self._row("SELECT COUNT(*) AS n FROM v42_failures")
        by_class = {
            row["retry_class"]: int(row["n"])
            for row in self._rows(
                "SELECT retry_class, COUNT(*) AS n FROM v42_failures "
                "GROUP BY retry_class"
            )
        }
        by_stage = {
            row["stage"]: int(row["n"])
            for row in self._rows(
                "SELECT stage, COUNT(*) AS n FROM v42_failures GROUP BY stage"
            )
        }
        recent_failures = []
        for row in self._rows("SELECT * FROM v42_failures ORDER BY id DESC LIMIT 5"):
            try:
                chain = json.loads(row["chain_json"] or "[]")
            except json.JSONDecodeError:
                chain = []
            recent_failures.append(
                {
                    "stage": row["stage"],
                    "retry_class": row["retry_class"],
                    "error_type": row["error_type"],
                    "error_code": row["error_code"],
                    "chain": chain,
                    "created_at": row["created_at"],
                }
            )
        retry = {
            row["stage"]: {
                "attempts": int(row["attempts"]),
                "consecutive_dependency": int(row["consecutive_dependency"]),
                "consecutive_logic": int(row["consecutive_logic"]),
                "next_delay_s": row["next_delay_s"],
                "next_attempt_at": row["next_attempt_at"],
                "last_class": row["last_class"],
            }
            for row in evaluation["retry_rows"]
        }

        alerts = []
        for row in self._rows("SELECT * FROM v42_alerts ORDER BY created_at"):
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            alerts.append(
                {
                    "alert_id": row["alert_id"],
                    "accident": row["accident"],
                    "stage": row["stage"],
                    "channel": row["channel"],
                    "status": row["status"],
                    "attempts": int(row["attempts"]),
                    "resends": int(row["resends"]),
                    "message": row["message"],
                    "payload": payload,
                    "created_at": row["created_at"],
                    "delivered_at": row["delivered_at"],
                }
            )
        channels = {
            row["channel"]: {
                "healthy": bool(row["healthy"]),
                "failures": int(row["failures"]),
                "last_failure_at": row["last_failure_at"],
                "last_success_at": row["last_success_at"],
            }
            for row in self._rows(
                "SELECT * FROM v42_notification_channels ORDER BY channel"
            )
        }
        approvals_total = self._row("SELECT COUNT(*) AS n FROM v42_approvals")
        approvals_active = self._row(
            "SELECT COUNT(*) AS n FROM v42_approvals "
            "WHERE consumed_at IS NULL AND (expires_at IS NULL OR expires_at > ?)",
            (time.time(),),
        )

        return {
            "state": evaluation["state"],
            "blocked": evaluation["blocked"],
            "reasons": evaluation["reasons"],
            "send_permission": "允许" if evaluation["allowed"] else "禁止",
            "run": {
                "run_id": run["run_id"],
                "generation": int(run["generation"]),
                "test_mode": bool(run["test_mode"]),
                "started_at": run["started_at"],
                "last_success_at": run["last_success_at"],
            },
            "heartbeat": {
                "at": run["heartbeat_at"],
                "seq": int(run["heartbeat_seq"]),
                "age_s": evaluation["heartbeat_age"],
                "fresh": evaluation["heartbeat_fresh"],
                "timeout_s": evaluation["heartbeat_timeout"],
            },
            "clock": clock,
            "reconcile": {
                "status": evaluation["last_reconcile"],
                "batch_status": batch_status,
                "batch_id": runtime["last_reconcile_batch"],
                "differences": differences,
                "fingerprint": batch_fingerprint,
                "finished_at": batch_finished,
                "matched": evaluation["last_reconcile"] == "matched",
            },
            "freeze": {
                "active": len(evaluation["latches"]),
                "inherited_active": evaluation["inherited_active"],
                "auto_release_forbidden": evaluation["inherited_active"] > 0,
                "latches": [
                    {
                        "latch_id": row["latch_id"],
                        "reason": row["reason"],
                        "source": row["source"],
                        "severity": row["severity"],
                        "inherited": bool(row["inherited"]),
                        "created_at": row["created_at"],
                    }
                    for row in evaluation["latches"]
                ],
            },
            "failures": {
                "total": int(failures_total["n"]) if failures_total else 0,
                "by_class": by_class,
                "by_stage": by_stage,
                "retry": retry,
                "recent": recent_failures,
            },
            "alerts": {
                "total": len(alerts),
                "queued": sum(
                    1 for item in alerts if item["status"] in {"queued", "pending"}
                ),
                "delivered": sum(1 for item in alerts if item["status"] == "delivered"),
                "channel_incidents": sum(
                    1 for item in alerts if item["status"] == "channel_incident"
                ),
                "channels": channels,
                "items": alerts,
            },
            "approvals": {
                "total": int(approvals_total["n"]) if approvals_total else 0,
                "active": int(approvals_active["n"]) if approvals_active else 0,
            },
            "connections": self.pool.snapshot(),
            "risk": {
                "params_approved": evaluation["risk_approved"],
                "mode": "synthetic" if self.test_mode else "unapproved",
                "allow_open": evaluation["allowed"],
                "note": (
                    "演练合成参数"
                    if self.test_mode
                    else "默认无风险参数：禁止开仓，等待风险章程批准"
                ),
            },
            "policy": {
                "rule_version": self.rule_version,
                "test_mode": self.test_mode,
                "thresholds": self.thresholds,
            },
            "write_ok": not self._write_failed,
        }


def _severity_for_reason(reason: str) -> str:
    lowered = str(reason).lower()
    if any(token in lowered for token in _HARD_REASON_TOKENS):
        return "hard"
    return "soft"


_HARD_REASON_TOKENS = (
    "halt",
    "stop",
    "loss",
    "integrity",
    "auth",
    "mismatch",
    "clock",
    "corrupt",
    "unknown",
    "safety",
)


def _check(checks: list[dict], name: str, condition: bool, observed: object) -> None:
    checks.append(
        {
            "name": name,
            "passed": bool(condition),
            "observed": policy.sanitize_value(observed),
        }
    )


def _dump_database(db: sqlite3.Connection) -> str:
    """读取全库文本用于脱敏扫描；只读，不写库。"""
    chunks: list[str] = []
    tables = [
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
    ]
    for table in tables:
        for row in db.execute(f'SELECT * FROM "{table}"').fetchall():
            chunks.append(
                "|".join("" if value is None else str(value) for value in row)
            )
    return "\n".join(chunks)


def exercise(db: sqlite3.Connection, scenario: int) -> dict:
    """离线执行场景 1/8/9/12/14，返回可 JSON 序列化的证据。"""
    if scenario not in _SCENARIO_TITLES:
        raise ValueError(f"未实现的演练场景：{scenario}")

    checks: list[dict] = []
    evidence: dict = {}
    sup = Supervisor(db, test_mode=True)

    if scenario == 1:
        send_list: list[int] = []
        cycles: list[dict] = []
        for index in range(1, 4):
            sup.failure(
                "account_snapshot",
                ConnectionError(f"network unreachable attempt {index}"),
            )
            state = sup.status()
            retry = state["failures"]["retry"]["account_snapshot"]
            cycles.append(
                {
                    "attempt": index,
                    "state": state["state"],
                    "can_open": sup.can_open(),
                    "dependency_failures": state["failures"]["by_class"].get(
                        "dependency", 0
                    ),
                    "logic_failures": state["failures"]["by_class"].get("logic", 0),
                    "next_delay_s": retry["next_delay_s"],
                    "freeze_active": state["freeze"]["active"],
                }
            )
            if sup.can_open():
                send_list.append(index)
        after_faults = sup.status()
        _check(
            checks,
            "三次依赖故障后仍为恢复核验",
            after_faults["state"] == "RECOVERY",
            after_faults["state"],
        )
        _check(
            checks,
            "依赖故障计数为 3 且逻辑错误计数为 0",
            after_faults["failures"]["by_class"].get("dependency") == 3
            and after_faults["failures"]["by_class"].get("logic", 0) == 0,
            after_faults["failures"]["by_class"],
        )
        _check(
            checks,
            "依赖故障只退避不新增持久锁",
            after_faults["freeze"]["active"] == 0,
            after_faults["freeze"]["active"],
        )
        _check(
            checks,
            "每次故障期间均禁止开仓（核验前零新单）",
            all(item["can_open"] is False for item in cycles) and not send_list,
            send_list,
        )
        _check(
            checks,
            "重试次数与退避已记录",
            after_faults["failures"]["retry"]["account_snapshot"]["attempts"] == 3
            and after_faults["failures"]["retry"]["account_snapshot"]["next_delay_s"]
            > 0,
            after_faults["failures"]["retry"]["account_snapshot"],
        )
        sup.reconcile({"status": "matched", "differences": []})
        recovered = sup.status()
        _check(
            checks,
            "恢复后匹配对账进入谨慎且允许降额开仓",
            recovered["state"] == "CAUTION" and sup.can_open() is True,
            {"state": recovered["state"], "can_open": sup.can_open()},
        )
        evidence = {
            "fault_cycles": cycles,
            "send_list": send_list,
            "final_state": recovered["state"],
            "final_reasons": recovered["reasons"],
        }

    elif scenario == 8:
        host = "api.demo.invalid"
        failed_cycles: list[dict] = []
        for index in range(1, 13):
            result = sup.connection_attempt(host, error=OSError(10048, "临时端口不足"))
            failed_cycles.append(
                {
                    "cycle": index,
                    "event": result["event"],
                    "created_total": result["connections"]["created_total"],
                    "pool_size": result["connections"]["pool_size"],
                }
            )
        after_failures = sup.status()
        _check(
            checks,
            "端口分配失败按依赖故障退避",
            after_failures["failures"]["by_class"].get("dependency") == 12,
            after_failures["failures"]["by_class"],
        )
        _check(
            checks,
            "失败周期不增加连接存量",
            after_failures["connections"]["created_total"] == 0
            and after_failures["connections"]["pool_size"] == 0,
            after_failures["connections"],
        )
        _check(
            checks,
            "失败次数可计量",
            after_failures["connections"]["failed_acquire"] == 12,
            after_failures["connections"]["failed_acquire"],
        )
        success_cycles: list[dict] = []
        for index in range(1, 7):
            result = sup.connection_attempt(host)
            sup.connection_release(host)
            success_cycles.append(
                {
                    "cycle": index,
                    "event": result["event"],
                    "created_total": result["connections"]["created_total"],
                    "reused_total": result["connections"]["reused_total"],
                }
            )
        after_success = sup.status()
        connections = after_success["connections"]
        _check(
            checks,
            "同主机复用连接，存量不随周期无界增加",
            connections["created_total"] == 1 and connections["reused_total"] == 5,
            connections,
        )
        _check(
            checks,
            "连接存量不超过固定池上限",
            connections["pool_size"] <= connections["max_pool"]
            and connections["created_total"] <= connections["max_pool"],
            {
                "pool_size": connections["pool_size"],
                "created_total": connections["created_total"],
                "max_pool": connections["max_pool"],
            },
        )
        evidence = {
            "failed_cycles": failed_cycles,
            "success_cycles": success_cycles,
            "connections": connections,
        }

    elif scenario == 9:
        steps: list[dict] = []
        clean = sup.sample_clock(
            1000.0, local_wall_s=1000.0, monotonic_s=10.0, rtt_s=0.1
        )
        steps.append({"step": "正常校时", "result": clean})
        sup.reconcile({"status": "matched", "differences": []})
        _check(
            checks,
            "正常校时后匹配对账可进入谨慎",
            sup.status()["state"] == "CAUTION" and sup.can_open() is True,
            sup.status()["state"],
        )
        offset_bad = sup.sample_clock(
            1030.0, local_wall_s=1000.0, monotonic_s=11.0, rtt_s=0.1
        )
        steps.append({"step": "偏移 30 秒", "result": offset_bad})
        state_after_offset = sup.status()
        _check(
            checks,
            "时钟偏差超阈值后禁止新增并回到恢复",
            offset_bad["trusted"] is False
            and state_after_offset["state"] == "RECOVERY"
            and sup.can_open() is False,
            {
                "trusted": offset_bad["trusted"],
                "state": state_after_offset["state"],
                "can_open": sup.can_open(),
            },
        )
        clean_again = sup.sample_clock(
            1002.0, local_wall_s=1002.0, monotonic_s=13.0, rtt_s=0.1
        )
        sup.reconcile({"status": "matched", "differences": []})
        steps.append({"step": "偏差修正", "result": clean_again})
        _check(
            checks,
            "偏差修正并重新对账后可恢复谨慎",
            clean_again["trusted"] is True and sup.status()["state"] == "CAUTION",
            sup.status()["state"],
        )
        rollback = sup.sample_clock(
            1003.0, local_wall_s=1003.0, monotonic_s=10.0, rtt_s=0.1
        )
        steps.append({"step": "单调时钟回拨", "result": rollback})
        _check(
            checks,
            "单调时钟回拨立即失信禁新增",
            rollback["rollback"] is True
            and rollback["trusted"] is False
            and sup.can_open() is False,
            rollback,
        )
        hibernation = sup.sample_clock(
            9005.0, local_wall_s=9005.0, monotonic_s=7613.0, rtt_s=0.1
        )
        steps.append({"step": "休眠唤醒", "result": hibernation})
        _check(
            checks,
            "休眠唤醒被识别并保持限制",
            hibernation["hibernation_suspected"] is True
            and hibernation["trusted"] is False,
            hibernation,
        )
        late = sup.check_response_freshness(1020.0, received_wall_s=1032.0, rtt_s=12.0)
        future = sup.check_response_freshness(1100.0, received_wall_s=1000.0, rtt_s=0.2)
        steps.append({"step": "迟到 12 秒响应", "result": late})
        steps.append({"step": "真正未来时间", "result": future})
        _check(
            checks,
            "超过旧 10 秒判断窗的合法迟到响应不判为未来",
            late["future"] is False
            and late["late"] is True
            and late["acceptable"] is True,
            late,
        )
        _check(
            checks,
            "真正未来时间仍被拒绝",
            future["future"] is True and future["acceptable"] is False,
            future,
        )
        evidence = {"steps": steps, "clock": sup.status()["clock"]}

    elif scenario == 12:
        secrets = {
            "api_key": "AKIAFAKE1234567890SECRET",
            "secret_key": "topsecretvalue9876543210",
            "passphrase": "hunter2SuperSecret",
            "bearer": "eyJhbGciOiJIUzI1NiJ9.fakeBearerPayload",
            "sk": "sk-live-abcdef0123456789",
        }
        error = RuntimeError(
            "headers={'OK-ACCESS-KEY': '%s', 'OK-ACCESS-PASSPHRASE': '%s'} "
            'response={"apiKey": "%s", "secretKey": "%s"}'
            % (
                secrets["api_key"],
                secrets["passphrase"],
                secrets["api_key"],
                secrets["secret_key"],
            )
        )
        error.__cause__ = ValueError("Bearer %s" % secrets["bearer"])
        sup.failure("account_snapshot", error)
        sup.alert(
            "auth_failure",
            "account_snapshot",
            "dashboard",
            message="token=%s cookie=%s" % (secrets["sk"], secrets["bearer"]),
            payload={
                "apiKey": secrets["api_key"],
                "nested": {
                    "secretKey": secrets["secret_key"],
                    "passphrase": secrets["passphrase"],
                },
            },
        )
        status = sup.status()
        text = json.dumps(status, ensure_ascii=False) + "\n" + _dump_database(db)
        hits = [name for name, value in secrets.items() if value in text]
        _check(
            checks,
            "日志、数据库、看板状态与告警明文命中为零",
            not hits,
            {"hits": hits, "scanned_chars": len(text)},
        )
        _check(
            checks,
            "异常链与告警载荷已带脱敏标记",
            "***" in text,
            {"has_redaction": "***" in text},
        )
        _check(
            checks,
            "失败与告警均已落库",
            status["failures"]["total"] >= 1 and status["alerts"]["total"] >= 1,
            {
                "failures": status["failures"]["total"],
                "alerts": status["alerts"]["total"],
            },
        )
        evidence = {
            "secrets_injected": len(secrets),
            "plaintext_hits": hits,
            "failures": status["failures"]["recent"],
            "alerts": status["alerts"]["items"],
        }

    else:  # scenario == 14
        sup.reconcile({"status": "matched", "differences": []})
        sup.mark_channel_failed("notify", ConnectionError("webhook down"))
        first = sup.alert("network_port_exhausted", "connect", "notify")
        second = sup.alert("network_port_exhausted", "connect", "notify")
        before = sup.status()
        batch = sup.reconcile({"status": "matched", "differences": []})
        after_reconcile = sup.status()
        sup.mark_channel_healthy("notify")
        delivered_first = sup.deliver_pending("notify")
        delivered_second = sup.deliver_pending("notify")
        final = sup.status()
        targets = [
            item for item in final["alerts"]["items"] if item["stage"] == "connect"
        ]
        incidents = [
            item
            for item in final["alerts"]["items"]
            if item["status"] == "channel_incident"
        ]
        _check(
            checks,
            "同一事故与阶段只保留一条告警",
            first["alert_id"] == second["alert_id"] and before["alerts"]["queued"] == 1,
            {
                "first": first["alert_id"],
                "second": second["alert_id"],
                "queued": before["alerts"]["queued"],
            },
        )
        _check(
            checks,
            "通道中断不阻塞对账继续",
            batch["status"] == "matched"
            and after_reconcile["reconcile"]["status"] == "matched",
            {
                "batch": batch["status"],
                "reconcile": after_reconcile["reconcile"]["status"],
            },
        )
        _check(
            checks,
            "通道恢复后只补发一次",
            delivered_first == 1
            and delivered_second == 0
            and len(targets) == 1
            and targets[0]["resends"] == 1,
            {
                "delivered_first": delivered_first,
                "delivered_second": delivered_second,
                "targets": targets,
            },
        )
        _check(
            checks,
            "通道失效本身记录为事故且不递归发送",
            len(incidents) == 1 and incidents[0]["attempts"] == 0,
            incidents,
        )
        _check(
            checks,
            "通道心跳在状态中可见",
            final["alerts"]["channels"].get("notify", {}).get("healthy") is True,
            final["alerts"]["channels"],
        )
        evidence = {
            "queued_before_recovery": before["alerts"]["queued"],
            "delivered_first": delivered_first,
            "delivered_second": delivered_second,
            "alerts": final["alerts"]["items"],
            "channels": final["alerts"]["channels"],
        }

    passed = bool(checks) and all(item["passed"] for item in checks)
    return {
        "scenario": scenario,
        "title": _SCENARIO_TITLES[scenario],
        "rule_version": policy.RULE_VERSION,
        "test_mode": True,
        "generated_at": time.time(),
        "passed": passed,
        "assertions": checks,
        "evidence": policy.sanitize_value(evidence),
    }
