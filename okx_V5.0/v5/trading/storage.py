"""一个模拟账户使用一个本地 SQLite 文件。写入者在检查业务前先争取写事务。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .guard import dispatch_guard
from .common import (
    Wire,
    clean_input,
    digest,
    encode,
    label,
    require,
    time,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journal(
    seq INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    at TEXT,
    payload TEXT NOT NULL,
    previous_hash TEXT NOT NULL,
    fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS freezes(
    incident_id TEXT PRIMARY KEY,
    at TEXT,
    reason TEXT NOT NULL,
    reference TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clients(
    intent_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions(
    decision_id TEXT PRIMARY KEY,
    hour TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL,
    inputs TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    result TEXT
);
CREATE TABLE IF NOT EXISTS approvals(
    approval_id TEXT PRIMARY KEY,
    decision_id TEXT NOT NULL REFERENCES decisions(decision_id),
    plan_hash TEXT NOT NULL,
    context_hash TEXT NOT NULL,
    body TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dispatch(
    client_id TEXT PRIMARY KEY REFERENCES clients(client_id),
    approval_id TEXT NOT NULL REFERENCES approvals(approval_id),
    intent TEXT NOT NULL,
    phase TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    send_at TEXT,
    order_id TEXT UNIQUE,
    latest TEXT,
    cancel_phase TEXT
);
CREATE TABLE IF NOT EXISTS reports(
    order_id TEXT NOT NULL,
    exchange_seq INTEGER NOT NULL,
    report TEXT NOT NULL,
    PRIMARY KEY(order_id, exchange_seq)
);
CREATE TABLE IF NOT EXISTS facts(
    seq INTEGER PRIMARY KEY,
    fact_key TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,
    event_at TEXT NOT NULL,
    exchange_seq INTEGER,
    content TEXT NOT NULL,
    decision_id TEXT
);
CREATE TABLE IF NOT EXISTS entries(
    entry_key TEXT PRIMARY KEY,
    fact_key TEXT NOT NULL REFERENCES facts(fact_key),
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reconciliations(
    seq INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    external TEXT NOT NULL,
    result TEXT NOT NULL
);
"""


