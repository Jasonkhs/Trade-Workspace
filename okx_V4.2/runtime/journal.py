"""V4.2 S1–S2 离线日志与执行内核（仅标准库）。

本模块不访问网络、账户、密钥，也不读写原始运行目录；只操作调用方给出的
SQLite 连接与测试临时目录，用于离线副本上的崩溃演练与验收取证。

提供：
- ``Journal``：单写者日志。所有表名统一 ``v42_`` 前缀，构造时建表。承载
  决策快照、审批摘要、意图与发送日志、订单镜像、成交与分录、检查点、
  冻结与冲突。
- ``JsonlExchange`` / ``MemoryExchange``：持久模拟交易所。同一客户订单号
  （``cl_ord_id``）在交易所侧最多被受理一次，追加写并 fsync，进程被强杀
  后仍可查证。
- ``execute_intent``：离线执行流程：审批校验 → 置发送中 → 提交一次 →
  回执绑定 → 成交按来源幂等入账。
- ``exercise(db, scenario)``：实际执行验收场景 2（D1/D2/D3 强杀）与
  场景 15（同小时唯一决策号、过期仅回放），断言并返回 JSON 证据。
- ``demo_cycle(db, *, can_open, bar_ms, now_ms)``：合成策略的离线单周期
  闭环，复用上述日志与执行流程。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

try:  # 作为 runtime 包成员正常导入
    from .leverage import allocate as _allocate_leverage
except ImportError:  # 以文件路径加载本模块时（离线演练子进程/独立测试）
    from runtime.leverage import allocate as _allocate_leverage

__all__ = [
    "APPROVED_SAMPLE",
    "CONTRACT_BTC",
    "DECISION_VALID_MS",
    "FEE_RATE",
    "HOUR_MS",
    "INTENT_VALID_MS",
    "ApprovalError",
    "ExpiredError",
    "Journal",
    "JournalError",
    "JsonlExchange",
    "MemoryExchange",
    "StateConflict",
    "child_run",
    "connect",
    "demo_cycle",
    "demo_inputs",
    "execute_intent",
    "exercise",
]

# ---------------------------------------------------------------------------
# 常量：时间窗、费率与已批准的离线样例
# ---------------------------------------------------------------------------

HOUR_MS = 3_600_000
DECISION_VALID_MS = 300_000
INTENT_VALID_MS = 120_000
FEE_RATE = Decimal("0.0005")  # 与设计规格 2% 止损算例一致的吃单费率

DEFAULT_ACCOUNT = "demo-account-1"
DEFAULT_STRATEGY = "btc-swing-synthetic"
DEFAULT_INSTRUMENT = "BTC-USDT-SWAP"
DEFAULT_STRATEGY_VERSION = "v4.2-synthetic-1"
DEFAULT_CONFIG_VERSION = "cfg-v42-1"
DEFAULT_RULE_VERSION = "risk-v42-demo-1"
DEFAULT_APPROVER = "demo-approver"

# 状态机取值：意图
ST_PREPARED = "PREPARED"
ST_SENDING = "SENDING"
ST_UNKNOWN = "UNKNOWN"
ST_ACKED = "ACKED"
ST_FILLED = "FILLED"
ST_EXPIRED = "EXPIRED"
ST_UNSENT = "UNSENT_ARCHIVED"
ST_CONFLICT = "CONFLICT"

PENDING_STATUSES = (ST_PREPARED, ST_SENDING, ST_UNKNOWN)

# 发送日志事件
EV_PREPARED = "PREPARED"
EV_SENDING = "SENDING"
EV_UNKNOWN = "UNKNOWN"
EV_ACK = "ACK"
EV_FILL = "FILL_BOOKED"
EV_EXPIRED = "EXPIRED"
EV_UNSENT = "UNSENT_ARCHIVED"
EV_CONFLICT = "CONFLICT"

# 已批准样例：只用于离线演练，数值不代表真实授权额度
APPROVED_SAMPLE: dict[str, Any] = {
    "instrument": DEFAULT_INSTRUMENT,
    "side": "buy",
    "size": "0.01",
    "price": "47550",
    "reduce_only": 0,
    "action": "OPEN",
    "rule_version": DEFAULT_RULE_VERSION,
    "approver": DEFAULT_APPROVER,
    "max_size": "0.01",
    "fee_rate": "0.0005",
}

# 每张 BTC-USDT-SWAP 合约对应 0.01 BTC（离线合成夹具口径）
CONTRACT_BTC = "0.01"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS v42_schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_decision (
    decision_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    instrument TEXT NOT NULL,
    hour_key INTEGER NOT NULL,
    as_of_ms INTEGER NOT NULL,
    decision_at_ms INTEGER NOT NULL,
    valid_until_ms INTEGER NOT NULL,
    inputs_hash TEXT NOT NULL,
    inputs_json TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    config_version TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    UNIQUE (account_id, strategy_id, instrument, hour_key)
);

CREATE TABLE IF NOT EXISTS v42_decision_attempt (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT NOT NULL,
    inputs_hash TEXT NOT NULL,
    attempted_at_ms INTEGER NOT NULL,
    source TEXT NOT NULL,
    FOREIGN KEY (decision_id) REFERENCES v42_decision (decision_id)
);

CREATE TABLE IF NOT EXISTS v42_approval (
    approval_id TEXT PRIMARY KEY,
    intent_id TEXT NOT NULL UNIQUE,
    decision_id TEXT NOT NULL,
    action TEXT NOT NULL,
    approval_digest TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    approver TEXT NOT NULL,
    max_size TEXT NOT NULL,
    approved_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL,
    consumed_at_ms INTEGER
);

CREATE TABLE IF NOT EXISTS v42_intent (
    intent_id TEXT PRIMARY KEY,
    decision_id TEXT NOT NULL,
    action TEXT NOT NULL,
    side TEXT NOT NULL,
    size TEXT NOT NULL,
    price TEXT NOT NULL,
    reduce_only INTEGER NOT NULL,
    cl_ord_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    expires_at_ms INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    UNIQUE (decision_id, action),
    FOREIGN KEY (decision_id) REFERENCES v42_decision (decision_id)
);

CREATE TABLE IF NOT EXISTS v42_send_log (
    send_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL,
    cl_ord_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event TEXT NOT NULL,
    at_ms INTEGER NOT NULL,
    detail_json TEXT NOT NULL,
    UNIQUE (intent_id, seq)
);

CREATE TABLE IF NOT EXISTS v42_order (
    cl_ord_id TEXT PRIMARY KEY,
    ord_id TEXT,
    state TEXT NOT NULL,
    filled_size TEXT NOT NULL,
    avg_px TEXT NOT NULL,
    last_source TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_fill (
    fill_id TEXT PRIMARY KEY,
    cl_ord_id TEXT NOT NULL,
    ord_id TEXT NOT NULL,
    size TEXT NOT NULL,
    price TEXT NOT NULL,
    fee TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    decision_id TEXT NOT NULL,
    booked_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_ledger (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    asset TEXT NOT NULL,
    signed_amount TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    occurred_at_ms INTEGER NOT NULL,
    booked_at_ms INTEGER NOT NULL,
    UNIQUE (source, source_id, event_type, asset)
);

CREATE TABLE IF NOT EXISTS v42_checkpoint (
    name TEXT PRIMARY KEY,
    watermark_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_freeze (
    freeze_id TEXT PRIMARY KEY,
    reason_code TEXT NOT NULL,
    detail TEXT NOT NULL,
    active INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_conflict (
    conflict_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_evidence (
    evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS v42_leverage_decision (
    leverage_id TEXT PRIMARY KEY,
    decision_id TEXT NOT NULL UNIQUE,
    hour_key INTEGER NOT NULL,
    state TEXT NOT NULL,
    contracts TEXT NOT NULL,
    price TEXT NOT NULL,
    contract_btc TEXT NOT NULL,
    notional TEXT NOT NULL,
    equity TEXT NOT NULL,
    available TEXT NOT NULL,
    margin_pct TEXT NOT NULL,
    cap TEXT NOT NULL,
    tier_cap TEXT NOT NULL,
    approved_max_size TEXT NOT NULL,
    approval_ok INTEGER NOT NULL,
    allowed INTEGER NOT NULL,
    leverage INTEGER,
    reason TEXT NOT NULL,
    initial_margin TEXT,
    inputs_hash TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);
"""

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


class JournalError(Exception):
    """日志内核的基类异常。"""


class StateConflict(JournalError):
    """状态或日志不连续，拒绝继续。"""


class ApprovalError(JournalError):
    """审批缺失、过期、已被消费或摘要不符。"""


class ExpiredError(JournalError):
    """决策或意图已过有效期。"""


