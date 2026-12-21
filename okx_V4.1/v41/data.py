"""Versioned 1H BTC data. Candle timestamps never stand in for quotes or fills."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import csv

from .pme.contracts import fingerprint

HOUR = timedelta(hours=1)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
OKX_IDS = ("BTC-USDT", "BTC-USDT-SWAP")
BASE_COLUMNS = ("open", "high", "low", "close", "volume")


def utc(value: str) -> datetime:
    if not value.endswith("Z"):
        raise ValueError("expected an explicit UTC timestamp ending in Z")
    return datetime.fromisoformat(value[:-1] + "+00:00")


def number(value: str) -> Decimal:
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid decimal") from exc
    if not result.is_finite():
        raise ValueError("non-finite decimal")
    return result


@dataclass(frozen=True, slots=True)
class Bar:
    inst_id: str
    price_type: str
    calendar_id: str
    open_at: datetime
    available_at: datetime | None
    revision_seq: int
    is_final: bool
    availability_basis: str
    source_id: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    @property
    def close_at(self):
        return self.open_at + HOUR

    @property
    def key(self):
        return (self.inst_id, self.price_type, self.calendar_id, self.open_at)

    def __post_init__(self):
        if self.inst_id not in OKX_IDS or self.price_type not in ("trade", "mark", "index"):
            raise ValueError("unsupported instrument or price type")
        if self.calendar_id != "UTC" or self.open_at.utcoffset() != timedelta(0):
            raise ValueError("only UTC 1H bars are supported")
        if (self.open_at - EPOCH) % HOUR:
            raise ValueError("bar must align to the UTC hour")
        if self.revision_seq < 1 or not self.source_id.strip():
            raise ValueError("missing source or revision")
        if self.availability_basis not in ("observed", "estimated", "unknown"):
            raise ValueError("invalid availability basis")
        if (self.available_at is None) != (self.availability_basis == "unknown"):
            raise ValueError("unknown availability requires null time, and vice versa")
        if self.available_at is not None:
            if self.available_at.utcoffset() != timedelta(0):
                raise ValueError("availability must be UTC")
            if self.available_at < (self.close_at if self.is_final else self.open_at):
                raise ValueError("availability precedes the underlying observation")
        # An unconfirmed bar is never a usable price; malformed provisional prices
        # are retained as evidence but cannot invalidate a previously published final bar.
        if self.is_final:
            prices = (self.open, self.high, self.low, self.close)
            if not all(x.is_finite() and x > 0 for x in prices):
                raise ValueError("prices must be finite and positive")
            if not self.volume.is_finite() or self.volume < 0:
                raise ValueError("volume must be finite and nonnegative")
            if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
                raise ValueError("inconsistent OHLC")

    @property
    def digest(self) -> str:
        return fingerprint(self)


class BarBook:
    def __init__(self, bars):
        revisions = defaultdict(dict)
        for bar in bars:
            versions = revisions[bar.key]
            if bar.revision_seq in versions and versions[bar.revision_seq] != bar:
                raise ValueError(f"same bar revision has conflicting payloads: {bar.key}")
            versions[bar.revision_seq] = bar
        self.revisions = {k: tuple(v.values()) for k, v in revisions.items()}

    def select(self, inst_id, open_at, known_at, *, price_type="trade", allow_estimated=False):
        versions = self.revisions.get((inst_id, price_type, "UTC", open_at), ())
        return max(
            (
                b for b in versions
                if b.is_final and b.close_at <= known_at and b.available_at is not None
                and b.available_at <= known_at
                and (allow_estimated or b.availability_basis == "observed")
            ),
            key=lambda b: (b.available_at, b.revision_seq),
            default=None,
        )

    def window(self, inst_id, end_at, known_at, count=1, *, allow_estimated=False):
        return [
            self.select(inst_id, end_at - n * HOUR, known_at, allow_estimated=allow_estimated)
            for n in range(count, 0, -1)
        ]


def _values(row):
    return {k: number(row[k]) for k in BASE_COLUMNS}


def read_canonical(path: Path) -> list[Bar]:
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source)
        required = {
            "inst_id", "open_at", "available_at", "availability_basis",
            "revision_seq", "is_final", "source_id", *BASE_COLUMNS,
        }
        if not required.issubset(rows.fieldnames or []) or len(set(rows.fieldnames)) != len(rows.fieldnames):
            raise ValueError("canonical bars CSV is missing fields or has duplicate headers")
        output = []
        for line, row in enumerate(rows, start=2):
            try:
                if None in row or None in row.values() or row["is_final"] not in ("0", "1"):
                    raise ValueError("invalid row or finality: use 0/1")
                if row["is_final"] == "0":
                    # Do not even parse or promote provisional data.
                    continue
                output.append(Bar(
                    inst_id=row["inst_id"], price_type=row.get("price_type", "trade"),
                    calendar_id=row.get("calendar_id", "UTC"), open_at=utc(row["open_at"]),
                    available_at=utc(row["available_at"]) if row["available_at"] else None,
                    revision_seq=int(row["revision_seq"]), is_final=True,
                    availability_basis=row["availability_basis"], source_id=row["source_id"],
                    **_values(row),
                ))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path.name}:{line}: {exc}") from exc
        return output


def read_confirmed_v4_archive(path: Path, inst_id: str, delay_ms: int) -> list[Bar]:
    """Import only files from V4's confirmed-candle pipeline; PIT is estimated."""
    if delay_ms <= 0:
        raise ValueError("archive publication delay must be strictly positive")
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = csv.DictReader(source)
        output = []
        for row in rows:
            if row.get("instId") and row["instId"] != inst_id:
                raise ValueError("archive instrument does not match the selected leg")
            if row.get("confirm", "1") != "1":
                continue
            try:
                stamp = row["ts"]
                event_at = EPOCH + timedelta(milliseconds=int(stamp)) if stamp.isascii() and stamp.isdecimal() else utc(stamp)
                output.append(Bar(
                    inst_id=inst_id, price_type="trade", calendar_id="UTC", open_at=event_at,
                    available_at=event_at + HOUR + timedelta(milliseconds=delay_ms),
                    revision_seq=1, is_final=True, availability_basis="estimated",
                    source_id=f"v4-confirmed-archive:{inst_id}:{path.name}", **_values(row),
                ))
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"invalid V4 archive row ({path.name}:{rows.line_num})") from exc
        return output