class Store:
    def __init__(
        self,
        path: str | Path,
        *,
        account_id: str,
        run_id: str,
        environment: str,
        mode: str,
    ):
        require(environment == "offline", "offline_only")
        require(mode in ("replay", "paper", "shadow"), "mode.disabled")
        self.scope = {
            "environment": environment,
            "account_id": label(account_id, "account_id"),
            "run_id": label(run_id, "run_id"),
        }
        self.mode = mode
        self.path = Path(path).absolute()
        self.opening_digest = None
        self.pending_checkpoint = None
        self.recovery_cursor = None
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            tables = {
                r[0]
                for r in self.db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
            }
            # 已有但并非本产品的库不能成为落盘目标。
            if tables:
                require(
                    "settings" in tables and self.get("format") == "v5.0-trading",
                    "database.foreign",
                )
                self._check_scope()
            self.db.executescript(SCHEMA)
            with self.transaction():
                if self.get("format") is None:
                    self.set("format", "v5.0-trading")
                    self.set("identity", {**self.scope, "mode": self.mode})
                self._check_scope()
                self.restart = bool(self.get("initial"))
                self.session_reconciled = False
                if self.restart:
                    # 仅在纯回放续播时，先绑定重启记录写入前的库字节。
                    if (
                        mode == "replay"
                        and self.path.name == "trading.sqlite3"
                        and (self.path.parent / "resume.json").is_file()
                    ):
                        with self.path.open("rb") as stream:
                            self.opening_digest = hashlib.file_digest(
                                stream, "sha256"
                            ).hexdigest()
                    self.recovery_cursor = self.record(
                        "recovery_required", None, {"mode": self.mode}
                    )
            if self.restart:
                self._repair_unstarted()
        except BaseException:
            self.db.close()
            raise

    def _check_scope(self) -> None:
        identity = self.get("identity")
        require(identity == {**self.scope, "mode": self.mode}, "database.identity")

    def _repair_unstarted(self):
        """重启只回收明确未跨过发送边界的登记，存在并发投递时不抢占。"""
        rows = "SELECT client_id,approval_id FROM dispatch WHERE phase='registered' AND send_at IS NULL"
        if self.db.execute(rows).fetchone() is None:
            return
        with dispatch_guard(self.path) as exclusive:
            if not exclusive:
                return
            with self.transaction():
                for item in list(self.db.execute(rows)):
                    self.db.execute(
                        "UPDATE dispatch SET phase='blocked' WHERE client_id=? AND phase='registered' AND send_at IS NULL",
                        (item["client_id"],),
                    )
                    self.db.execute(
                        "UPDATE approvals SET revoked=1 WHERE approval_id=?",
                        (item["approval_id"],),
                    )
                    self.record(
                        "recovered_unsent",
                        None,
                        {
                            "client_order_id": item["client_id"],
                            "approval": item["approval_id"],
                        },
                    )

    @contextmanager
    def transaction(self, *, write: bool = True):
        self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def get(self, name: str, default: Any = None) -> Any:
        row = self.db.execute(
            "SELECT value FROM settings WHERE name=?", (name,)
        ).fetchone()
        return default if row is None else json.loads(row[0])

    def set(self, name: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO settings VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
            (name, encode(value)),
        )

    def record(self, kind: str, at: str | None, payload: Wire) -> str:
        clean_input(payload)
        if at is not None:
            time(at)
        previous = self.db.execute(
            "SELECT fingerprint FROM journal ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prior = previous[0] if previous else ""
        run_id = self.scope["run_id"]
        fingerprint = digest([prior, run_id, kind, at, payload])
        self.db.execute(
            "INSERT INTO journal(run_id,kind,at,payload,previous_hash,fingerprint) VALUES (?,?,?,?,?,?)",
            (run_id, kind, at, encode(payload), prior, fingerprint),
        )
        return fingerprint

    def audit(self) -> list[Wire]:
        result = []
        previous = ""
        for row in self.db.execute("SELECT * FROM journal ORDER BY seq"):
            data = dict(row)
            data["payload"] = json.loads(data["payload"])
            require(
                data["previous_hash"] == previous
                and digest(
                    [
                        previous,
                        data["run_id"],
                        data["kind"],
                        data["at"],
                        data["payload"],
                    ]
                )
                == data["fingerprint"],
                "journal.integrity",
            )
            previous = data["fingerprint"]
            result.append(data)
        return result

    def freeze(self, reason: str, at: str | None, reference: str) -> str:
        """同一故障证据重投不产生新的事件编号，其他故障独立保留。"""
        reference = label(reference, "reference")
        identifier = "lock-" + digest([self.scope, reason, at, reference])[:24]
        row = self.db.execute(
            "INSERT OR IGNORE INTO freezes VALUES (?,?,?,?)",
            (identifier, at, reason, reference),
        )
        if row.rowcount:
            self.record(
                "freeze",
                at,
                {"incident_id": identifier, "reason": reason, "reference": reference},
            )
            self.db.execute("UPDATE approvals SET revoked=1")
        return identifier

    def locks(self) -> list[Wire]:
        return [
            dict(row) for row in self.db.execute("SELECT * FROM freezes ORDER BY rowid")
        ]

    def reserve(self, intent_id: str, content: Wire) -> str:
        """持久绑定原始意图；客户号在账户及运行之间也不复用。"""
        label(intent_id, "order_intent_id")
        clean_input(content)
        signature = digest(content)
        row = self.db.execute(
            "SELECT client_id, fingerprint FROM clients WHERE intent_id=?", (intent_id,)
        ).fetchone()
        if row:
            require(row["fingerprint"] == signature, "intent_id.conflict")
            return row["client_id"]
        client = "C" + digest([self.scope, intent_id, signature])[:30]
        self.db.execute(
            "INSERT INTO clients VALUES (?,?,?,?)",
            (intent_id, client, signature, encode(content)),
        )
        return client

    def invalidate_account(self) -> None:
        self.set("account", None)
        self.db.execute("UPDATE approvals SET revoked=1")

    def close(self):
        self.db.close()