def _d(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _s(value: Any) -> str:
    """十进制转字符串：不走科学计数法，去掉多余的尾零。"""
    number = _d(value)
    if number != 0 and abs(number.adjusted()) > 18:
        # 极端指数若转定点字符串会生成天文长度文本，直接拒绝。
        raise ValueError("数量级超出安全范围")
    if number == 0:
        return "0"
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _audit_text(value: Any) -> str:
    """审计留痕用的安全字符串：非法输入也能落库，不中断门禁记录。"""
    try:
        return _s(value)
    except (ArithmeticError, ValueError, TypeError):
        return repr(value)


def _canonical(obj: Any) -> str:
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def _digest(obj: Any) -> str:
    return hashlib.sha256(_canonical(obj).encode("utf-8")).hexdigest()


def _decision_id(
    account_id: str, strategy_id: str, instrument: str, hour_key: int
) -> str:
    raw = f"{account_id}|{strategy_id}|{instrument}|{hour_key}"
    return "DC" + hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()[:30]


def _intent_id(decision_id_value: str, action: str) -> str:
    raw = f"{decision_id_value}|{action}"
    return "IT" + hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()[:30]


def _cl_ord_id(decision_id_value: str, action: str) -> str:
    """客户订单号：32 位以内大写字母数字，按决策+动作确定性生成。"""
    code = {"OPEN": "01", "REDUCE": "02", "CLOSE": "03"}.get(action, "09")
    raw = f"{decision_id_value}|{action}"
    return "V42" + hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()[:25] + code


def _approval_digest(
    *,
    intent: dict[str, Any],
    instrument: str,
    max_size: Any,
    rule_version: str,
    expires_at_ms: int,
) -> str:
    payload = {
        "action": intent["action"],
        "cl_ord_id": intent["cl_ord_id"],
        "decision_id": intent["decision_id"],
        "expires_at_ms": int(expires_at_ms),
        "instrument": instrument,
        "max_size": _s(max_size),
        "price": _s(intent["price"]),
        "reduce_only": int(intent["reduce_only"]),
        "rule_version": rule_version,
        "side": intent["side"],
        "size": _s(intent["size"]),
    }
    return _digest(payload)


def connect(path: str | Path) -> sqlite3.Connection:
    """打开 SQLite：WAL + 全同步，保证强杀后已提交事务可恢复。"""
    db = sqlite3.connect(str(path), timeout=10.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("PRAGMA synchronous=FULL")
    try:
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        # 内存库或不支持 WAL 的文件系统：保持默认回滚日志。
        pass
    return db


def _db_path(db: sqlite3.Connection) -> Path | None:
    for row in db.execute("PRAGMA database_list"):
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


# ---------------------------------------------------------------------------
# 持久模拟交易所
# ---------------------------------------------------------------------------


class _BaseExchange:
    """模拟交易所基类：同一客户号最多一次提交，成交按客户号可查。"""

    name = "base"

    def _append(self, record: dict[str, Any]) -> None:  # pragma: no cover - 抽象
        raise NotImplementedError

    def _records(self) -> list[dict[str, Any]]:  # pragma: no cover - 抽象
        raise NotImplementedError

    def submissions(self) -> list[dict[str, Any]]:
        return [item for item in self._records() if item.get("type") == "ORDER"]

    def fills(self, cl_ord_id: str | None = None) -> list[dict[str, Any]]:
        rows = [item for item in self._records() if item.get("type") == "FILL"]
        if cl_ord_id is not None:
            rows = [item for item in rows if item.get("cl_ord_id") == cl_ord_id]
        return rows

    def lookup(self, cl_ord_id: str) -> dict[str, Any] | None:
        orders = [
            item for item in self.submissions() if item.get("cl_ord_id") == cl_ord_id
        ]
        if not orders:
            return None
        order = orders[-1]
        rows = self.fills(cl_ord_id)
        filled = sum((_d(item["size"]) for item in rows), Decimal(0))
        notional = sum(
            (_d(item["size"]) * _d(item["price"]) for item in rows), Decimal(0)
        )
        avg = notional / filled if filled else Decimal(0)
        state = (
            "filled"
            if filled >= _d(order["size"])
            else ("partial" if filled > 0 else "live")
        )
        return {
            "cl_ord_id": order["cl_ord_id"],
            "ord_id": order["ord_id"],
            "side": order["side"],
            "size": order["size"],
            "price": order["price"],
            "state": state,
            "filled_size": _s(filled),
            "avg_px": _s(avg),
            "fills": rows,
        }

    def submit(
        self,
        *,
        cl_ord_id: str,
        side: str,
        size: Any,
        price: Any,
        ts_ms: int,
        fill: bool = True,
    ) -> dict[str, Any]:
        existing = self.lookup(cl_ord_id)
        if existing is not None:
            # 同一客户号已受理：直接返回原单，不再产生第二次提交。
            return existing
        ord_id = (
            "ORD" + hashlib.sha256(cl_ord_id.encode("utf-8")).hexdigest().upper()[:16]
        )
        self._append(
            {
                "type": "ORDER",
                "cl_ord_id": cl_ord_id,
                "ord_id": ord_id,
                "side": side,
                "size": _s(size),
                "price": _s(price),
                "ts_ms": int(ts_ms),
                "state": "live",
            }
        )
        if fill:
            fee = _d(size) * _d(price) * FEE_RATE
            fill_id = (
                "FL"
                + hashlib.sha256(cl_ord_id.encode("utf-8")).hexdigest().upper()[:16]
            )
            self._append(
                {
                    "type": "FILL",
                    "fill_id": fill_id,
                    "cl_ord_id": cl_ord_id,
                    "ord_id": ord_id,
                    "size": _s(size),
                    "price": _s(price),
                    "fee": _s(fee),
                    "ts_ms": int(ts_ms) + 1,
                }
            )
        result = self.lookup(cl_ord_id)
        if result is None:  # pragma: no cover - 追加失败时不可能走到
            raise JournalError("模拟交易所未记录订单")
        return result


class JsonlExchange(_BaseExchange):
    """JSONL 追加写 + fsync；进程被强杀后记录仍在。"""

    name = "jsonl"

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        with open(self.path, encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    records.append(json.loads(text))
                except json.JSONDecodeError:
                    # 强杀可能留下半行：忽略残缺尾巴，已 fsync 的整行仍有效。
                    continue
        return records


class MemoryExchange(_BaseExchange):
    """纯内存替身，供单元测试使用。"""

    name = "memory"

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def _append(self, record: dict[str, Any]) -> None:
        self.records.append(record)

    def _records(self) -> list[dict[str, Any]]:
        return list(self.records)


# ---------------------------------------------------------------------------
# 日志内核
# ---------------------------------------------------------------------------


def demo_inputs(bar_ms: int) -> dict[str, Any]:
    """合成策略的决策输入快照（确定性，便于重放对比）。"""
    hour = bar_ms - bar_ms % HOUR_MS
    return {
        "bar_ms": hour,
        "instrument": DEFAULT_INSTRUMENT,
        "mark_price": APPROVED_SAMPLE["price"],
        "signal": "long",
        "target_size": APPROVED_SAMPLE["size"],
        "source": "synthetic",
    }


class Journal:
    """SQLite 单写者日志。构造即建表，所有表以 ``v42_`` 开头。"""

    def __init__(self, db: sqlite3.Connection) -> None:
        if not isinstance(db, sqlite3.Connection):
            raise TypeError("Journal 需要 sqlite3.Connection")
        self.db = db
        if db.row_factory is not sqlite3.Row:
            db.row_factory = sqlite3.Row
        self._create_schema()

    # -- 建表 ---------------------------------------------------------------

    def _create_schema(self) -> None:
        self.db.executescript(_SCHEMA_SQL)
        self.db.execute(
            "INSERT OR IGNORE INTO v42_schema_meta (key, value) VALUES (?, ?)",
            ("schema_version", "v42-s1s2-1"),
        )
        self.db.commit()

    # -- 决策快照 -----------------------------------------------------------

    def ensure_decision(
        self,
        *,
        bar_ms: int,
        decision_at_ms: int,
        valid_until_ms: int,
        inputs: dict[str, Any],
        account_id: str = DEFAULT_ACCOUNT,
        strategy_id: str = DEFAULT_STRATEGY,
        instrument: str = DEFAULT_INSTRUMENT,
        strategy_version: str = DEFAULT_STRATEGY_VERSION,
        config_version: str = DEFAULT_CONFIG_VERSION,
        target_ref: str = "",
        source: str = "cycle",
    ) -> dict[str, Any]:
        """同账户/策略/品种/小时唯一一个决策号；重复触发只增加尝试记录。"""
        hour_key = bar_ms - bar_ms % HOUR_MS
        decision_id_value = _decision_id(account_id, strategy_id, instrument, hour_key)
        inputs_json = _canonical(inputs)
        inputs_hash = _digest(inputs)
        created = False
        inputs_conflict = False
        with self.db:
            row = self.db.execute(
                "SELECT * FROM v42_decision WHERE decision_id = ?", (decision_id_value,)
            ).fetchone()
            if row is None:
                self.db.execute(
                    """
                    INSERT INTO v42_decision (
                        decision_id, account_id, strategy_id, instrument, hour_key,
                        as_of_ms, decision_at_ms, valid_until_ms, inputs_hash,
                        inputs_json, strategy_version, config_version, target_ref,
                        created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        decision_id_value,
                        account_id,
                        strategy_id,
                        instrument,
                        hour_key,
                        decision_at_ms,
                        decision_at_ms,
                        valid_until_ms,
                        inputs_hash,
                        inputs_json,
                        strategy_version,
                        config_version,
                        target_ref,
                        decision_at_ms,
                    ),
                )
                created = True
            else:
                inputs_conflict = row["inputs_hash"] != inputs_hash
                if inputs_conflict:
                    self.db.execute(
                        """
                        INSERT INTO v42_conflict (scope, key, detail, created_at_ms)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            "DECISION_INPUTS",
                            decision_id_value,
                            _canonical(
                                {
                                    "stored": row["inputs_hash"],
                                    "incoming": inputs_hash,
                                    "source": source,
                                }
                            ),
                            decision_at_ms,
                        ),
                    )
            self.db.execute(
                """
                INSERT INTO v42_decision_attempt (
                    decision_id, inputs_hash, attempted_at_ms, source
                ) VALUES (?, ?, ?, ?)
                """,
                (decision_id_value, inputs_hash, decision_at_ms, source),
            )
        result = self.get_decision(decision_id_value)
        if result is None:  # pragma: no cover - 插入后必然可读
            raise JournalError("决策写入失败")
        attempts = self.db.execute(
            "SELECT COUNT(*) FROM v42_decision_attempt WHERE decision_id = ?",
            (decision_id_value,),
        ).fetchone()[0]
        result.update(
            {
                "created": created,
                "inputs_conflict": inputs_conflict,
                "attempts": attempts,
            }
        )
        return result

    def get_decision(self, decision_id_value: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM v42_decision WHERE decision_id = ?", (decision_id_value,)
        ).fetchone()
        if row is None:
            return None
        return {
            "decision_id": row["decision_id"],
            "account_id": row["account_id"],
            "strategy_id": row["strategy_id"],
            "instrument": row["instrument"],
            "hour_key": row["hour_key"],
            "as_of_ms": row["as_of_ms"],
            "decision_at_ms": row["decision_at_ms"],
            "valid_until_ms": row["valid_until_ms"],
            "inputs_hash": row["inputs_hash"],
            "inputs": json.loads(row["inputs_json"]),
            "strategy_version": row["strategy_version"],
            "config_version": row["config_version"],
            "target_ref": row["target_ref"],
        }

    # -- 意图与审批 ---------------------------------------------------------

    def prepare_intent(
        self,
        decision_id_value: str,
        *,
        action: str,
        side: str,
        size: Any,
        price: Any,
        reduce_only: bool | int,
        now_ms: int,
        expires_at_ms: int | None = None,
        source: str = "cycle",
    ) -> dict[str, Any]:
        """固化意图并分配幂等客户号；同一决策+动作只允许一个意图。"""
        decision = self.get_decision(decision_id_value)
        if decision is None:
            raise StateConflict(f"决策不存在: {decision_id_value}")
        if now_ms > decision["valid_until_ms"]:
            raise ExpiredError(f"决策已过期: {decision_id_value}")
        row = self.db.execute(
            "SELECT * FROM v42_intent WHERE decision_id = ? AND action = ?",
            (decision_id_value, action),
        ).fetchone()
        if row is not None:
            result = self._intent_dict(row)
            result["created"] = False
            return result
        expires = decision["valid_until_ms"]
        if expires_at_ms is not None:
            expires = min(int(expires_at_ms), expires)
        if now_ms >= expires:
            raise ExpiredError("意图有效期已过，禁止新发")
        intent_id_value = _intent_id(decision_id_value, action)
        cl_ord_id = _cl_ord_id(decision_id_value, action)
        with self.db:
            cur = self.db.execute(
                """
                INSERT OR IGNORE INTO v42_intent (
                    intent_id, decision_id, action, side, size, price, reduce_only,
                    cl_ord_id, status, expires_at_ms, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    intent_id_value,
                    decision_id_value,
                    action,
                    side,
                    _s(size),
                    _s(price),
                    1 if reduce_only else 0,
                    cl_ord_id,
                    ST_PREPARED,
                    expires,
                    now_ms,
                    now_ms,
                ),
            )
            created = cur.rowcount == 1
            row = self.db.execute(
                "SELECT * FROM v42_intent WHERE intent_id = ?", (intent_id_value,)
            ).fetchone()
            if created:
                self._append_event(row, EV_PREPARED, now_ms, {"source": source})
        result = self._intent_dict(row)
        result["created"] = created
        return result

    def approve(
        self,
        intent_id_value: str,
        *,
        max_size: Any,
        rule_version: str,
        approver: str,
        approved_at_ms: int,
        expires_at_ms: int,
    ) -> dict[str, Any]:
        """固化审批摘要：决策号、意图事实、规则版本与到期时刻一并绑定。"""
        intent = self.get_intent(intent_id_value)
        if intent is None:
            raise StateConflict(f"意图不存在: {intent_id_value}")
        decision = self.get_decision(intent["decision_id"])
        if decision is None:  # pragma: no cover - 外键保证
            raise StateConflict("决策不存在")
        row = self.db.execute(
            "SELECT * FROM v42_approval WHERE intent_id = ?", (intent_id_value,)
        ).fetchone()
        if row is not None:
            result = self._approval_dict(row)
            result["created"] = False
            return result
        if _d(max_size) < _d(intent["size"]):
            raise ApprovalError("审批额度小于意图数量")
        digest = _approval_digest(
            intent=intent,
            instrument=decision["instrument"],
            max_size=max_size,
            rule_version=rule_version,
            expires_at_ms=int(expires_at_ms),
        )
        approval_id_value = "AP" + digest.upper()[:24]
        with self.db:
            self.db.execute(
                """
                INSERT INTO v42_approval (
                    approval_id, intent_id, decision_id, action, approval_digest,
                    rule_version, approver, max_size, approved_at_ms, expires_at_ms,
                    consumed_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    approval_id_value,
                    intent_id_value,
                    intent["decision_id"],
                    intent["action"],
                    digest,
                    rule_version,
                    approver,
                    _s(max_size),
                    approved_at_ms,
                    int(expires_at_ms),
                ),
            )
        result = self._approval_dict(
            self.db.execute(
                "SELECT * FROM v42_approval WHERE approval_id = ?", (approval_id_value,)
            ).fetchone()
        )
        result["created"] = True
        return result

    def verify_approval(self, intent_id_value: str, *, now_ms: int) -> dict[str, Any]:
        """发送前校验：存在、未消费、未过期、摘要可按库内事实重算一致。"""
        intent = self.get_intent(intent_id_value)
        if intent is None:
            raise ApprovalError("意图不存在")
        row = self.db.execute(
            "SELECT * FROM v42_approval WHERE intent_id = ?", (intent_id_value,)
        ).fetchone()
        if row is None:
            raise ApprovalError("缺少审批，禁止发送")
        approval = self._approval_dict(row)
        if approval["consumed_at_ms"] is not None:
            raise ApprovalError("审批已被消费，禁止重发")
        if now_ms >= approval["expires_at_ms"]:
            raise ApprovalError("审批已过期")
        if _d(approval["max_size"]) < _d(intent["size"]):
            raise ApprovalError("审批额度小于意图数量")
        decision = self.get_decision(intent["decision_id"])
        if decision is None:  # pragma: no cover - 外键保证
            raise ApprovalError("决策不存在")
        expected = _approval_digest(
            intent=intent,
            instrument=decision["instrument"],
            max_size=approval["max_size"],
            rule_version=approval["rule_version"],
            expires_at_ms=approval["expires_at_ms"],
        )
        if expected != approval["approval_digest"]:
            raise ApprovalError("审批摘要与意图事实不符")
        return approval

    # -- 发送日志 -----------------------------------------------------------

    def mark_sending(self, intent_id_value: str, *, now_ms: int) -> dict[str, Any]:
        """提交“发送中”前置事务；此后崩溃只能查原号，禁止重发。"""
        with self.db:
            row = self.db.execute(
                "SELECT * FROM v42_intent WHERE intent_id = ?", (intent_id_value,)
            ).fetchone()
            if row is None:
                raise StateConflict(f"意图不存在: {intent_id_value}")
            if row["status"] != ST_PREPARED:
                raise StateConflict(f"状态 {row['status']} 不允许发送")
            approval = self.verify_approval(intent_id_value, now_ms=now_ms)
            events = self._events(intent_id_value)
            if not events or events[-1]["event"] != EV_PREPARED:
                raise StateConflict("发送日志不连续：缺少准备态")
            cur = self.db.execute(
                "UPDATE v42_intent SET status = ?, updated_at_ms = ? "
                "WHERE intent_id = ? AND status = ?",
                (ST_SENDING, now_ms, intent_id_value, ST_PREPARED),
            )
            if cur.rowcount != 1:
                raise StateConflict("状态被并发修改")
            self.db.execute(
                "UPDATE v42_approval SET consumed_at_ms = ? "
                "WHERE approval_id = ? AND consumed_at_ms IS NULL",
                (now_ms, approval["approval_id"]),
            )
            self._append_event(
                dict(row),
                EV_SENDING,
                now_ms,
                {
                    "approval_id": approval["approval_id"],
                    "approval_digest": approval["approval_digest"],
                },
            )
        return self.get_intent(intent_id_value)

    def record_ack(
        self,
        intent_id_value: str,
        *,
        ord_id: str,
        state: str,
        now_ms: int,
    ) -> dict[str, Any]:
        """绑定交易所订单号。原号已绑定相同回报时幂等返回。"""
        with self.db:
            row = self.db.execute(
                "SELECT * FROM v42_intent WHERE intent_id = ?", (intent_id_value,)
            ).fetchone()
            if row is None:
                raise StateConflict(f"意图不存在: {intent_id_value}")
            if row["status"] in (ST_ACKED, ST_FILLED):
                current = self.db.execute(
                    "SELECT * FROM v42_order WHERE cl_ord_id = ?", (row["cl_ord_id"],)
                ).fetchone()
                if current is not None and current["ord_id"] == ord_id:
                    return self._intent_dict(row)
                raise StateConflict("同一客户号绑定了不同交易所订单号")
            if row["status"] not in (ST_SENDING, ST_UNKNOWN):
                raise StateConflict(f"状态 {row['status']} 不接受回执")
            self.db.execute(
                "UPDATE v42_intent SET status = ?, updated_at_ms = ? WHERE intent_id = ?",
                (ST_ACKED, now_ms, intent_id_value),
            )
            self._upsert_order(
                cl_ord_id=row["cl_ord_id"],
                ord_id=ord_id,
                state=state,
                filled_size="0",
                avg_px="0",
                source="ack",
                now_ms=now_ms,
            )
            if not any(
                item["event"] == EV_ACK for item in self._events(intent_id_value)
            ):
                self._append_event(
                    dict(row), EV_ACK, now_ms, {"ord_id": ord_id, "state": state}
                )
        return self.get_intent(intent_id_value)

    def record_unknown(self, intent_id_value: str, *, now_ms: int, reason: str) -> dict:
        """提交后未拿到回执：置未知，只能查证，绝不当成拒单。"""
        with self.db:
            row = self.db.execute(
                "SELECT * FROM v42_intent WHERE intent_id = ?", (intent_id_value,)
            ).fetchone()
            if row is None:
                raise StateConflict(f"意图不存在: {intent_id_value}")
            if row["status"] != ST_SENDING:
                raise StateConflict(f"状态 {row['status']} 不能置未知")
            self.db.execute(
                "UPDATE v42_intent SET status = ?, updated_at_ms = ? WHERE intent_id = ?",
                (ST_UNKNOWN, now_ms, intent_id_value),
            )
            self._append_event(dict(row), EV_UNKNOWN, now_ms, {"reason": reason})
        return self.get_intent(intent_id_value)

    # -- 成交入账 -----------------------------------------------------------

    def book_fills(
        self, intent_id_value: str, fills: list[dict[str, Any]], *, now_ms: int
    ) -> dict[str, Any]:
        """按来源成交号幂等入账：重复事件只生效一次，同键异值开冲突。"""
        intent = self.get_intent(intent_id_value)
        if intent is None:
            raise StateConflict(f"意图不存在: {intent_id_value}")
        decision = self.get_decision(intent["decision_id"])
        if decision is None:  # pragma: no cover - 外键保证
            raise StateConflict("决策不存在")
        new_rows = 0
        with self.db:
            for fill in fills:
                fill_id_value = str(fill["fill_id"])
                size = _s(fill["size"])
                price = _s(fill["price"])
                fee = _s(fill.get("fee", "0"))
                ts_ms = int(fill["ts_ms"])
                ord_id = str(fill.get("ord_id", ""))
                cur = self.db.execute(
                    """
                    INSERT OR IGNORE INTO v42_fill (
                        fill_id, cl_ord_id, ord_id, size, price, fee, ts_ms,
                        decision_id, booked_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fill_id_value,
                        intent["cl_ord_id"],
                        ord_id,
                        size,
                        price,
                        fee,
                        ts_ms,
                        intent["decision_id"],
                        now_ms,
                    ),
                )
                if cur.rowcount == 1:
                    new_rows += 1
                    trade_signed = size if intent["side"] == "buy" else "-" + size
                    self._ledger(
                        source="FILL",
                        source_id=fill_id_value,
                        event_type="TRADE",
                        asset=decision["instrument"],
                        signed_amount=trade_signed,
                        decision_id=intent["decision_id"],
                        occurred_at_ms=ts_ms,
                        booked_at_ms=now_ms,
                    )
                    self._ledger(
                        source="FILL",
                        source_id=fill_id_value,
                        event_type="FEE",
                        asset="USDT",
                        signed_amount="-" + fee if _d(fee) > 0 else "0",
                        decision_id=intent["decision_id"],
                        occurred_at_ms=ts_ms,
                        booked_at_ms=now_ms,
                    )
                else:
                    stored = self.db.execute(
                        "SELECT * FROM v42_fill WHERE fill_id = ?", (fill_id_value,)
                    ).fetchone()
                    if (
                        stored is None
                        or _d(stored["size"]) != _d(size)
                        or _d(stored["price"]) != _d(price)
                        or _d(stored["fee"]) != _d(fee)
                    ):
                        self.record_conflict(
                            "FILL_SAME_ID_DIFFERENT_VALUE",
                            fill_id_value,
                            {
                                "stored": dict(stored) if stored else None,
                                "incoming": fill,
                            },
                            now_ms,
                        )
                        raise StateConflict(f"同号异值成交: {fill_id_value}")
            totals = self.db.execute(
                "SELECT size, price, fee FROM v42_fill WHERE cl_ord_id = ?",
                (intent["cl_ord_id"],),
            ).fetchall()
            filled = sum((_d(item["size"]) for item in totals), Decimal(0))
            notional = sum(
                (_d(item["size"]) * _d(item["price"]) for item in totals), Decimal(0)
            )
            fee_sum = sum((_d(item["fee"]) for item in totals), Decimal(0))
            avg = notional / filled if filled else Decimal(0)
            full = filled >= _d(intent["size"])
            status = ST_FILLED if full else ST_ACKED
            state = "filled" if full else ("partial" if filled > 0 else "live")
            self.db.execute(
                "UPDATE v42_intent SET status = ?, updated_at_ms = ? WHERE intent_id = ?",
                (status, now_ms, intent_id_value),
            )
            order = self.db.execute(
                "SELECT ord_id FROM v42_order WHERE cl_ord_id = ?",
                (intent["cl_ord_id"],),
            ).fetchone()
            self._upsert_order(
                cl_ord_id=intent["cl_ord_id"],
                ord_id=(order["ord_id"] if order else None),
                state=state,
                filled_size=_s(filled),
                avg_px=_s(avg),
                source="fill",
                now_ms=now_ms,
            )
            if new_rows:
                row = self.db.execute(
                    "SELECT * FROM v42_intent WHERE intent_id = ?", (intent_id_value,)
                ).fetchone()
                self._append_event(
                    dict(row),
                    EV_FILL,
                    now_ms,
                    {
                        "new_fills": new_rows,
                        "filled_size": _s(filled),
                        "avg_px": _s(avg),
                        "fee_sum": _s(fee_sum),
                    },
                )
                self._touch_checkpoint("fills", now_ms, now_ms)
        return {
            "booked": new_rows,
            "filled_size": _s(filled),
            "avg_px": _s(avg),
            "fee_sum": _s(fee_sum),
            "status": status,
        }

    def _ledger(
        self,
        *,
        source: str,
        source_id: str,
        event_type: str,
        asset: str,
        signed_amount: str,
        decision_id: str,
        occurred_at_ms: int,
        booked_at_ms: int,
    ) -> None:
        cur = self.db.execute(
            """
            INSERT OR IGNORE INTO v42_ledger (
                source, source_id, event_type, asset, signed_amount, decision_id,
                occurred_at_ms, booked_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source,
                source_id,
                event_type,
                asset,
                signed_amount,
                decision_id,
                occurred_at_ms,
                booked_at_ms,
            ),
        )
        if cur.rowcount != 1:
            stored = self.db.execute(
                "SELECT signed_amount FROM v42_ledger "
                "WHERE source = ? AND source_id = ? AND event_type = ? AND asset = ?",
                (source, source_id, event_type, asset),
            ).fetchone()
            if stored is None or _d(stored["signed_amount"]) != _d(signed_amount):
                raise StateConflict(f"同号异值分录: {source_id}/{event_type}")

    # -- 原号查证与订单状态 -------------------------------------------------

    def query_and_verify(
        self, cl_ord_id: str, exchange: _BaseExchange, *, now_ms: int
    ) -> dict[str, Any]:
        """只按原客户号查证；字段不符开冲突并冻结，绝不重发。"""
        intent = self.intent_by_cl_ord_id(cl_ord_id)
        if intent is None:
            raise StateConflict(f"客户号不存在: {cl_ord_id}")
        if intent["status"] in (ST_PREPARED, ST_UNSENT, ST_EXPIRED):
            raise StateConflict("未进入发送的意图不可查证为已提交")
        order = exchange.lookup(cl_ord_id)
        if order is None:
            return {
                "verified": False,
                "status": ST_UNKNOWN,
                "cl_ord_id": cl_ord_id,
                "reason": "exchange_not_visible",
            }
        mismatches: list[str] = []
        if str(order["side"]) != intent["side"]:
            mismatches.append("side")
        if _d(order["size"]) != _d(intent["size"]):
            mismatches.append("size")
        if _d(order["price"]) != _d(intent["price"]):
            mismatches.append("price")
        if mismatches:
            self.record_conflict(
                "ORDER_FIELD_MISMATCH",
                cl_ord_id,
                {"fields": mismatches, "exchange": order, "intent": intent},
                now_ms,
            )
            self.freeze(
                "ORDER_FIELD_MISMATCH",
                f"{cl_ord_id} 字段不符: {','.join(mismatches)}",
                now_ms,
                key=cl_ord_id,
            )
            row = self._intent_row(intent["intent_id"])
            if row is not None and not any(
                item["event"] == EV_CONFLICT
                for item in self._events(intent["intent_id"])
            ):
                self._append_event(
                    dict(row), EV_CONFLICT, now_ms, {"fields": mismatches}
                )
            return {
                "verified": False,
                "status": ST_CONFLICT,
                "cl_ord_id": cl_ord_id,
                "reason": "order_field_mismatch",
                "fields": mismatches,
            }
        with self.db:
            self._upsert_order(
                cl_ord_id=cl_ord_id,
                ord_id=order["ord_id"],
                state=order["state"],
                filled_size=order["filled_size"],
                avg_px=order["avg_px"],
                source="query",
                now_ms=now_ms,
            )
            current = self._intent_row(intent["intent_id"])
            if current is None:  # pragma: no cover - 前面已确认
                raise StateConflict("意图消失")
            if current["status"] not in (ST_ACKED, ST_FILLED):
                self.db.execute(
                    "UPDATE v42_intent SET status = ?, updated_at_ms = ? WHERE intent_id = ?",
                    (ST_ACKED, now_ms, intent["intent_id"]),
                )
            if not any(
                item["event"] == EV_ACK for item in self._events(intent["intent_id"])
            ):
                self._append_event(
                    dict(current),
                    EV_ACK,
                    now_ms,
                    {
                        "ord_id": order["ord_id"],
                        "state": order["state"],
                        "source": "query",
                    },
                )
        booked = {"booked": 0, "filled_size": order["filled_size"], "fee_sum": "0"}
        fills = exchange.fills(cl_ord_id)
        if fills:
            booked = self.book_fills(intent["intent_id"], fills, now_ms=now_ms)
        latest = self._intent_row(intent["intent_id"])
        return {
            "verified": True,
            "status": latest["status"] if latest else order["state"],
            "cl_ord_id": cl_ord_id,
            "ord_id": order["ord_id"],
            "exchange_state": order["state"],
            "fills_booked": booked["booked"],
            "filled_size": booked["filled_size"],
            "fee_sum": booked["fee_sum"],
        }

    def order_status(self, cl_ord_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM v42_order WHERE cl_ord_id = ?", (cl_ord_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "cl_ord_id": row["cl_ord_id"],
            "ord_id": row["ord_id"],
            "state": row["state"],
            "filled_size": row["filled_size"],
            "avg_px": row["avg_px"],
            "last_source": row["last_source"],
            "updated_at_ms": row["updated_at_ms"],
        }

    # -- 崩溃恢复与过期 -----------------------------------------------------

    def recover(self, *, now_ms: int) -> dict[str, Any]:
        """启动恢复：准备态归档为未发送；发送中/未知只给查证动作。"""
        result: dict[str, Any] = {
            "at_ms": now_ms,
            "not_sent": [],
            "unknown": [],
            "integrity": [],
        }
        rows = self.db.execute(
            "SELECT * FROM v42_intent WHERE status IN (?, ?, ?) ORDER BY created_at_ms",
            PENDING_STATUSES,
        ).fetchall()
        for row in rows:
            intent = self._intent_dict(row)
            events = self._events(row["intent_id"])
            names = [item["event"] for item in events]
            try:
                self._check_chain(events)
                if row["status"] == ST_PREPARED and EV_SENDING in names:
                    raise StateConflict("准备态却存在发送中日志")
                if row["status"] != ST_PREPARED and EV_SENDING not in names:
                    raise StateConflict("已发送状态缺少发送中日志")
            except StateConflict as exc:
                self.freeze(
                    "SEND_LOG_INTEGRITY",
                    f"{intent['cl_ord_id']}: {exc}",
                    now_ms,
                    key=intent["cl_ord_id"],
                )
                self.record_conflict(
                    "SEND_LOG_INTEGRITY",
                    intent["cl_ord_id"],
                    {"reason": str(exc), "events": names},
                    now_ms,
                )
                result["integrity"].append(
                    {"intent_id": intent["intent_id"], "cl_ord_id": intent["cl_ord_id"]}
                )
                continue
            if row["status"] == ST_PREPARED:
                self.archive_unsent(
                    intent["intent_id"], now_ms=now_ms, reason="C2 仅准备态"
                )
                result["not_sent"].append(
                    {
                        "intent_id": intent["intent_id"],
                        "cl_ord_id": intent["cl_ord_id"],
                        "action": "ARCHIVE_UNSENT",
                    }
                )
            else:
                result["unknown"].append(
                    {
                        "intent_id": intent["intent_id"],
                        "cl_ord_id": intent["cl_ord_id"],
                        "status": row["status"],
                        "action": "QUERY_ORIGINAL_NO_RESEND",
                    }
                )
        return result

    def archive_unsent(self, intent_id_value: str, *, now_ms: int, reason: str) -> None:
        with self.db:
            row = self.db.execute(
                "SELECT * FROM v42_intent WHERE intent_id = ?", (intent_id_value,)
            ).fetchone()
            if row is None:
                raise StateConflict(f"意图不存在: {intent_id_value}")
            if row["status"] != ST_PREPARED:
                raise StateConflict("仅准备态可归档为未发送")
            self.db.execute(
                "UPDATE v42_intent SET status = ?, updated_at_ms = ? WHERE intent_id = ?",
                (ST_UNSENT, now_ms, intent_id_value),
            )
            self._append_event(dict(row), EV_UNSENT, now_ms, {"reason": reason})

    def expire_due(self, *, now_ms: int) -> dict[str, Any]:
        """过期规则：未发送可归档/过期；已发送未知不得当作未发，升级人工。"""
        result: dict[str, Any] = {"at_ms": now_ms, "expired": [], "escalated": []}
        rows = self.db.execute(
            "SELECT * FROM v42_intent WHERE status IN (?, ?, ?) AND expires_at_ms <= ?",
            (*PENDING_STATUSES, now_ms),
        ).fetchall()
        for row in rows:
            events = self._events(row["intent_id"])
            names = [item["event"] for item in events]
            if row["status"] == ST_PREPARED and EV_SENDING not in names:
                with self.db:
                    self.db.execute(
                        "UPDATE v42_intent SET status = ?, updated_at_ms = ? WHERE intent_id = ?",
                        (ST_EXPIRED, now_ms, row["intent_id"]),
                    )
                    self._append_event(
                        dict(row), EV_EXPIRED, now_ms, {"reason": "expired"}
                    )
                result["expired"].append(
                    {"intent_id": row["intent_id"], "cl_ord_id": row["cl_ord_id"]}
                )
                continue
            self.freeze(
                "UNKNOWN_ORDER_PAST_EXPIRY",
                f"{row['cl_ord_id']} 过期仍未知，保持限制待人工查证",
                now_ms,
                key=row["cl_ord_id"],
            )
            if not any(item["event"] == "UNKNOWN_PAST_EXPIRY" for item in events):
                with self.db:
                    self._append_event(
                        dict(row),
                        "UNKNOWN_PAST_EXPIRY",
                        now_ms,
                        {"reason": "expired_but_unknown"},
                    )
            result["escalated"].append(
                {
                    "intent_id": row["intent_id"],
                    "cl_ord_id": row["cl_ord_id"],
                    "status": row["status"],
                    "action": "WAIT_HUMAN",
                }
            )
        return result

    # -- 冻结、冲突与证据 ---------------------------------------------------

    def freeze(
        self, reason_code: str, detail: str, now_ms: int, *, key: str = ""
    ) -> str:
        freeze_id_value = (
            "FZ"
            + hashlib.sha256(f"{reason_code}|{key or detail}".encode("utf-8"))
            .hexdigest()
            .upper()[:28]
        )
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO v42_freeze "
                "(freeze_id, reason_code, detail, active, created_at_ms) "
                "VALUES (?, ?, ?, 1, ?)",
                (freeze_id_value, reason_code, detail, now_ms),
            )
        return freeze_id_value

    def active_freezes(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM v42_freeze WHERE active = 1 ORDER BY created_at_ms"
        ).fetchall()
        return [
            {
                "freeze_id": row["freeze_id"],
                "reason_code": row["reason_code"],
                "detail": row["detail"],
                "created_at_ms": row["created_at_ms"],
            }
            for row in rows
        ]

    def record_conflict(
        self, scope: str, key: str, detail: dict[str, Any], now_ms: int
    ) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO v42_conflict (scope, key, detail, created_at_ms) "
                "VALUES (?, ?, ?, ?)",
                (scope, key, _canonical(detail), now_ms),
            )

    def record_evidence(
        self, scenario: int, payload: dict[str, Any], *, at_ms: int
    ) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO v42_evidence (scenario, payload_json, created_at_ms) "
                "VALUES (?, ?, ?)",
                (scenario, _canonical(payload), at_ms),
            )
        return int(cur.lastrowid or 0)

    # -- 杠杆门禁审计 -------------------------------------------------------

    def ensure_leverage_decision(
        self,
        *,
        decision_id: str,
        hour_key: int,
        state: str,
        contracts: str,
        price: str,
        contract_btc: str,
        notional: str,
        equity: str,
        available: str,
        margin_pct: str,
        cap: str,
        tier_cap: str,
        approved_max_size: str,
        decision: dict[str, Any],
        now_ms: int,
    ) -> dict[str, Any]:
        """记录杠杆/审批输入与结论，供审计与重启幂等。

        同一决策号 + 同一组输入：复用首次结论，重启不重算；
        同一决策号但输入变化：登记冲突并阻断，仍返回首次结论供审计。
        ``approval_ok`` 表示夹具张数是否落在显式审批上限内。
        """
        payload = {
            "decision_id": decision_id,
            "hour_key": int(hour_key),
            "state": state,
            "contracts": contracts,
            "price": price,
            "contract_btc": contract_btc,
            "notional": notional,
            "equity": equity,
            "available": available,
            "margin_pct": margin_pct,
            "cap": cap,
            "tier_cap": tier_cap,
            "approved_max_size": approved_max_size,
        }
        inputs_hash = _digest(payload)
        row = self.db.execute(
            "SELECT * FROM v42_leverage_decision WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        if row is not None:
            return self._leverage_outcome(row, inputs_hash, payload, now_ms)
        leverage_id = (
            "LV" + hashlib.sha256(decision_id.encode("utf-8")).hexdigest().upper()[:30]
        )
        approval_ok = _d(contracts) <= _d(approved_max_size)
        with self.db:
            cur = self.db.execute(
                """
                INSERT OR IGNORE INTO v42_leverage_decision (
                    leverage_id, decision_id, hour_key, state, contracts, price,
                    contract_btc, notional, equity, available, margin_pct, cap,
                    tier_cap, approved_max_size, approval_ok, allowed, leverage,
                    reason, initial_margin, inputs_hash, created_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    leverage_id,
                    decision_id,
                    int(hour_key),
                    state,
                    contracts,
                    price,
                    contract_btc,
                    notional,
                    equity,
                    available,
                    margin_pct,
                    cap,
                    tier_cap,
                    approved_max_size,
                    1 if approval_ok else 0,
                    1 if decision["allowed"] else 0,
                    decision["leverage"],
                    decision["reason"],
                    decision["initial_margin"],
                    inputs_hash,
                    now_ms,
                ),
            )
            row = self.db.execute(
                "SELECT * FROM v42_leverage_decision WHERE decision_id = ?",
                (decision_id,),
            ).fetchone()
        if row is None:  # pragma: no cover - 插入后必然可读
            raise JournalError("杠杆决策写入失败")
        if cur.rowcount == 1:
            return {
                "audit_id": row["leverage_id"],
                "reused": False,
                "conflict": False,
                "decision": self._leverage_dict(row),
                "approval_ok": bool(row["approval_ok"]),
            }
        # 并发插入被忽略：按已存在行做幂等/冲突判定。
        return self._leverage_outcome(row, inputs_hash, payload, now_ms)

    def get_leverage_decision(self, decision_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM v42_leverage_decision WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "audit_id": row["leverage_id"],
            "decision": self._leverage_dict(row),
            "approval_ok": bool(row["approval_ok"]),
            "approved_max_size": row["approved_max_size"],
            "inputs_hash": row["inputs_hash"],
            "created_at_ms": row["created_at_ms"],
        }

    def _leverage_outcome(
        self,
        row: sqlite3.Row,
        inputs_hash: str,
        payload: dict[str, Any],
        now_ms: int,
    ) -> dict[str, Any]:
        stored = self._leverage_dict(row)
        if row["inputs_hash"] == inputs_hash:
            return {
                "audit_id": row["leverage_id"],
                "reused": True,
                "conflict": False,
                "decision": stored,
                "approval_ok": bool(row["approval_ok"]),
            }
        self.record_conflict(
            "LEVERAGE_INPUTS",
            row["decision_id"],
            {
                "stored_hash": row["inputs_hash"],
                "incoming_hash": inputs_hash,
                "incoming": payload,
            },
            now_ms,
        )
        return {
            "audit_id": row["leverage_id"],
            "reused": False,
            "conflict": True,
            "decision": stored,
            "approval_ok": bool(row["approval_ok"]),
        }

    @staticmethod
    def _leverage_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "allowed": bool(row["allowed"]),
            "leverage": int(row["leverage"]) if row["leverage"] is not None else None,
            "reason": row["reason"],
            "initial_margin": row["initial_margin"],
        }

    # -- 查询辅助 -----------------------------------------------------------

    def get_intent(self, intent_id_value: str) -> dict[str, Any] | None:
        row = self._intent_row(intent_id_value)
        return self._intent_dict(row) if row is not None else None

    def intent_by_cl_ord_id(self, cl_ord_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM v42_intent WHERE cl_ord_id = ?", (cl_ord_id,)
        ).fetchone()
        return self._intent_dict(row) if row is not None else None

    def pending_intents(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM v42_intent WHERE status IN (?, ?, ?) ORDER BY created_at_ms",
            PENDING_STATUSES,
        ).fetchall()
        return [self._intent_dict(row) for row in rows]

    def send_log(self, intent_id_value: str) -> list[dict[str, Any]]:
        return self._events(intent_id_value)

    # -- 内部实现 -----------------------------------------------------------

    def _intent_row(self, intent_id_value: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM v42_intent WHERE intent_id = ?", (intent_id_value,)
        ).fetchone()

    def _events(self, intent_id_value: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM v42_send_log WHERE intent_id = ? ORDER BY seq",
            (intent_id_value,),
        ).fetchall()
        return [
            {
                "seq": row["seq"],
                "event": row["event"],
                "at_ms": row["at_ms"],
                "detail": json.loads(row["detail_json"]),
            }
            for row in rows
        ]

    def _check_chain(self, events: list[dict[str, Any]]) -> None:
        if not events:
            raise StateConflict("发送日志为空")
        seqs = [item["seq"] for item in events]
        if seqs != list(range(1, len(events) + 1)):
            raise StateConflict("发送日志序号不连续")
        names = [item["event"] for item in events]
        if names[0] != EV_PREPARED:
            raise StateConflict("发送日志首项不是准备态")
        if EV_SENDING in names and names.index(EV_SENDING) == 0:
            raise StateConflict("发送日志顺序错误")

    def _append_event(
        self,
        intent_row: dict[str, Any] | sqlite3.Row,
        event: str,
        at_ms: int,
        detail: dict[str, Any],
    ) -> None:
        last = self.db.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM v42_send_log WHERE intent_id = ?",
            (intent_row["intent_id"],),
        ).fetchone()[0]
        try:
            self.db.execute(
                "INSERT INTO v42_send_log "
                "(intent_id, cl_ord_id, seq, event, at_ms, detail_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    intent_row["intent_id"],
                    intent_row["cl_ord_id"],
                    int(last) + 1,
                    event,
                    at_ms,
                    _canonical(detail),
                ),
            )
        except sqlite3.IntegrityError as exc:  # pragma: no cover - 单写者下不应发生
            raise StateConflict("发送日志序号冲突") from exc

    def _upsert_order(
        self,
        *,
        cl_ord_id: str,
        ord_id: str | None,
        state: str,
        filled_size: str,
        avg_px: str,
        source: str,
        now_ms: int,
    ) -> None:
        self.db.execute(
            """
            INSERT INTO v42_order (
                cl_ord_id, ord_id, state, filled_size, avg_px, last_source, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (cl_ord_id) DO UPDATE SET
                ord_id = excluded.ord_id,
                state = excluded.state,
                filled_size = excluded.filled_size,
                avg_px = excluded.avg_px,
                last_source = excluded.last_source,
                updated_at_ms = excluded.updated_at_ms
            """,
            (cl_ord_id, ord_id, state, filled_size, avg_px, source, now_ms),
        )

    def _touch_checkpoint(self, name: str, watermark_ms: int, now_ms: int) -> None:
        self.db.execute(
            """
            INSERT INTO v42_checkpoint (name, watermark_ms, updated_at_ms)
            VALUES (?, ?, ?)
            ON CONFLICT (name) DO UPDATE SET
                watermark_ms = MAX(v42_checkpoint.watermark_ms, excluded.watermark_ms),
                updated_at_ms = excluded.updated_at_ms
            """,
            (name, watermark_ms, now_ms),
        )

    @staticmethod
    def _intent_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "intent_id": row["intent_id"],
            "decision_id": row["decision_id"],
            "action": row["action"],
            "side": row["side"],
            "size": row["size"],
            "price": row["price"],
            "reduce_only": bool(row["reduce_only"]),
            "cl_ord_id": row["cl_ord_id"],
            "status": row["status"],
            "expires_at_ms": row["expires_at_ms"],
            "created_at_ms": row["created_at_ms"],
            "updated_at_ms": row["updated_at_ms"],
        }

    @staticmethod
    def _approval_dict(row: sqlite3.Row) -> dict[str, Any]:
        digest = row["approval_digest"]
        return {
            "approval_id": row["approval_id"],
            "intent_id": row["intent_id"],
            "decision_id": row["decision_id"],
            "action": row["action"],
            "approval_digest": digest,
            "approval_summary": {
                "short": digest[:16],
                "rule_version": row["rule_version"],
                "max_size": row["max_size"],
                "expires_at_ms": row["expires_at_ms"],
            },
            "rule_version": row["rule_version"],
            "approver": row["approver"],
            "max_size": row["max_size"],
            "approved_at_ms": row["approved_at_ms"],
            "expires_at_ms": row["expires_at_ms"],
            "consumed_at_ms": row["consumed_at_ms"],
        }


# ---------------------------------------------------------------------------
# 离线执行流程
# ---------------------------------------------------------------------------


def execute_intent(
    journal: Journal,
    exchange: _BaseExchange,
    intent_id_value: str,
    *,
    now_ms: int,
    fill: bool = True,
) -> dict[str, Any]:
    """离线单次执行：校验 → 置发送中 → 提交一次 → 回执 → 幂等入账。"""
    intent = journal.get_intent(intent_id_value)
    if intent is None:
        raise StateConflict(f"意图不存在: {intent_id_value}")
    base = {
        "intent_id": intent_id_value,
        "cl_ord_id": intent["cl_ord_id"],
        "decision_id": intent["decision_id"],
        "sent": 0,
        "ord_id": None,
        "fills_booked": 0,
    }
    if intent["status"] in (ST_FILLED, ST_ACKED):
        return {**base, "status": intent["status"], "reason": "ALREADY_DONE"}
    if intent["status"] in (ST_SENDING, ST_UNKNOWN):
        # 恢复期间只查原号：绝不在此处重发。
        return {**base, "status": intent["status"], "reason": "UNKNOWN_NO_RESEND"}
    if intent["status"] in (ST_EXPIRED, ST_UNSENT, ST_CONFLICT):
        return {**base, "status": intent["status"], "reason": "TERMINAL_NO_SEND"}
    if now_ms >= intent["expires_at_ms"]:
        journal.expire_due(now_ms=now_ms)
        current = journal.get_intent(intent_id_value)
        return {
            **base,
            "status": current["status"] if current else ST_EXPIRED,
            "reason": "EXPIRED",
        }
    journal.verify_approval(intent_id_value, now_ms=now_ms)
    journal.mark_sending(intent_id_value, now_ms=now_ms)
    try:
        order = exchange.submit(
            cl_ord_id=intent["cl_ord_id"],
            side=intent["side"],
            size=intent["size"],
            price=intent["price"],
            ts_ms=now_ms,
            fill=fill,
        )
    except Exception as exc:  # 离线替身失败：置未知，恢复时只查证
        journal.record_unknown(
            intent_id_value, now_ms=now_ms, reason=f"submit_error:{type(exc).__name__}"
        )
        return {**base, "sent": 1, "status": ST_UNKNOWN, "reason": "SUBMIT_UNKNOWN"}
    journal.record_ack(
        intent_id_value, ord_id=order["ord_id"], state=order["state"], now_ms=now_ms
    )
    fills = exchange.fills(intent["cl_ord_id"])
    booked = (
        journal.book_fills(intent_id_value, fills, now_ms=now_ms) if fills else None
    )
    latest = journal.get_intent(intent_id_value)
    return {
        **base,
        "sent": 1,
        "ord_id": order["ord_id"],
        "status": latest["status"] if latest else order["state"],
        "fills_booked": booked["booked"] if booked else 0,
        "filled_size": booked["filled_size"] if booked else "0",
        "fee_sum": booked["fee_sum"] if booked else "0",
    }


def _exchange_for(db: sqlite3.Connection) -> _BaseExchange:
    """demo_cycle/场景 15 使用：文件库落同目录交换日志，内存库用进程内替身。"""
    path = _db_path(db)
    if path is None:
        key = id(db)
        registry = _MEMORY_EXCHANGES
        exchange = registry.get(key)
        if exchange is None:
            exchange = MemoryExchange()
            registry[key] = exchange
        return exchange
    return JsonlExchange(str(path) + ".exchange.jsonl")


_MEMORY_EXCHANGES: dict[int, MemoryExchange] = {}


# ---------------------------------------------------------------------------
# 崩溃演练子进程
# ---------------------------------------------------------------------------

SCENARIO_BAR_MS = (1_780_000_000_000 // HOUR_MS) * HOUR_MS
SCENARIO_DECISION_AT_MS = SCENARIO_BAR_MS + 1_000
SCENARIO_VALID_UNTIL_MS = SCENARIO_DECISION_AT_MS + DECISION_VALID_MS
SCENARIO_NOW_MS = SCENARIO_DECISION_AT_MS + 2_000

_CHILD_CODE = """
import importlib.util
import os
import sys

source = os.path.join(os.environ["V42_SRC"], "runtime", "journal.py")
spec = importlib.util.spec_from_file_location("v42_journal_child", source)
module = importlib.util.module_from_spec(spec)
sys.modules["v42_journal_child"] = module
spec.loader.exec_module(module)
module.child_run(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4])
"""


def _write_marker(path: Path) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write("ready")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def child_run(stage: str, db_path: str, exchange_path: str, marker_path: str) -> None:
    """崩溃演练子进程：在指定阶段落盘后写标记并等待父进程强杀。"""
    if stage not in ("D1", "D2", "D3"):
        raise ValueError(stage)
    db = connect(db_path)
    journal = Journal(db)
    decision = journal.ensure_decision(
        bar_ms=SCENARIO_BAR_MS,
        decision_at_ms=SCENARIO_DECISION_AT_MS,
        valid_until_ms=SCENARIO_VALID_UNTIL_MS,
        inputs=demo_inputs(SCENARIO_BAR_MS),
        source=f"crash-{stage}",
    )
    intent = journal.prepare_intent(
        decision["decision_id"],
        action=APPROVED_SAMPLE["action"],
        side=APPROVED_SAMPLE["side"],
        size=APPROVED_SAMPLE["size"],
        price=APPROVED_SAMPLE["price"],
        reduce_only=APPROVED_SAMPLE["reduce_only"],
        now_ms=SCENARIO_DECISION_AT_MS,
        expires_at_ms=min(
            SCENARIO_DECISION_AT_MS + INTENT_VALID_MS, SCENARIO_VALID_UNTIL_MS
        ),
        source=f"crash-{stage}",
    )
    journal.approve(
        intent["intent_id"],
        max_size=APPROVED_SAMPLE["max_size"],
        rule_version=APPROVED_SAMPLE["rule_version"],
        approver=APPROVED_SAMPLE["approver"],
        approved_at_ms=SCENARIO_DECISION_AT_MS,
        expires_at_ms=SCENARIO_VALID_UNTIL_MS,
    )
    if stage != "D1":
        journal.mark_sending(intent["intent_id"], now_ms=SCENARIO_NOW_MS)
        JsonlExchange(exchange_path).submit(
            cl_ord_id=intent["cl_ord_id"],
            side=APPROVED_SAMPLE["side"],
            size=APPROVED_SAMPLE["size"],
            price=APPROVED_SAMPLE["price"],
            ts_ms=SCENARIO_NOW_MS,
            fill=stage == "D3",
        )
    db.commit()
    _write_marker(Path(marker_path))
    # 等待父进程强杀；60 秒兜底退出，避免测试异常时留下常驻子进程。
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        time.sleep(0.2)
    os._exit(0)


def _launch_until_marker(
    stage: str, db_path: Path, exchange_path: Path, marker: Path
) -> dict[str, Any]:
    env = dict(os.environ)
    env["V42_SRC"] = str(Path(__file__).resolve().parents[1])
    command = [
        sys.executable,
        "-B",
        "-c",
        _CHILD_CODE,
        stage,
        str(db_path),
        str(exchange_path),
        str(marker),
    ]
    process = subprocess.Popen(
        command,
        env=env,
        cwd=env["V42_SRC"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 30.0
    ready = False
    try:
        while time.monotonic() < deadline:
            if marker.exists():
                ready = True
                break
            if process.poll() is not None:
                break
            time.sleep(0.05)
    finally:
        if process.poll() is None:
            process.kill()
    try:
        _out, err = process.communicate(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - 强杀后不应发生
        process.kill()
        _out, err = process.communicate()
    if not ready:
        raise RuntimeError(
            f"崩溃演练子进程未就绪: {stage} rc={process.returncode} stderr={err[-800:]}"
        )
    return {
        "stage": stage,
        "pid": process.pid,
        "exit_code": process.returncode,
        "killed": process.returncode != 0,
        "stderr_tail": (err or "")[-400:],
    }


def _check(checks: list[dict[str, Any]], name: str, ok: bool, detail: str = "") -> None:
    checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})


def _finalize(checks: list[dict[str, Any]]) -> None:
    failed = [item for item in checks if not item["ok"]]
    if failed:
        raise AssertionError(
            json.dumps({"failed": failed}, ensure_ascii=False, indent=2)
        )


# ---------------------------------------------------------------------------
# 验收场景 2：D1/D2/D3 强杀
# ---------------------------------------------------------------------------


def _exercise_scenario2(db: sqlite3.Connection) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    db_path = _db_path(db)
    base = (
        db_path.parent
        if db_path is not None
        else Path(tempfile.mkdtemp(prefix="v42_s2_"))
    )
    root = base / "scenario2"
    stages: list[dict[str, Any]] = []
    for stage in ("D1", "D2", "D3"):
        stage_dir = root / stage.lower()
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        stage_dir.mkdir(parents=True, exist_ok=True)
        child_db = stage_dir / "journal.sqlite"
        child_exchange = stage_dir / "exchange.jsonl"
        marker = stage_dir / "ready.marker"
        launch = _launch_until_marker(stage, child_db, child_exchange, marker)
        _check(checks, f"{stage} 父进程强杀离线子进程", launch["killed"], str(launch))
        conn = connect(child_db)
        try:
            journal = Journal(conn)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            _check(checks, f"{stage} 崩溃后库完整性", integrity == "ok", integrity)
            decision_id_value = _decision_id(
                DEFAULT_ACCOUNT, DEFAULT_STRATEGY, DEFAULT_INSTRUMENT, SCENARIO_BAR_MS
            )
            decision = journal.get_decision(decision_id_value)
            _check(checks, f"{stage} 决策快照已持久化", decision is not None, "")
            pending = journal.pending_intents()
            _check(
                checks, f"{stage} 待决意图可读", len(pending) == 1, str(len(pending))
            )
            intent = pending[0]
            events_before = [
                item["event"] for item in journal.send_log(intent["intent_id"])
            ]
            exchange = JsonlExchange(child_exchange)
            submissions_before = len(exchange.submissions())
            recovered = journal.recover(now_ms=SCENARIO_NOW_MS + 5_000)
            stage_evidence: dict[str, Any] = {
                "stage": stage,
                "killed": launch["killed"],
                "db": str(child_db),
                "exchange": str(child_exchange),
                "launch": launch,
                "integrity": integrity,
                "intent_status_before_recovery": intent["status"],
                "send_log_before_recovery": events_before,
                "exchange_submissions_before_recovery": submissions_before,
                "recover": {
                    "not_sent": len(recovered["not_sent"]),
                    "unknown": len(recovered["unknown"]),
                    "integrity": len(recovered["integrity"]),
                },
                "cl_ord_id": intent["cl_ord_id"],
            }
            if stage == "D1":
                archived = journal.get_intent(intent["intent_id"])
                submissions_after = len(exchange.submissions())
                _check(
                    checks,
                    "D1 崩溃点前未提交交易所",
                    submissions_before == 0,
                    str(submissions_before),
                )
                _check(
                    checks,
                    "D1 准备态归档为未发送且零提交",
                    archived is not None
                    and archived["status"] == ST_UNSENT
                    and submissions_after == 0,
                    f"status={archived['status'] if archived else None} subs={submissions_after}",
                )
                _check(
                    checks,
                    "D1 准备与未知可区分",
                    bool(recovered["not_sent"]) and not recovered["unknown"],
                    str(recovered),
                )
                stage_evidence.update(
                    {
                        "intent_status_after_recovery": archived["status"]
                        if archived
                        else None,
                        "exchange_submissions_after_recovery": submissions_after,
                    }
                )
            elif stage == "D2":
                submissions_after = len(exchange.submissions())
                _check(
                    checks,
                    "D2 崩溃点前已提交一次且无回执",
                    submissions_before == 1 and EV_ACK not in events_before,
                    f"subs={submissions_before} events={events_before}",
                )
                _check(
                    checks,
                    "D2 发送中恢复为未知且不重发",
                    bool(recovered["unknown"])
                    and not recovered["not_sent"]
                    and submissions_after == 1,
                    f"recovered={recovered} subs={submissions_after}",
                )
                query = journal.query_and_verify(
                    intent["cl_ord_id"], exchange, now_ms=SCENARIO_NOW_MS + 6_000
                )
                _check(
                    checks,
                    "D2 原号查证绑定回执",
                    bool(query["verified"]) and bool(query["ord_id"]),
                    str(query),
                )
                _check(
                    checks,
                    "D2 交易所提交次数为一",
                    len(exchange.submissions()) == 1,
                    str(len(exchange.submissions())),
                )
                _check(
                    checks,
                    "D2 未成交不入账",
                    conn.execute("SELECT COUNT(*) FROM v42_fill").fetchone()[0] == 0,
                    "",
                )
                stage_evidence.update(
                    {
                        "intent_status_after_recovery": journal.get_intent(
                            intent["intent_id"]
                        )["status"],
                        "exchange_submissions_after_recovery": len(
                            exchange.submissions()
                        ),
                        "query": query,
                    }
                )
            else:
                submissions_after = len(exchange.submissions())
                _check(
                    checks,
                    "D3 崩溃点前已成交未入账",
                    submissions_before == 1
                    and len(exchange.fills(intent["cl_ord_id"])) == 1
                    and EV_ACK not in events_before,
                    f"subs={submissions_before} events={events_before}",
                )
                _check(
                    checks,
                    "D3 发送中恢复为未知",
                    bool(recovered["unknown"]) and submissions_after == 1,
                    f"recovered={recovered} subs={submissions_after}",
                )
                query = journal.query_and_verify(
                    intent["cl_ord_id"], exchange, now_ms=SCENARIO_NOW_MS + 6_000
                )
                _check(
                    checks,
                    "D3 成交按原号补账一次",
                    bool(query["verified"]) and query["fills_booked"] == 1,
                    str(query),
                )
                fill_count = conn.execute("SELECT COUNT(*) FROM v42_fill").fetchone()[0]
                _check(checks, "D3 成交行唯一", fill_count == 1, str(fill_count))
                trade_rows = conn.execute(
                    "SELECT COUNT(*) FROM v42_ledger WHERE event_type = 'TRADE'"
                ).fetchone()[0]
                _check(checks, "D3 成交量入账一次", trade_rows == 1, str(trade_rows))
                _check(
                    checks,
                    "D3 意图终态为已成交",
                    journal.get_intent(intent["intent_id"])["status"] == ST_FILLED,
                    journal.get_intent(intent["intent_id"])["status"],
                )
                fee_rows = conn.execute(
                    "SELECT signed_amount FROM v42_ledger WHERE event_type = 'FEE'"
                ).fetchall()
                expected_fee = -(
                    _d(APPROVED_SAMPLE["size"])
                    * _d(APPROVED_SAMPLE["price"])
                    * FEE_RATE
                )
                fee_sum = sum(
                    (_d(item["signed_amount"]) for item in fee_rows), Decimal(0)
                )
                _check(
                    checks,
                    "D3 费用按来源入账一次",
                    len(fee_rows) == 1 and fee_sum == expected_fee,
                    f"rows={len(fee_rows)} sum={_s(fee_sum)} expected={_s(expected_fee)}",
                )
                repeat = journal.query_and_verify(
                    intent["cl_ord_id"], exchange, now_ms=SCENARIO_NOW_MS + 7_000
                )
                fill_count_after = conn.execute(
                    "SELECT COUNT(*) FROM v42_fill"
                ).fetchone()[0]
                fee_after = conn.execute(
                    "SELECT signed_amount FROM v42_ledger WHERE event_type = 'FEE'"
                ).fetchall()
                fee_sum_after = sum(
                    (_d(item["signed_amount"]) for item in fee_after), Decimal(0)
                )
                _check(
                    checks,
                    "D3 重复补账不重复入账",
                    repeat["fills_booked"] == 0
                    and fill_count_after == 1
                    and fee_sum_after == expected_fee,
                    f"repeat={repeat} fills={fill_count_after} fee={_s(fee_sum_after)}",
                )
                _check(
                    checks,
                    "D3 交易所提交次数为一",
                    len(exchange.submissions()) == 1,
                    str(len(exchange.submissions())),
                )
                stage_evidence.update(
                    {
                        "intent_status_after_recovery": journal.get_intent(
                            intent["intent_id"]
                        )["status"],
                        "exchange_submissions_after_recovery": len(
                            exchange.submissions()
                        ),
                        "query": query,
                        "repeat_query": repeat,
                        "fill_rows": fill_count_after,
                        "fee_sum": _s(fee_sum_after),
                        "expected_fee": _s(expected_fee),
                    }
                )
            stages.append(stage_evidence)
        finally:
            conn.close()
    _finalize(checks)
    return {
        "scenario": 2,
        "generated_at_ms": int(time.time() * 1000),
        "stages": stages,
        "assertions": checks,
        "passed": True,
        "note": "父进程在 D1/D2/D3 强杀自行启动的离线子进程（各自独立临时库），"
        "交易所为持久 JSONL，验证最多一次提交、未知不重发、成交不重复入账。",
    }


# ---------------------------------------------------------------------------
# 验收场景 15：同小时唯一决策号、过期仅回放
# ---------------------------------------------------------------------------


def _exercise_scenario15(db: sqlite3.Connection) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    journal = Journal(db)
    exchange = _exchange_for(db)
    bar = SCENARIO_BAR_MS
    valid_until = bar + DECISION_VALID_MS
    first = journal.ensure_decision(
        bar_ms=bar,
        decision_at_ms=bar,
        valid_until_ms=valid_until,
        inputs=demo_inputs(bar),
        source="scenario15-first",
    )
    repeat = journal.ensure_decision(
        bar_ms=bar,
        decision_at_ms=bar + 1_000,
        valid_until_ms=valid_until,
        inputs=demo_inputs(bar),
        source="scenario15-repeat",
    )
    changed = journal.ensure_decision(
        bar_ms=bar,
        decision_at_ms=bar + 2_000,
        valid_until_ms=valid_until,
        inputs={"bar_ms": bar, "signal": "short", "source": "synthetic"},
        source="scenario15-version-change",
    )
    decision_rows = db.execute("SELECT COUNT(*) FROM v42_decision").fetchone()[0]
    attempts = db.execute("SELECT COUNT(*) FROM v42_decision_attempt").fetchone()[0]
    _check(
        checks,
        "同小时同一决策号",
        first["decision_id"] == repeat["decision_id"] == changed["decision_id"],
        first["decision_id"],
    )
    _check(checks, "同小时仅一行决策", decision_rows == 1, str(decision_rows))
    _check(checks, "重复触发只增加尝试记录", attempts == 3, str(attempts))
    _check(checks, "同小时输入变化被识别", changed["inputs_conflict"] is True, "")

    intent = journal.prepare_intent(
        first["decision_id"],
        action=APPROVED_SAMPLE["action"],
        side=APPROVED_SAMPLE["side"],
        size=APPROVED_SAMPLE["size"],
        price=APPROVED_SAMPLE["price"],
        reduce_only=APPROVED_SAMPLE["reduce_only"],
        now_ms=bar + 1_000,
        expires_at_ms=valid_until,
        source="scenario15-first",
    )
    journal.approve(
        intent["intent_id"],
        max_size=APPROVED_SAMPLE["max_size"],
        rule_version=APPROVED_SAMPLE["rule_version"],
        approver=APPROVED_SAMPLE["approver"],
        approved_at_ms=bar + 1_000,
        expires_at_ms=valid_until,
    )
    sent_first = execute_intent(
        journal, exchange, intent["intent_id"], now_ms=bar + 2_000
    )
    _check(
        checks,
        "首次触发只发送一次",
        sent_first["sent"] == 1 and sent_first["status"] == ST_FILLED,
        str(sent_first),
    )

    again = journal.prepare_intent(
        first["decision_id"],
        action=APPROVED_SAMPLE["action"],
        side=APPROVED_SAMPLE["side"],
        size=APPROVED_SAMPLE["size"],
        price=APPROVED_SAMPLE["price"],
        reduce_only=APPROVED_SAMPLE["reduce_only"],
        now_ms=bar + 3_000,
        expires_at_ms=valid_until,
        source="scenario15-repeat",
    )
    _check(
        checks,
        "同决策不产生第二意图",
        again["created"] is False and again["intent_id"] == intent["intent_id"],
        again["intent_id"],
    )
    repeat_send = execute_intent(
        journal, exchange, again["intent_id"], now_ms=bar + 3_000
    )
    _check(
        checks,
        "重复触发零补单",
        repeat_send["sent"] == 0 and len(exchange.submissions()) == 1,
        f"{repeat_send} subs={len(exchange.submissions())}",
    )

    # 模拟进程重启：新连接、新 Journal 实例跨过信号有效期。
    path = _db_path(db)
    conn2 = connect(path) if path is not None else db
    try:
        restarted = Journal(conn2)
        after_restart = restarted.ensure_decision(
            bar_ms=bar,
            decision_at_ms=bar + 4_000,
            valid_until_ms=valid_until,
            inputs=demo_inputs(bar),
            source="scenario15-restart",
        )
        _check(
            checks,
            "重启后同小时仍同号",
            after_restart["decision_id"] == first["decision_id"]
            and after_restart["created"] is False,
            after_restart["decision_id"],
        )
        original_expired = None
        try:
            restarted.prepare_intent(
                first["decision_id"],
                action="CLOSE",
                side="sell",
                size=APPROVED_SAMPLE["size"],
                price=APPROVED_SAMPLE["price"],
                reduce_only=True,
                now_ms=valid_until + 1_000,
                source="scenario15-restart-expired",
            )
        except ExpiredError as exc:
            original_expired = str(exc)
        _check(
            checks,
            "重启跨过原信号有效期拒绝新意图",
            original_expired is not None,
            original_expired or "",
        )
        next_bar = bar + HOUR_MS
        next_decision = restarted.ensure_decision(
            bar_ms=next_bar,
            decision_at_ms=next_bar,
            valid_until_ms=next_bar + DECISION_VALID_MS,
            inputs=demo_inputs(next_bar),
            source="scenario15-next-hour",
        )
        next_intent = restarted.prepare_intent(
            next_decision["decision_id"],
            action=APPROVED_SAMPLE["action"],
            side=APPROVED_SAMPLE["side"],
            size=APPROVED_SAMPLE["size"],
            price=APPROVED_SAMPLE["price"],
            reduce_only=APPROVED_SAMPLE["reduce_only"],
            now_ms=next_bar + 1_000,
            expires_at_ms=next_bar + DECISION_VALID_MS,
            source="scenario15-next-hour",
        )
        restarted.approve(
            next_intent["intent_id"],
            max_size=APPROVED_SAMPLE["max_size"],
            rule_version=APPROVED_SAMPLE["rule_version"],
            approver=APPROVED_SAMPLE["approver"],
            approved_at_ms=next_bar + 1_000,
            expires_at_ms=next_bar + DECISION_VALID_MS,
        )
        late = next_bar + DECISION_VALID_MS + 1_000
        expired_prepare = None
        try:
            restarted.prepare_intent(
                next_decision["decision_id"],
                action="CLOSE",
                side="sell",
                size=APPROVED_SAMPLE["size"],
                price=APPROVED_SAMPLE["price"],
                reduce_only=True,
                now_ms=late,
                source="scenario15-late",
            )
        except ExpiredError as exc:
            expired_prepare = str(exc)
        _check(
            checks,
            "过期信号拒绝新意图",
            expired_prepare is not None,
            expired_prepare or "",
        )
        expired = restarted.expire_due(now_ms=late)
        expired_status = restarted.get_intent(next_intent["intent_id"])["status"]
        _check(
            checks,
            "过期意图归档",
            expired_status == ST_EXPIRED and bool(expired["expired"]),
            expired_status,
        )
        late_send = execute_intent(
            restarted, exchange, next_intent["intent_id"], now_ms=late
        )
        _check(
            checks,
            "过期信号仅回放不发单",
            late_send["sent"] == 0 and len(exchange.submissions()) == 1,
            f"{late_send} subs={len(exchange.submissions())}",
        )
        poll_again = execute_intent(
            restarted, exchange, next_intent["intent_id"], now_ms=late + 1_000
        )
        _check(
            checks,
            "过期后轮询仍零发送",
            poll_again["sent"] == 0 and len(exchange.submissions()) == 1,
            f"{poll_again} subs={len(exchange.submissions())}",
        )
    finally:
        if conn2 is not db:
            conn2.close()
    _finalize(checks)
    return {
        "scenario": 15,
        "generated_at_ms": int(time.time() * 1000),
        "decision_id": first["decision_id"],
        "hour_key": bar,
        "decision_rows": decision_rows,
        "attempts": attempts,
        "attempts_total": db.execute(
            "SELECT COUNT(*) FROM v42_decision_attempt"
        ).fetchone()[0],
        "sent_total": len(exchange.submissions()),
        "expired_status": ST_EXPIRED,
        "assertions": checks,
        "passed": True,
        "note": "同一小时仅一个决策号；重复触发只增尝试记录；重启跨过有效期后仅回放，补单数为零。",
    }


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def exercise(db: sqlite3.Connection, scenario: int) -> dict[str, Any]:
    """实际执行验收场景 2 或 15，断言后把 JSON 证据写入 v42_evidence。"""
    if scenario == 2:
        payload = _exercise_scenario2(db)
    elif scenario == 15:
        payload = _exercise_scenario15(db)
    else:
        raise ValueError(f"不支持的场景: {scenario}")
    Journal(db).record_evidence(scenario, payload, at_ms=int(time.time() * 1000))
    return payload


def demo_cycle(
    db: sqlite3.Connection,
    *,
    can_open: bool,
    bar_ms: int,
    now_ms: int,
    contracts: Any = None,
    price: Any = None,
    equity: Any = 5000,
    available: Any = 5000,
    margin_pct: Any = 5,
    cap: Any = 50,
    tier_cap: Any = 50,
    state: str = "NORMAL",
    approved_max_size: Any = None,
) -> dict[str, Any]:
    """合成策略离线单周期：can_open=False 必禁发；同小时重复触发零补单。

    新增具名参数只做覆盖，不带这些参数的旧调用行为不变：
    ``contracts`` 默认沿用 0.01 张夹具，``price`` 默认 47550；
    目标名义 = 张数 × 0.01 BTC/张 × 价格。全仓预算参数
    ``equity``/``available``/``margin_pct``/``cap``/``tier_cap``/``state``
    默认 5000/5000/5%/50/50/NORMAL。``approved_max_size`` 是独立显式
    审批上限，默认沿用原夹具 0.01；夹具张数超过它即阻断，绝不由张数
    自动放大审批额度。杠杆与审批门禁都在首次准备意图之前执行；拒绝、
    输入冲突或审批不足时只留审计，不建意图、不写发送日志。
    """
    if now_ms < bar_ms:
        raise ValueError("now_ms 不得早于 bar_ms")
    journal = Journal(db)
    exchange = _exchange_for(db)
    hour = bar_ms - bar_ms % HOUR_MS
    valid_until = hour + DECISION_VALID_MS
    decision = journal.ensure_decision(
        bar_ms=hour,
        decision_at_ms=hour,
        valid_until_ms=valid_until,
        inputs=demo_inputs(hour),
        source="demo_cycle",
    )
    result: dict[str, Any] = {
        "decision_id": decision["decision_id"],
        "decision_created": decision["created"],
        "hour_key": hour,
        "valid_until_ms": valid_until,
        "cl_ord_id": None,
        "sent": 0,
        "status": "",
        "reason": None,
        "fills": [],
        "leverage_decision": None,
        "leverage_reused": False,
        "leverage_audit_id": None,
        "notional": None,
        "approved_max_size": None,
        "approval_ok": None,
    }
    if not can_open:
        # 安全闸：策略/风控未放行时只留快照，不准备意图、不写发送日志。
        result.update(
            {
                "status": "BLOCKED",
                "reason": "can_open_false",
                "exchange_submissions": len(exchange.submissions()),
            }
        )
        return result
    if now_ms >= valid_until:
        journal.expire_due(now_ms=now_ms)
        result.update(
            {
                "status": ST_EXPIRED,
                "reason": "signal_expired_replay_only",
                "exchange_submissions": len(exchange.submissions()),
            }
        )
        return result

    # ---- 全仓杠杆门禁：必须先于首次 prepare_intent ----
    try:
        contracts_value = _s(
            APPROVED_SAMPLE["size"] if contracts is None else contracts
        )
        price_value = _s(APPROVED_SAMPLE["price"] if price is None else price)
        notional_value = _d(contracts_value) * _d(CONTRACT_BTC) * _d(price_value)
        notional_text = _s(notional_value)
    except (ArithmeticError, ValueError, TypeError):
        result.update(
            {
                "status": "BLOCKED",
                "reason": "invalid_fixture_inputs",
                "leverage_decision": {
                    "allowed": False,
                    "leverage": None,
                    "reason": "INVALID_NOTIONAL",
                    "initial_margin": None,
                },
                "exchange_submissions": len(exchange.submissions()),
            }
        )
        return result

    # 审批上限必须显式独立：默认沿用原夹具 0.01，绝不按张数自动放大。
    try:
        approved_limit_value = _s(
            APPROVED_SAMPLE["max_size"]
            if approved_max_size is None
            else approved_max_size
        )
        if _d(approved_limit_value) <= 0:
            raise ValueError("审批上限必须为正")
    except (ArithmeticError, ValueError, TypeError):
        result.update(
            {
                "status": "BLOCKED",
                "reason": "invalid_approved_max_size",
                "exchange_submissions": len(exchange.submissions()),
            }
        )
        return result

    leverage_decision = _allocate_leverage(
        notional=notional_value,
        equity=equity,
        available=available,
        margin_pct=margin_pct,
        cap=cap,
        tier_cap=tier_cap,
        state=state,
    )
    state_text = state.strip().upper() if isinstance(state, str) else repr(state)
    audit = journal.ensure_leverage_decision(
        decision_id=decision["decision_id"],
        hour_key=hour,
        state=state_text,
        contracts=contracts_value,
        price=price_value,
        contract_btc=CONTRACT_BTC,
        notional=notional_text,
        equity=_audit_text(equity),
        available=_audit_text(available),
        margin_pct=_audit_text(margin_pct),
        cap=_audit_text(cap),
        tier_cap=_audit_text(tier_cap),
        approved_max_size=approved_limit_value,
        decision=leverage_decision,
        now_ms=now_ms,
    )
    # 无论本次重算结论如何，对外都呈现该决策号首次持久化的结论。
    result.update(
        {
            "leverage_decision": audit["decision"],
            "leverage_reused": audit["reused"],
            "leverage_audit_id": audit["audit_id"],
            "notional": notional_text,
            "contracts": contracts_value,
            "approved_max_size": approved_limit_value,
            "approval_ok": audit["approval_ok"],
        }
    )
    if audit["conflict"]:
        # 同一决策号输入变化：沿用首次结论但阻断本轮，绝不发单。
        result.update(
            {
                "status": "BLOCKED",
                "reason": "leverage_input_conflict",
                "exchange_submissions": len(exchange.submissions()),
            }
        )
        return result
    if not audit["decision"]["allowed"]:
        result.update(
            {
                "status": "BLOCKED",
                "reason": "leverage_rejected",
                "exchange_submissions": len(exchange.submissions()),
            }
        )
        return result
    if not audit["approval_ok"]:
        # 夹具张数超出显式审批上限：不自动放大审批，直接阻断。
        result.update(
            {
                "status": "BLOCKED",
                "reason": "approval_size_exceeded",
                "exchange_submissions": len(exchange.submissions()),
            }
        )
        return result

    max_size = approved_limit_value
    intent = journal.prepare_intent(
        decision["decision_id"],
        action=APPROVED_SAMPLE["action"],
        side=APPROVED_SAMPLE["side"],
        size=contracts_value,
        price=price_value,
        reduce_only=APPROVED_SAMPLE["reduce_only"],
        now_ms=now_ms,
        expires_at_ms=min(now_ms + INTENT_VALID_MS, valid_until),
        source="demo_cycle",
    )
    result["cl_ord_id"] = intent["cl_ord_id"]
    journal.approve(
        intent["intent_id"],
        max_size=max_size,
        rule_version=APPROVED_SAMPLE["rule_version"],
        approver=APPROVED_SAMPLE["approver"],
        approved_at_ms=now_ms,
        expires_at_ms=valid_until,
    )
    executed = execute_intent(journal, exchange, intent["intent_id"], now_ms=now_ms)
    status = executed["status"]
    if executed["sent"] == 0 and executed.get("reason") == "ALREADY_DONE":
        status = "ALREADY_FILLED" if executed["status"] == ST_FILLED else "ALREADY_DONE"
    result.update(
        {
            "sent": executed["sent"],
            "status": status,
            "reason": executed.get("reason"),
            "ord_id": executed.get("ord_id"),
            "fills": [
                {
                    "fill_id": item["fill_id"],
                    "size": item["size"],
                    "price": item["price"],
                    "fee": item["fee"],
                }
                for item in exchange.fills(intent["cl_ord_id"])
            ],
            "exchange_submissions": len(exchange.submissions()),
        }
    )
    return result
