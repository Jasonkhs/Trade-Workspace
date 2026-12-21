"""将 OKX 已收盘的小时行情写入数据引擎，并按实际可得时点读取。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys


HOUR = timedelta(hours=1)
HOUR_MS = 3_600_000
WINDOW = 200
OKX_DATA_ENGINE = "_okx_demo_data_engine"
SOURCE_ROW_FIELDS = (
    "ts",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "vol_ccy",
    "vol_quote",
    "confirmed",
)


@lru_cache(maxsize=1)
def _load_engine():
    package = Path(__file__).resolve().parents[2] / "quant-data-engine" / "data_engine"
    initializer = package / "__init__.py"
    if not initializer.is_file():
        raise RuntimeError(f"缺少工作区行情数据引擎：{initializer}")
    spec = spec_from_file_location(OKX_DATA_ENGINE, initializer)
    module = module_from_spec(spec)
    sys.modules[OKX_DATA_ENGINE] = module
    spec.loader.exec_module(module)
    contracts = import_module(f"{OKX_DATA_ENGINE}.contracts")
    return module.DataEngine, contracts.canonicalize, contracts.stamp


class LiveMarketData:
    def __init__(self, database_path, *, clock=None):
        engine, self._canonicalize, self._stamp = _load_engine()
        database = Path(database_path).resolve()
        if (
            database
            == Path(__file__).resolve().parents[2]
            / "quant-data-engine"
            / "research.sqlite3"
        ):
            raise ValueError("实时行情需要独立于研究数据的数据库")
        database.parent.mkdir(parents=True, exist_ok=True)
        self.engine = engine(database)
        self.clock = clock or (lambda: datetime.now(UTC))
        self._intrabar = {}

    def latest_intrabar(self, inst_id):
        """返回本次轮询的未收盘价格，仅供观察。"""
        price = self._intrabar.get(inst_id)
        return dict(price) if price is not None else None

    def _now(self):
        return datetime.fromisoformat(self._stamp(self.clock()))

    def candles(self, client, inst_id):
        self._intrabar.pop(inst_id, None)
        market_type = "perpetual" if inst_id.endswith("-SWAP") else "spot"
        instrument = f"OKX:{market_type}:{inst_id}"
        rows = client.candles(inst_id, bar="1H", limit=WINDOW)
        received = self._now()
        cutoff = received.replace(minute=0, second=0, microsecond=0)
        start = cutoff - WINDOW * HOUR
        records = {}
        latest_intrabar = None
        for row in rows:
            if len(row) != len(SOURCE_ROW_FIELDS) or row[8] not in ("0", "1"):
                raise ValueError("OKX 小时行情列或收盘标记无效")
            opening = datetime.fromtimestamp(int(row[0]) / 1000, UTC)
            if row[8] == "0":
                if opening == cutoff:
                    try:
                        last = Decimal(row[4])
                    except (InvalidOperation, TypeError) as error:
                        raise ValueError("未收盘行情价格无效") from error
                    if not last.is_finite() or last <= 0:
                        raise ValueError("未收盘行情价格无效")
                    candidate = {
                        "open_at_ms": int(row[0]),
                        "observed_at_ms": int(received.timestamp() * 1000),
                        "last": str(last),
                    }
                    if latest_intrabar is not None and latest_intrabar != candidate:
                        raise ValueError("同一小时返回互相冲突的未收盘行情")
                    latest_intrabar = candidate
                continue
            if opening >= cutoff or int(row[0]) % HOUR_MS:
                raise ValueError("已确认 K 线的开盘时间无效")
            if opening < start:
                continue
            key = self._stamp(opening)
            source_row = dict(zip(SOURCE_ROW_FIELDS, row, strict=True))
            if market_type == "perpetual":
                # OKX 合约 vol 是张数，volCcy 是标的币数量。
                source_row["volume_contracts"] = row[5]
            if key in records and records[key] != source_row:
                raise ValueError("同一小时返回互相冲突的行情")
            records[key] = source_row

        before = self.engine.get_bars([instrument], "1h", start, cutoff, received)
        existing = {record["open_time"]: record for record in before}
        records_to_ingest = []
        # 实录时间使用本机接收响应及送交入库校验的时钟，不用历史 K 线结束时点回填。
        ingestion = self._now()
        for key, source in records.items():
            latest = existing.get(key)
            if latest and latest["source_row"] == source:
                continue
            revision = latest["revision_seq"] + 1 if latest else 1
            record = {
                "source_id": "okx_demo_rest_candles",
                "event_id": f"{source['ts']}:{revision}",
                "instrument_id": instrument,
                "exchange": "OKX",
                "exchange_symbol": inst_id,
                "market_type": market_type,
                "kind": "bar",
                "price_type": "trade",
                "calendar_id": "UTC",
                "timeframe": "1h",
                "open_time": key,
                "close_time": self._stamp(datetime.fromisoformat(key) + HOUR),
                **{field: source[field] for field in ("open", "high", "low", "close")},
                "volume_base": source["volume"]
                if market_type == "spot"
                else source["vol_ccy"],
                "volume_quote": source["vol_quote"],
                "availability_basis": "observed",
                "received_at": self._stamp(received),
                "ingested_at": self._stamp(ingestion),
                "validated_at": self._stamp(ingestion),
                "available_at": self._stamp(ingestion),
                "is_final": True,
                "revision_seq": revision,
                "data_version": "okx-demo-rest-v1",
                "source_row": source,
            }
            self._canonicalize(record)
            records_to_ingest.append(record)
        if records_to_ingest and self.engine.ingest(records_to_ingest).get("rejected"):
            raise ValueError("实时行情入库被数据引擎拒绝")

        bars = self.engine.get_bars([instrument], "1h", start, cutoff, self._now())
        result = []
        for bar in bars:
            source = records.get(bar["open_time"])
            if source is None:
                continue
            if source != bar["source_row"]:
                raise ValueError("数据引擎读回的行情与本次响应不一致")
            result.append([source[field] for field in SOURCE_ROW_FIELDS])
        if len(result) != len(records):
            raise ValueError("本次确认的行情尚未全部可读")
        if latest_intrabar is not None:
            self._intrabar[inst_id] = latest_intrabar
        return result
