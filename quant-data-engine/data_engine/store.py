"""SQLite 原始事件、规范版本和按时点读取。"""

import json
import sqlite3
from collections import Counter
from contextlib import contextmanager

from .contracts import (
    BASIS,
    canonicalize,
    digest,
    positive_integer,
    required_text,
    stable_json,
    stamp,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_market_events (
    raw_id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS data_quality_events (
    issue_id TEXT PRIMARY KEY, raw_id TEXT, payload TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS instrument_master (
    instrument_id TEXT PRIMARY KEY, identity TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS published_versions (
    publish_seq INTEGER PRIMARY KEY, version_id TEXT NOT NULL UNIQUE,
    raw_id TEXT NOT NULL REFERENCES raw_market_events(raw_id),
    kind TEXT NOT NULL, instrument_id TEXT NOT NULL, logical_key TEXT NOT NULL,
    revision_seq INTEGER NOT NULL, event_time TEXT NOT NULL, available_at TEXT,
    availability_basis TEXT NOT NULL, eligible INTEGER NOT NULL, payload TEXT NOT NULL,
    UNIQUE(logical_key, revision_seq)
);
CREATE INDEX IF NOT EXISTS published_lookup
ON published_versions(kind, instrument_id, event_time, available_at, revision_seq);
CREATE INDEX IF NOT EXISTS published_replay
ON published_versions(available_at, publish_seq);
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT PRIMARY KEY, payload TEXT NOT NULL
);
"""


class DataEngine:
    def __init__(self, path):
        self.path = path
        with self.connection() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def connection(self, *, write=False):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ingest(self, events):
        """逐条保留原文和校验结果，事务失败可从文件开头重试。"""
        counts = Counter()
        for raw in events:
            with self.connection(write=True) as conn:
                counts[self._ingest_one(conn, raw)] += 1
        return dict(counts)

    def _ingest_one(self, conn, raw):
        raw_id = None
        try:
            if not isinstance(raw, dict):
                raise ValueError("每条事件必须为 JSON 对象")
            raw_id = digest(
                [
                    *(
                        required_text(raw[field])
                        for field in ("source_id", "instrument_id", "kind", "event_id")
                    ),
                    *(
                        raw.get(field)
                        for field in ("price_type", "calendar_id", "timeframe", "field")
                    ),
                ]
            )
            payload_hash = digest(raw)
            existing = conn.execute(
                "SELECT payload_hash FROM raw_market_events WHERE raw_id = ?", (raw_id,)
            ).fetchone()
            if existing:
                if existing["payload_hash"] == payload_hash:
                    rejected = conn.execute(
                        "SELECT 1 FROM data_quality_events WHERE issue_id = ?",
                        (digest([raw_id, raw]),),
                    ).fetchone()
                    return "rejected" if rejected else "duplicate"
                raise ValueError("同一原始事件键收到不同内容")
            conn.execute(
                "INSERT INTO raw_market_events VALUES (?, ?, ?)",
                (raw_id, payload_hash, stable_json(raw)),
            )
            record, key, event_time = canonicalize(raw)
            revision_seq = positive_integer(record["revision_seq"])
            if revision_seq > 2**63 - 1:
                raise ValueError("修订号超出存储范围")
            logical_key = stable_json(key)
            identity = stable_json(
                [
                    record[field]
                    for field in ("exchange", "market_type", "exchange_symbol")
                ]
            )
            known = conn.execute(
                "SELECT identity FROM instrument_master WHERE instrument_id = ?",
                (record["instrument_id"],),
            ).fetchone()
            if known and known["identity"] != identity:
                raise ValueError("instrument_id 指向不同交易所、产品类型或代码")
            record["raw_id"] = raw_id
            record["content_hash"] = digest(record)
            record["version_id"] = digest([key, revision_seq, record["content_hash"]])
            eligible = record["quality_status"] == "valid" and record.get(
                "is_final", True
            )
            conn.execute(
                """INSERT INTO published_versions
                (version_id, raw_id, kind, instrument_id, logical_key, revision_seq,
                 event_time, available_at, availability_basis, eligible, payload)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record["version_id"],
                    raw_id,
                    record["kind"],
                    record["instrument_id"],
                    logical_key,
                    revision_seq,
                    event_time,
                    record["available_at"],
                    record["availability_basis"],
                    eligible,
                    stable_json(record),
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO instrument_master VALUES (?, ?)",
                (record["instrument_id"], identity),
            )
            return "stored"
        except (KeyError, TypeError, ValueError, sqlite3.IntegrityError) as error:
            conn.execute(
                "INSERT OR IGNORE INTO data_quality_events VALUES (?, ?, ?, ?)",
                (digest([raw_id, raw]), raw_id, stable_json(raw), str(error)),
            )
            return "rejected"

    @staticmethod
    def visible(
        conn, kind, instruments, as_of, bases, *, start=None, end=None, final_only=True
    ):
        cutoff = stamp(as_of)
        instruments = tuple(sorted(set(instruments)))
        bases = tuple(sorted(set(bases)))
        if set(bases) - BASIS or "unknown" in bases:
            raise ValueError("决策读取只接受 observed 或 estimated")
        if not instruments or not bases:
            return []
        filters = [
            "kind = ?",
            "instrument_id IN (" + ",".join("?" for _ in instruments) + ")",
            "available_at <= ?",
            "availability_basis IN (" + ",".join("?" for _ in bases) + ")",
        ]
        params = [kind, *instruments, cutoff, *bases]
        if final_only:
            filters.append("eligible = 1")
        if start is not None:
            filters.append("event_time >= ?")
            params.append(stamp(start))
        if end is not None:
            filters.append("event_time < ?")
            params.append(stamp(end))
        where = " AND ".join(filters)
        rows = conn.execute(
            f"""SELECT payload FROM (
              SELECT payload, instrument_id, event_time, logical_key,
                ROW_NUMBER() OVER (PARTITION BY logical_key
                  ORDER BY available_at DESC, revision_seq DESC) AS rank
              FROM published_versions WHERE {where}
            ) WHERE rank = 1 ORDER BY instrument_id, event_time, logical_key""",
            params,
        )
        return [json.loads(row["payload"]) for row in rows]

    def get_bars(
        self,
        instruments,
        timeframe,
        start_time,
        end_time,
        as_of,
        *,
        price_type="trade",
        calendar_id="UTC",
        bases=("observed",),
    ):
        with self.connection() as conn:
            return self._bars(
                conn,
                instruments,
                timeframe,
                start_time,
                end_time,
                as_of,
                price_type,
                calendar_id,
                bases,
            )

    def _bars(
        self,
        conn,
        instruments,
        timeframe,
        start,
        end,
        as_of,
        price_type,
        calendar_id,
        bases,
    ):
        if (
            timeframe != "1h"
            or price_type not in ("trade", "mark", "index")
            or stamp(start) >= stamp(end)
        ):
            raise ValueError("无效行情周期、价型或时间范围")
        rows = self.visible(
            conn, "bar", instruments, as_of, bases, start=start, end=end
        )
        return [
            row
            for row in rows
            if row["price_type"] == price_type
            and row["calendar_id"] == calendar_id
            and row["close_time"] <= stamp(as_of)
        ]

    def get_funding_history(
        self,
        instruments,
        start_time,
        end_time,
        as_of,
        *,
        settled=True,
        bases=("observed",),
    ):
        kind = "funding_settlement" if settled else "funding_observation"
        with self.connection() as conn:
            return self.visible(
                conn, kind, instruments, as_of, bases, start=start_time, end=end_time
            )

    def get_instrument_specs(
        self, instruments, *, valid_at, known_at, bases=("observed",)
    ):
        return self._rules("instrument_spec", instruments, valid_at, known_at, bases)

    def get_fee_schedules(
        self, instruments, account_tier, *, valid_at, known_at, bases=("observed",)
    ):
        return self._rules(
            "fee_schedule", instruments, valid_at, known_at, bases, account_tier
        )

    def _rules(self, kind, instruments, valid_at, known_at, bases, account_tier=""):
        instruments = tuple(sorted(set(instruments)))
        valid_at = stamp(valid_at)
        with self.connection() as conn:
            rows = self.visible(conn, kind, instruments, known_at, bases)
            revocations = self.visible(
                conn, "rule_revocation", instruments, known_at, bases
            )
        revoked = {
            (row["instrument_id"], row["rule_version"])
            for row in revocations
            if row["rule_kind"] == kind
            and row.get("account_tier", "") == account_tier
            and row["effective_from"] <= valid_at
        }
        version_field = (
            "spec_version" if kind == "instrument_spec" else "schedule_version"
        )
        selections = {
            instrument: {"status": "RULE_UNKNOWN", "value": None}
            for instrument in instruments
        }
        for row in sorted(
            rows,
            key=lambda item: (
                item["available_at"],
                item["version_seq"],
                item[version_field],
            ),
        ):
            instrument = row["instrument_id"]
            if (
                row.get("account_tier", "") != account_tier
                or (instrument, row[version_field]) in revoked
            ):
                continue
            if row["effective_from"] <= valid_at and (
                row["effective_to"] is None or valid_at < row["effective_to"]
            ):
                selections[instrument] = {"status": "valid", "value": row}
        return selections

    def iter_market_events(self, start_time, end_time, *, bases=("observed",)):
        """范围按发布时点，顺序按可得时间及持久化发布序号。"""
        bases = tuple(sorted(set(bases)))
        if set(bases) - {"observed", "estimated"}:
            raise ValueError("回放只接受 observed 或 estimated")
        if not bases:
            return
        placeholders = ",".join("?" for _ in bases)
        with self.connection() as conn:
            rows = conn.execute(
                f"""SELECT publish_seq, payload FROM published_versions
                WHERE available_at >= ? AND available_at < ? AND eligible = 1
                AND availability_basis IN ({placeholders})
                ORDER BY available_at, publish_seq""",
                (stamp(start_time), stamp(end_time), *bases),
            )
            for row in rows:
                yield {"publish_seq": row["publish_seq"], **json.loads(row["payload"])}

    @staticmethod
    def save_snapshot(conn, body):
        snapshot_id = digest(body)
        value = {**body, "snapshot_id": snapshot_id}
        payload = stable_json(value)
        conn.execute(
            "INSERT OR IGNORE INTO snapshots VALUES (?, ?)", (snapshot_id, payload)
        )
        return json.loads(payload)

    def get_snapshot(self, snapshot_id):
        """通过固定 ID 读取归档对象，供审计而非策略时点读取。"""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT payload FROM snapshots WHERE snapshot_id = ?", (snapshot_id,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def get_published_snapshot(self, snapshot_id, known_at):
        """下游读取时同时校验对象的发布时间和有效期。"""
        cutoff = stamp(known_at)
        snapshot = self.get_snapshot(snapshot_id)
        if snapshot and snapshot["available_at"] <= cutoff:
            expiry = snapshot["valid_until"]
            if expiry is None or cutoff < expiry:
                return snapshot
        return None
