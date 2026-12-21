"""Order/fill-driven SQLite trading ledger with Decimal accounting.

The ledger is a persistence and accounting component only. It never reads API
keys, environment files, or network credentials. Every monetary quantity is
stored and computed as Decimal so there is no binary-float drift.

Accounting model (net position per instrument):
- A position is a signed contract quantity: positive is long, negative is short.
- Opening fills widen the position and update the volume-weighted average entry
  price. Reducing fills realise PnL against that average. A fill larger than
  the open position first realises PnL on the closed portion and then opens the
  remainder in the opposite direction (reversal).
- Unrealised PnL is derived from the latest mark price on demand in snapshot().
- Fees and funding fees are tracked separately and reduce net PnL.

Realised PnL is recorded on the reducing (closing) fill, so per-order realised
PnL is the sum of that order's fills' realised PnL. Unknown or inconsistent
data raises an exception instead of being invented: fills for an unknown order,
missing marks for an open position, conflicting idempotent re-submissions, and
invalid numeric values all fail explicitly.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

_PNL_QUANT = Decimal("0.00000001")
_PREC = 34

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_orders (
    client_order_id TEXT PRIMARY KEY,
    instrument TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    requested_contracts TEXT NOT NULL,
    requested_notional_usdt TEXT NOT NULL,
    submitted_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_fills (
    fill_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    contracts TEXT NOT NULL,
    price TEXT NOT NULL,
    fee_usdt TEXT NOT NULL,
    filled_at_ms INTEGER NOT NULL,
    contract_value TEXT NOT NULL,
    realized_pnl TEXT NOT NULL,
    notional TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_positions (
    instrument TEXT PRIMARY KEY,
    size TEXT NOT NULL,
    avg_entry_price TEXT,
    contract_value TEXT
);
CREATE TABLE IF NOT EXISTS ledger_marks (
    instrument TEXT PRIMARY KEY,
    price TEXT NOT NULL,
    observed_at_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_funding (
    instrument TEXT NOT NULL,
    amount_usdt TEXT NOT NULL,
    applied_at_ms INTEGER NOT NULL
);
"""


class LedgerError(Exception):
    """Base class for ledger failures."""


class UnknownOrderError(LedgerError):
    """A fill referenced a client_order_id that was never recorded."""


class ConflictError(LedgerError):
    """An idempotent re-submission differs from the persisted record."""


class MissingMarketDataError(LedgerError):
    """A mark price is required but absent."""


def _nonempty(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _side(value):
    side = str(value).strip().lower()
    if side not in ("buy", "sell"):
        raise ValueError("side must be 'buy' or 'sell'")
    return side


def _dec(value):
    if isinstance(value, Decimal):
        decimal = value
    else:
        try:
            decimal = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"invalid decimal value: {value!r}") from exc
    if not decimal.is_finite():
        raise ValueError(f"non-finite decimal value: {value!r}")
    return decimal


def _int_ms(value, field):
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-negative integer")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str):
        try:
            result = int(value)
        except ValueError:
            raise ValueError(f"{field} must be a non-negative integer") from None
    else:
        raise ValueError(f"{field} must be a non-negative integer")
    if result < 0:
        raise ValueError(f"{field} must be non-negative")
    return result


def _money(value):
    with localcontext() as ctx:
        ctx.prec = _PREC
        return value.quantize(_PNL_QUANT, rounding=ROUND_HALF_UP)


def _apply_fill(size, avg, contract_value, side, contracts, price):
    """Return (realized_pnl, new_size, new_avg_entry_price) at full precision."""
    with localcontext() as ctx:
        ctx.prec = _PREC
        zero = Decimal("0")
        if size == 0:
            new_size = contracts if side == "buy" else -contracts
            return zero, new_size, price
        if size > 0:
            if side == "buy":
                new_size = size + contracts
                new_avg = (size * avg + contracts * price) / new_size
                return zero, new_size, new_avg
            close_q = min(contracts, size)
            realized = (price - avg) * close_q * contract_value
            remainder = contracts - close_q
            if remainder > 0:
                return realized, -remainder, price
            new_size = size - contracts
            return realized, new_size, (avg if new_size > 0 else None)
        abs_size = -size
        if side == "sell":
            new_abs = abs_size + contracts
            new_avg = (abs_size * avg + contracts * price) / new_abs
            return zero, -new_abs, new_avg
        close_q = min(contracts, abs_size)
        realized = (avg - price) * close_q * contract_value
        remainder = contracts - close_q
        if remainder > 0:
            return realized, remainder, price
        new_size = size + contracts
        return realized, new_size, (avg if new_size < 0 else None)


