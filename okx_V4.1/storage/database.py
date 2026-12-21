"""SQLite persistence for events, order intents and locally observed positions."""
import sqlite3
import json


class Store:
    def __init__(self, path="storage/quant_trading.db"):
        self.path = path
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts TEXT DEFAULT CURRENT_TIMESTAMP, kind TEXT, payload TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS orders (client_order_id TEXT PRIMARY KEY, instrument TEXT, side TEXT, size TEXT, state TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS positions (position_key TEXT PRIMARY KEY, size REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS safety_latches (latch_id INTEGER PRIMARY KEY CHECK(latch_id=1), active INTEGER NOT NULL, reason TEXT NOT NULL, details TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
            db.execute("CREATE TABLE IF NOT EXISTS unknown_order_intents (client_order_id TEXT PRIMARY KEY, instrument TEXT NOT NULL, side TEXT NOT NULL, size TEXT NOT NULL, reason TEXT NOT NULL, details TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
            db.execute("CREATE TABLE IF NOT EXISTS algo_orders (algo_id TEXT PRIMARY KEY, instrument TEXT, side TEXT, position_side TEXT, size TEXT, state TEXT, payload TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS decision_checkpoints (instrument TEXT PRIMARY KEY, bar_ts_ms INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS demo_risk_days (utc_day INTEGER PRIMARY KEY, start_equity TEXT NOT NULL)")

    def connect(self):
        return sqlite3.connect(self.path)

    def event(self, kind, payload):
        with self.connect() as db:
            db.execute("INSERT INTO events(kind,payload) VALUES (?,?)", (kind, json.dumps(payload, ensure_ascii=False)))

    def last_decision_bar(self, instrument):
        with self.connect() as db:
            row = db.execute("SELECT bar_ts_ms FROM decision_checkpoints WHERE instrument=?",
                             (instrument,)).fetchone()
        return int(row[0]) if row else None

    def checkpoint_decision_bar(self, instrument, bar_ts_ms):
        """Persist before execution so a restart cannot duplicate this bar's order."""
        ts = int(bar_ts_ms)
        with self.connect() as db:
            row = db.execute("SELECT bar_ts_ms FROM decision_checkpoints WHERE instrument=?",
                             (instrument,)).fetchone()
            if row is not None and ts <= int(row[0]):
                return False
            db.execute("INSERT INTO decision_checkpoints(instrument,bar_ts_ms) VALUES (?,?) "
                       "ON CONFLICT(instrument) DO UPDATE SET bar_ts_ms=excluded.bar_ts_ms",
                       (instrument, ts))
        return True

    def demo_daily_loss_allowed(self, utc_day, equity, max_loss_fraction=0.03):
        from decimal import Decimal
        current = Decimal(str(equity))
        limit = Decimal(str(max_loss_fraction))
        if not current.is_finite() or current <= 0 or not 0 < limit < 1:
            raise ValueError("invalid demo daily risk input")
        with self.connect() as db:
            row = db.execute("SELECT start_equity FROM demo_risk_days WHERE utc_day=?",
                             (int(utc_day),)).fetchone()
            if row is None:
                db.execute("INSERT INTO demo_risk_days VALUES (?,?)",
                           (int(utc_day), str(current)))
                baseline = current
            else:
                baseline = Decimal(row[0])
        return current > baseline * (Decimal("1") - limit)

    def save_order(self, intent):
        self.save_order_record(intent.client_order_id, intent.instrument, intent.side,
                               intent.size, intent.state)

    def save_order_record(self, client_order_id, instrument, side, size, state):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?)",
                       (client_order_id, instrument, side, str(size), state))

    def save_position(self, key, size):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO positions VALUES (?,?)", (key, float(size)))

    def sync_positions(self, positions):
        """Replace the local position snapshot with the supplied mapping."""
        with self.connect() as db:
            db.execute("DELETE FROM positions")
            db.executemany(
                "INSERT INTO positions VALUES (?,?)",
                [(str(key), float(value)) for key, value in positions.items()],
            )

    def block_entries(self, reason, details=None):
        details_json = json.dumps(details or {}, ensure_ascii=False, default=str)
        with self.connect() as db:
            db.execute(
                "INSERT INTO safety_latches(latch_id,active,reason,details,updated_at) "
                "VALUES (1,1,?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(latch_id) DO UPDATE SET active=1,reason=excluded.reason,"
                "details=excluded.details,updated_at=CURRENT_TIMESTAMP",
                (str(reason), details_json),
            )

    def entry_latch(self):
        with self.connect() as db:
            row = db.execute(
                "SELECT active,reason,details,updated_at FROM safety_latches WHERE latch_id=1"
            ).fetchone()
        if not row or not row[0]:
            return None
        return {"active": bool(row[0]), "reason": row[1],
                "details": json.loads(row[2]), "updated_at": row[3]}

    def clear_entry_latch(self, *, operator_confirmed=False):
        if operator_confirmed is not True:
            raise PermissionError("Clearing the entry latch requires explicit operator confirmation")
        with self.connect() as db:
            db.execute("UPDATE safety_latches SET active=0,updated_at=CURRENT_TIMESTAMP WHERE latch_id=1")

    def record_unknown_intent(self, client_order_id, instrument, side, size, reason, details=None):
        details_json = json.dumps(details or {}, ensure_ascii=False, default=str)
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO unknown_order_intents "
                "(client_order_id,instrument,side,size,reason,details) VALUES (?,?,?,?,?,?)",
                (client_order_id, instrument, side, str(size), str(reason), details_json),
            )
            db.execute("UPDATE orders SET state='unknown' WHERE client_order_id=?", (client_order_id,))
            db.execute(
                "INSERT INTO safety_latches(latch_id,active,reason,details,updated_at) "
                "VALUES (1,1,'unknown_order_intent',?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(latch_id) DO UPDATE SET active=1,reason=excluded.reason,"
                "details=excluded.details,updated_at=CURRENT_TIMESTAMP",
                (details_json,),
            )

    def unknown_intents(self):
        with self.connect() as db:
            rows = db.execute(
                "SELECT client_order_id,instrument,side,size,reason,details,created_at "
                "FROM unknown_order_intents ORDER BY created_at"
            ).fetchall()
        return {
            row[0]: {"instrument": row[1], "side": row[2], "size": row[3],
                     "reason": row[4], "details": json.loads(row[5]), "created_at": row[6]}
            for row in rows
        }

    def resolve_unknown_intent(self, client_order_id, *, operator_confirmed=False):
        if operator_confirmed is not True:
            raise PermissionError("Resolving an unknown order requires explicit operator confirmation")
        with self.connect() as db:
            db.execute("DELETE FROM unknown_order_intents WHERE client_order_id=?", (client_order_id,))

    def save_algo_record(self, algo_id, row):
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO algo_orders VALUES (?,?,?,?,?,?,?)",
                (algo_id, row.get("instId", ""), row.get("side", ""),
                 row.get("posSide", ""), str(row.get("sz", "")),
                 row.get("state", "unknown"), json.dumps(row, ensure_ascii=False, default=str)),
            )

    def load_snapshot(self):
        with self.connect() as db:
            orders = {r[0]: {"instrument":r[1],"side":r[2],"size":r[3],"state":r[4]}
                      for r in db.execute("SELECT client_order_id,instrument,side,size,state FROM orders")}
            positions = {r[0]: float(r[1]) for r in db.execute("SELECT position_key,size FROM positions")}
            algos = {r[0]: json.loads(r[1]) for r in db.execute("SELECT algo_id,payload FROM algo_orders")}
        return {"orders": orders, "positions": positions, "algo_orders": algos,
                "unknown_intents": self.unknown_intents(), "entry_latch": self.entry_latch()}

    def replace_exchange_snapshot(self, positions, orders, algo_orders=None):
        """Overwrite local snapshot with exchange-observed active state."""
        with self.connect() as db:
            db.execute("DELETE FROM positions")
            db.executemany("INSERT INTO positions VALUES (?,?)",
                           [(k, float(v)) for k,v in positions.items()])
            # Keep order history, but do not mark old orders as active.
            db.execute("UPDATE orders SET state='not_active_on_exchange'")
            for cid, row in orders.items():
                db.execute(
                    "INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?)",
                    (cid, row.get("instId",""), row.get("side",""),
                     str(row.get("sz","")), row.get("state","unknown"))
                )
            db.execute("DELETE FROM algo_orders")
            for algo_id, row in (algo_orders or {}).items():
                db.execute(
                    "INSERT OR REPLACE INTO algo_orders VALUES (?,?,?,?,?,?,?)",
                    (algo_id, row.get("instId", ""), row.get("side", ""),
                     row.get("posSide", ""), str(row.get("sz", "")),
                     row.get("state", "unknown"), json.dumps(row, ensure_ascii=False, default=str)),
                )
