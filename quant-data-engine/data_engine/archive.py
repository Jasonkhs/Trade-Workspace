"""现有 OKX 工作区历史 K 线 CSV 的离线适配器。"""

import csv
from datetime import UTC, datetime, timedelta

from .contracts import HOUR, stamp


def okx_archive_bars(path, *, symbol, market_type, start, end, delay_seconds=None):
    if market_type not in ("spot", "perpetual"):
        raise ValueError("未知 OKX 产品类型")
    if delay_seconds is not None and delay_seconds <= 0:
        raise ValueError("研究用发布延迟必须为正")
    start, end = stamp(start), stamp(end)
    if start >= end:
        raise ValueError("导入区间为空")
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if not {"ts", "open", "high", "low", "close", "volume"} <= set(
            reader.fieldnames or []
        ):
            raise ValueError("CSV 不符合工作区 OKX 归档格式")
        for row in reader:
            opening = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
                milliseconds=int(row["ts"])
            )
            closing = opening + HOUR
            if not start <= stamp(opening) < end:
                continue
            basis = "unknown" if delay_seconds is None else "estimated"
            result = {
                "source_id": "okx_workspace_archive",
                "event_id": row["ts"],
                "instrument_id": f"OKX:{market_type}:{symbol}",
                "exchange": "OKX",
                "exchange_symbol": symbol,
                "market_type": market_type,
                "kind": "bar",
                "price_type": "trade",
                "calendar_id": "UTC",
                "timeframe": "1h",
                "open_time": stamp(opening),
                "close_time": stamp(closing),
                **{name: row[name] for name in ("open", "high", "low", "close")},
                # 归档永续 volume 的单位未经核对，保留原值供追溯。
                "volume_base": row["volume"] if market_type == "spot" else None,
                "available_at": stamp(closing + timedelta(seconds=delay_seconds))
                if delay_seconds
                else None,
                "availability_basis": basis,
                "is_final": True,
                "revision_seq": 1,
                "data_version": "okx-workspace-csv-v1",
                "source_row": row,
            }
            if delay_seconds is not None:
                result["availability_model_version"] = (
                    f"archive-close-plus-{delay_seconds}s-v1"
                )
            yield result