class TradeLedger:
    """SQLite-backed order/fill ledger with Decimal PnL accounting."""

    def __init__(self, path):
        self.path = str(path)
        with self.connect() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path)
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def record_order(self, client_order_id, instrument, side, requested_contracts,
                     submitted_at_ms, requested_notional_usdt):
        cid = _nonempty(client_order_id, "client_order_id")
        inst = _nonempty(instrument, "instrument")
        order_side = _side(side)
        contracts = _dec(requested_contracts)
        if contracts <= 0:
            raise ValueError("requested_contracts must be positive")
        notional = _dec(requested_notional_usdt)
        if notional <= 0:
            raise ValueError("requested_notional_usdt must be positive")
        ts = _int_ms(submitted_at_ms, "submitted_at_ms")
        with self.connect() as db:
            existing = db.execute(
                "SELECT instrument, side, requested_contracts, requested_notional_usdt, submitted_at_ms "
                "FROM ledger_orders WHERE client_order_id=?", (cid,)).fetchone()
            if existing:
                if (existing[0] == inst and existing[1] == order_side
                        and _dec(existing[2]) == contracts and _dec(existing[3]) == notional
                        and int(existing[4]) == ts):
                    return {"client_order_id": cid, "created": False}
                raise ConflictError(f"order {cid} already recorded with different details")
            db.execute(
                "INSERT INTO ledger_orders "
                "(client_order_id, instrument, side, requested_contracts, requested_notional_usdt, submitted_at_ms) "
                "VALUES (?,?,?,?,?,?)",
                (cid, inst, order_side, str(contracts), str(notional), ts))
        return {"client_order_id": cid, "created": True}

    def record_fill(self, fill_id, client_order_id, side, contracts, price,
                    fee_usdt, filled_at_ms, contract_value):
        fid = _nonempty(fill_id, "fill_id")
        cid = _nonempty(client_order_id, "client_order_id")
        fill_side = _side(side)
        qty = _dec(contracts)
        if qty <= 0:
            raise ValueError("contracts must be positive")
        px = _dec(price)
        if px <= 0:
            raise ValueError("price must be positive")
        fee = _dec(fee_usdt)
        ts = _int_ms(filled_at_ms, "filled_at_ms")
        cv = _dec(contract_value)
        if cv <= 0:
            raise ValueError("contract_value must be positive")
        notional = qty * cv * px
        with self.connect() as db:
            order = db.execute(
                "SELECT instrument, side FROM ledger_orders WHERE client_order_id=?", (cid,)).fetchone()
            if order is None:
                raise UnknownOrderError(f"unknown client_order_id: {cid}")
            instrument, order_side = order[0], order[1]
            if fill_side != order_side:
                raise ValueError(f"fill side {fill_side} does not match order side {order_side}")
            existing = db.execute(
                "SELECT client_order_id, side, contracts, price, fee_usdt, filled_at_ms, contract_value, realized_pnl "
                "FROM ledger_fills WHERE fill_id=?", (fid,)).fetchone()
            if existing:
                if (existing[0] == cid and existing[1] == fill_side
                        and _dec(existing[2]) == qty and _dec(existing[3]) == px
                        and _dec(existing[4]) == fee and int(existing[5]) == ts
                        and _dec(existing[6]) == cv):
                    return {"fill_id": fid, "created": False,
                            "realized_pnl": _dec(existing[7]), "instrument": instrument}
                raise ConflictError(f"fill {fid} already recorded with different details")
            pos = db.execute(
                "SELECT size, avg_entry_price, contract_value FROM ledger_positions WHERE instrument=?",
                (instrument,)).fetchone()
            size = _dec(pos[0]) if pos is not None else Decimal("0")
            avg = _dec(pos[1]) if pos is not None and pos[1] is not None else None
            pos_cv = _dec(pos[2]) if pos is not None and pos[2] is not None else None
            if pos_cv is not None and pos_cv != cv:
                raise ValueError(f"contract_value mismatch for {instrument}: {pos_cv} != {cv}")
            realized, new_size, new_avg = _apply_fill(size, avg, cv, fill_side, qty, px)
            realized = _money(realized)
            db.execute(
                "INSERT INTO ledger_fills "
                "(fill_id, client_order_id, side, contracts, price, fee_usdt, filled_at_ms, contract_value, realized_pnl, notional) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (fid, cid, fill_side, str(qty), str(px), str(fee), ts, str(cv), str(realized), str(notional)))
            db.execute(
                "INSERT INTO ledger_positions (instrument, size, avg_entry_price, contract_value) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(instrument) DO UPDATE SET "
                "size=excluded.size, avg_entry_price=excluded.avg_entry_price, contract_value=excluded.contract_value",
                (instrument, str(new_size), str(new_avg) if new_avg is not None else None, str(cv)))
        return {"fill_id": fid, "created": True, "realized_pnl": realized, "instrument": instrument}

    def mark(self, instrument, price, observed_at_ms):
        inst = _nonempty(instrument, "instrument")
        px = _dec(price)
        if px <= 0:
            raise ValueError("price must be positive")
        ts = _int_ms(observed_at_ms, "observed_at_ms")
        with self.connect() as db:
            db.execute(
                "INSERT INTO ledger_marks (instrument, price, observed_at_ms) VALUES (?,?,?) "
                "ON CONFLICT(instrument) DO UPDATE SET price=excluded.price, observed_at_ms=excluded.observed_at_ms",
                (inst, str(px), ts))
        return {"instrument": inst, "price": px, "observed_at_ms": ts}

    def record_funding(self, instrument, amount_usdt, applied_at_ms):
        inst = _nonempty(instrument, "instrument")
        amount = _dec(amount_usdt)
        ts = _int_ms(applied_at_ms, "applied_at_ms")
        with self.connect() as db:
            db.execute(
                "INSERT INTO ledger_funding (instrument, amount_usdt, applied_at_ms) VALUES (?,?,?)",
                (inst, str(amount), ts))
        return {"instrument": inst, "amount_usdt": amount, "applied_at_ms": ts}

    def order_summary(self, client_order_id):
        cid = _nonempty(client_order_id, "client_order_id")
        with self.connect() as db:
            order = db.execute(
                "SELECT instrument, side, requested_contracts, requested_notional_usdt, submitted_at_ms "
                "FROM ledger_orders WHERE client_order_id=?", (cid,)).fetchone()
            if order is None:
                raise UnknownOrderError(f"unknown client_order_id: {cid}")
            rows = db.execute(
                "SELECT fill_id, contracts, price, fee_usdt, realized_pnl, notional, filled_at_ms "
                "FROM ledger_fills WHERE client_order_id=? ORDER BY filled_at_ms, fill_id", (cid,)).fetchall()
        fills = []
        filled = Decimal("0")
        fill_notional = Decimal("0")
        total_fee = Decimal("0")
        realized = Decimal("0")
        for row in rows:
            qty = _dec(row[1])
            px = _dec(row[2])
            fee = _dec(row[3])
            rp = _dec(row[4])
            notional = _dec(row[5])
            filled += qty
            fill_notional += notional
            total_fee += fee
            realized += rp
            fills.append({
                "fill_id": row[0], "contracts": qty, "price": px, "fee_usdt": fee,
                "realized_pnl": rp, "notional": notional, "filled_at_ms": int(row[6]),
            })
        return {
            "client_order_id": cid,
            "instrument": order[0],
            "side": order[1],
            "requested_contracts": _dec(order[2]),
            "requested_notional_usdt": _dec(order[3]),
            "submitted_at_ms": int(order[4]),
            "filled_contracts": filled,
            "fill_notional_usdt": fill_notional,
            "total_fee_usdt": total_fee,
            "realized_pnl": realized,
            "fills": fills,
        }

    def snapshot(self):
        with self.connect() as db:
            orders = db.execute(
                "SELECT client_order_id, instrument, side, requested_contracts, requested_notional_usdt, submitted_at_ms "
                "FROM ledger_orders ORDER BY submitted_at_ms, client_order_id").fetchall()
            fills = db.execute(
                "SELECT fill_id, client_order_id, contracts, price, fee_usdt, realized_pnl, notional, filled_at_ms "
                "FROM ledger_fills ORDER BY filled_at_ms, fill_id").fetchall()
            positions = db.execute(
                "SELECT instrument, size, avg_entry_price, contract_value FROM ledger_positions").fetchall()
            marks = db.execute(
                "SELECT instrument, price, observed_at_ms FROM ledger_marks").fetchall()
            funding = db.execute(
                "SELECT instrument, amount_usdt, applied_at_ms FROM ledger_funding ORDER BY applied_at_ms").fetchall()

        mark_map = {row[0]: (_dec(row[1]), int(row[2])) for row in marks}

        position_map = {}
        total_unrealized = Decimal("0")
        for row in positions:
            instrument = row[0]
            size = _dec(row[1])
            avg = _dec(row[2]) if row[2] is not None else None
            cv = _dec(row[3]) if row[3] is not None else None
            if size != 0 and (avg is None or cv is None):
                raise LedgerError(f"corrupt open position for {instrument}: missing avg_entry_price or contract_value")
            unrealized = Decimal("0")
            mark_price = None
            side = "flat"
            if size != 0:
                if instrument not in mark_map:
                    raise MissingMarketDataError(f"no mark price for open instrument {instrument}")
                mark_price = mark_map[instrument][0]
                if size > 0:
                    side = "long"
                    unrealized = (mark_price - avg) * size * cv
                else:
                    side = "short"
                    unrealized = (avg - mark_price) * (-size) * cv
                unrealized = _money(unrealized)
            total_unrealized += unrealized
            position_map[instrument] = {
                "size": size, "side": side, "avg_entry_price": avg,
                "contract_value": cv, "mark_price": mark_price,
                "unrealized_pnl": unrealized,
            }

        order_map = {}
        for row in orders:
            order_map[row[0]] = {
                "client_order_id": row[0], "instrument": row[1], "side": row[2],
                "requested_contracts": _dec(row[3]), "requested_notional_usdt": _dec(row[4]),
                "submitted_at_ms": int(row[5]),
                "filled_contracts": Decimal("0"), "fill_notional_usdt": Decimal("0"),
                "total_fee_usdt": Decimal("0"), "realized_pnl": Decimal("0"), "fills": [],
            }

        total_realized = Decimal("0")
        total_fees = Decimal("0")
        for row in fills:
            fill_id, cid = row[0], row[1]
            qty = _dec(row[2])
            px = _dec(row[3])
            fee = _dec(row[4])
            realized = _dec(row[5])
            notional = _dec(row[6])
            ts = int(row[7])
            total_realized += realized
            total_fees += fee
            summary = order_map.get(cid)
            if summary is None:
                raise LedgerError(f"fill {fill_id} references unknown order {cid}")
            summary["filled_contracts"] += qty
            summary["fill_notional_usdt"] += notional
            summary["total_fee_usdt"] += fee
            summary["realized_pnl"] += realized
            summary["fills"].append({
                "fill_id": fill_id, "contracts": qty, "price": px, "fee_usdt": fee,
                "realized_pnl": realized, "notional": notional, "filled_at_ms": ts,
            })

        funding_entries = [{
            "instrument": row[0], "amount_usdt": _dec(row[1]), "applied_at_ms": int(row[2]),
        } for row in funding]
        total_funding = sum((entry["amount_usdt"] for entry in funding_entries), Decimal("0"))
        net = total_realized + total_unrealized - total_fees - total_funding
        net = _money(net)

        return {
            "orders": order_map,
            "positions": position_map,
            "marks": {inst: {"price": px, "observed_at_ms": ts} for inst, (px, ts) in mark_map.items()},
            "funding": {"entries": funding_entries, "total": total_funding},
            "totals": {
                "realized_pnl": total_realized,
                "unrealized_pnl": total_unrealized,
                "total_fees": total_fees,
                "total_funding_fees": total_funding,
                "net_pnl": net,
            },
        }
