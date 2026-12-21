"""M01 先保存原文，M02 在独立事务中校验发布。"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from .contracts import canonical, digest, instruments, normalize, stamp

SCHEMA = """
CREATE TABLE IF NOT EXISTS m01_raw(
    raw_id TEXT PRIMARY KEY, identity TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS m01_ident ON m01_raw(identity);
CREATE TABLE IF NOT EXISTS m01_batches(
    batch_id TEXT PRIMARY KEY, stream TEXT, start_cursor INTEGER, next_cursor INTEGER,
    members TEXT NOT NULL, result TEXT, ack INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS m01_cursors(stream TEXT PRIMARY KEY, next_cursor INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS m01_issues(
    issue_id TEXT PRIMARY KEY, batch_id TEXT, raw_id TEXT, original_id TEXT,
    reason TEXT NOT NULL, known_at TEXT, stream TEXT, product TEXT, kind TEXT
);
CREATE TABLE IF NOT EXISTS m01_book(
    stream TEXT PRIMARY KEY, seq INTEGER NOT NULL, last_at TEXT NOT NULL, usable INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS m02_versions(
    version_id TEXT PRIMARY KEY, raw_id TEXT NOT NULL UNIQUE REFERENCES m01_raw,
    logical_key TEXT NOT NULL, rev INTEGER NOT NULL, kind TEXT NOT NULL, product TEXT NOT NULL,
    event_time TEXT NOT NULL, available_at TEXT, basis TEXT, eligible INTEGER,
    body TEXT NOT NULL, UNIQUE(logical_key, rev)
);
CREATE INDEX IF NOT EXISTS m02_lookup ON m02_versions(kind,product,event_time,available_at);
CREATE TABLE IF NOT EXISTS m02_publications(
    seq INTEGER PRIMARY KEY, batch_id TEXT, version_id TEXT UNIQUE NOT NULL REFERENCES m02_versions
);
CREATE TABLE IF NOT EXISTS m02_snapshots(
    snapshot_id TEXT PRIMARY KEY, kind TEXT, cutoff TEXT, available_at TEXT, body TEXT, manifest TEXT
);
CREATE TABLE IF NOT EXISTS m02_inputs(
    version_id TEXT REFERENCES m02_versions, snapshot_id TEXT REFERENCES m02_snapshots,
    PRIMARY KEY(version_id, snapshot_id)
);
"""


def _raw_key(row):
    if not isinstance(row, dict):
        return digest(row)
    return digest(
        [
            row.get(key)
            for key in (
                "source_id",
                "exchange",
                "instrument_id",
                "market_type",
                "lifecycle",
                "kind",
                "event_id",
                "price_type",
                "calendar_id",
                "timeframe",
                "field",
                "channel",
            )
        ]
    )


def _safe_raw(value):
    """仅保留允许离线落盘的行情原文，拒收身份凭据类字段。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower().replace("-", "_") in {
                "secret",
                "key",
                "password",
                "access_key",
                "access_token",
                "authorization",
                "token",
                "passphrase",
                "api_key",
                "apikey",
                "api_secret",
                "signature",
                "cookie",
            }:
                raise ValueError("行情含禁止写入的敏感字段")
            _safe_raw(item)
    elif isinstance(value, list):
        for item in value:
            _safe_raw(item)


def _stream(row):
    return digest(
        [
            row.get(k)
            for k in ("source_id", "exchange", "instrument_id", "lifecycle", "channel")
        ]
    )


def _verified(index):
    row = json.loads(index["body"])
    stored = row.pop("version_id")
    if stored != index["version_id"] or digest(row) != stored:
        raise ValueError("M02 发布正文与内容指纹不符")
    if (
        row["available_at"],
        row["availability_basis"],
        row["instrument_id"],
        row["kind"],
        row["revision_seq"],
        row["raw_id"],
    ) != (
        index["available_at"],
        index["basis"],
        index["product"],
        index["kind"],
        index["rev"],
        index["raw_id"],
    ):
        raise ValueError("M02 发布时间、证据或身份与索引不符")
    row["version_id"] = stored
    return row


def _advance_stream(conn, row):
    """盘口按前序引用判断，断点后只接受可重建的全量快照。"""
    key = _stream(row)
    state = conn.execute("SELECT * FROM m01_book WHERE stream=?", (key,)).fetchone()
    seq, previous, action = row["sequence"], row["previous"], row["action"]
    if not row["available_at"] or row["quality_status"] != "valid":
        raise ValueError("盘口缺可靠的可用时点或质量证据")
    if state and row["available_at"] < state["last_at"]:
        raise ValueError("盘口接收顺序不可靠")
    if action == "snapshot":
        ok = previous == -1 and seq >= 0
    else:
        ok = state and state["usable"] and previous == state["seq"]
        if action == "reset":
            ok = ok and 0 <= seq < previous and row.get("reset_confirmed") is True
        elif action == "heartbeat":
            ok = ok and seq == previous
            if ok:
                prior = conn.execute(
                    """SELECT v.* FROM m02_versions v JOIN m02_publications p USING(version_id)
                        WHERE kind='book' AND product=? AND available_at=? AND json_extract(body,'$.channel')=?
                        AND json_extract(body,'$.source_id')=? AND json_extract(body,'$.lifecycle')=?
                        ORDER BY p.seq DESC LIMIT 1""",
                    (
                        row["instrument_id"],
                        state["last_at"],
                        row["channel"],
                        row["source_id"],
                        row["lifecycle"],
                    ),
                ).fetchone()
                last = _verified(prior) if prior else None
                ok = last and all(
                    Decimal(row[k]) == Decimal(last[k])
                    for k in ("bid_size", "ask_size")
                )
        else:
            ok = ok and seq > previous
    if not ok:
        conn.execute("UPDATE m01_book SET usable=0 WHERE stream=?", (key,))
        raise ValueError(f"BOOK_GAP previous={previous} sequence={seq}")
    conn.execute(
        "INSERT OR REPLACE INTO m01_book VALUES (?,?,?,1)",
        (key, seq, row["available_at"]),
    )


class Store:
    def __init__(self, path, *, allow_estimated=False):
        self.path = Path(path)
        if type(allow_estimated) is not bool:
            raise ValueError("估计时点必须显式开启")
        self.allow_estimated = allow_estimated
        with self.transaction() as conn:
            names = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if names and "m01_raw" not in names:
                raise ValueError("拒绝写入其他用途的 SQLite 文件")
            conn.executescript(SCHEMA)

    @contextmanager
    def transaction(self, *, write=False):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def cursor(self, stream):
        with self.transaction() as conn:
            found = conn.execute(
                "SELECT next_cursor FROM m01_cursors WHERE stream=?", (stream,)
            ).fetchone()
            return 0 if not found else found[0]

    def stage(self, records, *, stream=None, cursor=None, next_cursor=None):
        """接收原文后先提交。游标与发布分开确认，允许崩溃后重读。"""
        records = list(records)
        if not records:
            raise ValueError("EMPTY_BATCH 未收到记录")
        if stream is not None:
            if (
                not isinstance(stream, str)
                or not stream
                or type(cursor) is not int
                or cursor < 0
            ):
                raise ValueError("流名称或读取位置无效")
            if next_cursor is None:
                next_cursor = cursor + len(records)
            if type(next_cursor) is not int or next_cursor != cursor + len(records):
                raise ValueError("游标跳接")
        elif cursor is not None or next_cursor is not None:
            raise ValueError("指定游标时必须同时提供数据流")
        with self.transaction(write=True) as conn:
            members = []
            for raw in records:
                _safe_raw(raw)
                raw_id = digest(raw)
                members.append(raw_id)
                conn.execute(
                    "INSERT OR IGNORE INTO m01_raw VALUES(?,?,?)",
                    (raw_id, _raw_key(raw), canonical(raw)),
                )
            batch_id = digest([stream, cursor, next_cursor, members])
            if stream is not None:
                saved = conn.execute(
                    "SELECT next_cursor FROM m01_cursors WHERE stream=?", (stream,)
                ).fetchone()
                if (saved[0] if saved else 0) != cursor:
                    raise ValueError("游标与最后确认位置不符")
            conn.execute(
                "INSERT OR IGNORE INTO m01_batches(batch_id,stream,start_cursor,next_cursor,members) VALUES(?,?,?,?,?)",
                (batch_id, stream, cursor, next_cursor, canonical(members)),
            )
        return batch_id

    @staticmethod
    def _batch(conn, batch_id):
        row = conn.execute(
            "SELECT * FROM m01_batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
        if not row:
            raise KeyError("未知批次")
        return row

    def read_batch(self, batch_id):
        with self.transaction() as conn:
            row = self._batch(conn, batch_id)
            refs = json.loads(row["members"])
            return {
                "batch_id": batch_id,
                "stream": row["stream"],
                "cursor": row["start_cursor"],
                "next_cursor": row["next_cursor"],
                "acknowledged": bool(row["ack"]),
                "raw_ids": refs,
                "records": [self._raw(conn, ref) for ref in refs],
            }

    @staticmethod
    def _raw(conn, raw_id):
        found = conn.execute(
            "SELECT payload FROM m01_raw WHERE raw_id=?", (raw_id,)
        ).fetchone()
        if not found:
            raise KeyError("找不到原始证据")
        value = json.loads(found[0])
        if digest(value) != raw_id:
            raise ValueError("原始证据指纹不符")
        return value

    def raw(self, raw_id):
        with self.transaction() as conn:
            return self._raw(conn, raw_id)

    def _record(self, conn, batch_id, raw_id):
        raw = self._raw(conn, raw_id)
        existing = conn.execute(
            "SELECT raw_id FROM m01_raw WHERE identity=? ORDER BY rowid LIMIT 1",
            (_raw_key(raw),),
        ).fetchone()[0]
        try:
            if existing != raw_id:
                raise ValueError("RAW_CONFLICT 同一来源编号内容不一致")
            if conn.execute(
                "SELECT 1 FROM m02_versions WHERE raw_id=?", (raw_id,)
            ).fetchone():
                return "duplicate"
            row, key, event = normalize(raw)
            key = canonical(key)
            prior = conn.execute(
                "SELECT raw_id FROM m02_versions WHERE logical_key=? AND rev=?",
                (key, row["revision_seq"]),
            ).fetchone()
            if prior:
                existing = prior[0]
                original = self._raw(conn, existing)
                if {k: v for k, v in original.items() if k != "event_id"} == {
                    k: v for k, v in raw.items() if k != "event_id"
                }:
                    return "duplicate"
                raise ValueError("REVISION_CONFLICT 同一修订内容冲突")
            if row["kind"] == "book":
                _advance_stream(conn, row)
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            row = raw if isinstance(raw, dict) else {}
            known_at = None
            if row.get("available_at"):
                try:
                    known_at = stamp(row["available_at"])
                except (ValueError, TypeError, OverflowError):
                    known_at = None
            reason = str(error)
            conn.execute(
                "INSERT OR IGNORE INTO m01_issues VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    digest([raw_id, reason]),
                    batch_id,
                    raw_id,
                    existing if existing != raw_id else None,
                    reason,
                    known_at,
                    _stream(row),
                    str(row.get("instrument_id", "")),
                    str(row.get("kind", "")),
                ),
            )
            return "quarantined"
        row["raw_id"] = raw_id
        row["version_id"] = digest(row)
        eligible = (
            row["quality_status"] == "valid"
            and row.get("is_final", True)
            and row["availability_basis"] != "unknown"
        )
        # 同一来源、同一生命周期的明确作废作为控制事件发布。部分线和时点不明的行只留档。
        revoked = (
            row["quality_status"] == "invalid"
            and row.get("is_final", True)
            and row["availability_basis"] != "unknown"
        )
        conn.execute(
            "INSERT INTO m02_versions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                row["version_id"],
                raw_id,
                key,
                row["revision_seq"],
                row["kind"],
                row["instrument_id"],
                event,
                row["available_at"],
                row["availability_basis"],
                eligible,
                canonical(row),
            ),
        )
        if eligible or revoked:
            conn.execute(
                "INSERT INTO m02_publications(batch_id,version_id) VALUES(?,?)",
                (batch_id, row["version_id"]),
            )
        return "published" if eligible else "revoked" if revoked else "retained"

    def publish(self, batch_id):
        """只有规范行、发布序号及批次回执全部成功才可供下游读取。"""
        with self.transaction(write=True) as conn:
            row = self._batch(conn, batch_id)
            members = json.loads(row["members"])
            if row["result"]:
                return {**json.loads(row["result"]), "replayed": True}
            counts = Counter(self._record(conn, batch_id, x) for x in members)
            result = {"batch_id": batch_id, "counts": dict(counts), "replayed": False}
            conn.execute(
                "UPDATE m01_batches SET result=? WHERE batch_id=?",
                (canonical(result), batch_id),
            )
            return result

    def acknowledge(self, batch_id):
        with self.transaction(write=True) as conn:
            row = self._batch(conn, batch_id)
            if not row["result"]:
                raise ValueError("未持久发布，不能推进游标")
            if row["ack"]:
                return row["next_cursor"]
            stream = row["stream"]
            if stream is not None:
                prev = conn.execute(
                    "SELECT next_cursor FROM m01_cursors WHERE stream=?", (stream,)
                ).fetchone()
                if (prev[0] if prev else 0) != row["start_cursor"]:
                    raise ValueError("游标竞争或跳接")
                conn.execute(
                    "INSERT OR REPLACE INTO m01_cursors VALUES(?,?)",
                    (stream, row["next_cursor"]),
                )
            conn.execute("UPDATE m01_batches SET ack=1 WHERE batch_id=?", (batch_id,))
            return row["next_cursor"]

    def ingest(self, records, *, stream=None, cursor=None, next_cursor=None, ack=True):
        batch = self.stage(
            records, stream=stream, cursor=cursor, next_cursor=next_cursor
        )
        result = self.publish(batch)
        if ack:
            self.acknowledge(batch)
        return result

    def issues(self):
        with self.transaction() as conn:
            return [
                dict(row)
                for row in conn.execute("SELECT * FROM m01_issues ORDER BY rowid")
            ]

    def _visible(
        self,
        conn,
        kind,
        ids,
        as_of,
        *,
        start=None,
        end=None,
        source=None,
        all_revisions=False,
        include_revoked=False,
    ):
        ids = instruments(ids)
        filters = [
            "kind=?",
            "product IN (" + ",".join("?" for _ in ids) + ")",
            "available_at<=?",
        ]
        params = [kind, *ids, stamp(as_of)]
        if not self.allow_estimated:
            filters.append("basis='observed'")
        if start is not None:
            filters.append("event_time>=?")
            params.append(stamp(start))
        if end is not None:
            filters.append("event_time<?")
            params.append(stamp(end))
        if source is not None:
            filters.append("json_extract(body,'$.source_id')=?")
            params.append(source)
        where = " AND ".join(filters)
        # 先过滤发布时间，再选修订，最后排除不可消费的作废事件。提前排除会错误复活旧版。
        sql = f"""WITH ranked AS (
            SELECT v.*,p.seq, row_number() OVER (PARTITION BY logical_key ORDER BY rev DESC) AS rank
            FROM m02_versions v JOIN m02_publications p USING(version_id) WHERE {where})
            SELECT * FROM ranked {"WHERE rank=1" if not all_revisions else ""} ORDER BY event_time,seq"""
        selected = [_verified(r) for r in conn.execute(sql, params)]
        return (
            selected
            if include_revoked
            else [r for r in selected if r["quality_status"] == "valid"]
        )

    def iter_market_events(self, start, end):
        if stamp(start) >= stamp(end):
            raise ValueError("可得时段为空")
        with self.transaction() as conn:
            query = """SELECT seq,batch_id,v.* FROM m02_versions v JOIN m02_publications p USING(version_id)
                  WHERE available_at>=? AND available_at<? AND (basis='observed' OR ?)
                  ORDER BY available_at,seq"""
            events = conn.execute(
                query, (stamp(start), stamp(end), self.allow_estimated)
            ).fetchall()
        for r in events:
            yield {
                "publication_seq": r["seq"],
                "batch_id": r["batch_id"],
                "event": _verified(r),
            }

    @staticmethod
    def _save(conn, kind, body, rows, options):
        inputs = [
            {
                k: row[k]
                for k in (
                    "version_id",
                    "raw_id",
                    "available_at",
                    "availability_basis",
                    "data_version",
                )
            }
            for row in rows
        ]
        manifest = {
            "inputs": sorted(inputs, key=lambda x: x["version_id"]),
            "config": options,
            "producer": "m02-v5.0",
        }
        ident = digest([kind, body, manifest])
        conn.execute(
            "INSERT OR IGNORE INTO m02_snapshots VALUES(?,?,?,?,?,?)",
            (
                ident,
                kind,
                body["as_of"],
                body["available_at"],
                canonical(body),
                canonical(manifest),
            ),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO m02_inputs VALUES(?,?)",
            [(x["version_id"], ident) for x in inputs],
        )
        return ident

    def get_snapshot(self, snapshot_id, as_of):
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM m02_snapshots WHERE snapshot_id=? AND available_at<=?",
                (snapshot_id, stamp(as_of)),
            ).fetchone()
            if not row:
                return None
            body, manifest = json.loads(row["body"]), json.loads(row["manifest"])
            if digest([row["kind"], body, manifest]) != snapshot_id:
                raise ValueError("快照指纹不符")
            if (
                body["available_at"] != row["available_at"]
                or body["as_of"] != row["cutoff"]
            ):
                raise ValueError("快照时点索引不符")
            if not self.allow_estimated and any(
                x["availability_basis"] == "estimated" for x in manifest["inputs"]
            ):
                return None
            return {
                "snapshot_id": snapshot_id,
                "kind": row["kind"],
                "body": body,
                "manifest": manifest,
            }

    def affected_snapshots(self, version_id):
        with self.transaction() as conn:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT snapshot_id FROM m02_inputs WHERE version_id=? ORDER BY snapshot_id",
                    (version_id,),
                )
            ]
