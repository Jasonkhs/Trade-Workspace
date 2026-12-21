"""独立核验已见的 7 天开发切片。只读两份旧归档，核对 v5 发布数据与协方差。"""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import covariance

from v5.data import DataEngine
from v5.data.adapters import read_published, source_manifest

PROJECT = Path(__file__).resolve().parents[1]
ARCHIVE = PROJECT.parent / "okx_v1/data/2026-11-17"
DB = PROJECT.parent / "quant-data-engine/research.sqlite3"
FILES = {
    "BTC-USDT": ARCHIVE / "spot_1200d_1H/BTC-USDT_1H.csv",
    "BTC-USDT-SWAP": ARCHIVE / "requested_1H/BTC-USDT-SWAP_1H.csv",
}
HASHES = {
    DB: "c7a93ee00034ee54f7000c33243b43d8f861b4517e5b8031c677fa0265074196",
    FILES[
        "BTC-USDT"
    ]: "10cc59fb11c7b8cc0053ad1e8e547244a1ec07ad000cb4094366dc9e33797efe",
    FILES[
        "BTC-USDT-SWAP"
    ]: "fd0f035836c4553e826ede5d614c04d3209943bd23810e6df0173393de9661b3",
}
START = datetime(2026, 8, 19, tzinfo=UTC)
END = START + timedelta(days=7)
CUTOFF = END + timedelta(seconds=60)
WINDOW = 48


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_inputs():
    for path, digest in HASHES.items():
        require(path.is_file(), f"本机缺少已知开发样本 {path}")
        require(
            hashlib.sha256(path.read_bytes()).hexdigest() == digest,
            f"原文件已变化，停止本次固定切片复验 {path.name}",
        )


def original_prices():
    original = {}
    for symbol, path in FILES.items():
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                timestamp = datetime.fromtimestamp(int(row["ts"]) / 1000, UTC)
                if START <= timestamp < END:
                    key = (symbol, timestamp)
                    require(key not in original, f"原始小时线重复 {key}")
                    original[key] = row
    return original


def check_prices(original, selected):
    require(len(original) == len(selected) == 2 * 7 * 24, "两个产品必须各有 168 根线")
    matched = set()
    for item in selected:
        key = item["instrument_id"], datetime.fromisoformat(item["open_time"])
        require(key not in matched and key in original, f"重复或不存在的记录 {key}")
        matched.add(key)
        for field in ("open", "high", "low", "close", "volume"):
            dest = field
            if field == "volume":
                dest = "volume_base" if key[0] == "BTC-USDT" else "volume_contracts"
            require(
                Decimal(item[dest]) == Decimal(original[key][field]), f"{key} {field}"
            )
        require(item["is_final"] is True, f"非终值 {key}")
        require(item["availability_basis"] == "estimated", f"可得性等级错误 {key}")
        require(
            datetime.fromisoformat(item["available_at"])
            == key[1] + timedelta(hours=1, seconds=60),
            f"可得时间错误 {key}",
        )


def independent_covariance(original):
    # 末 49 个收盘价产生 48 个相邻简单收益，独立使用标准库样本协方差。
    returns = []
    for symbol in FILES:
        prices = [
            Decimal(original[symbol, END - timedelta(hours=step)]["close"])
            for step in range(WINDOW + 1, 0, -1)
        ]
        returns.append(
            [float(right / left - 1) for left, right in zip(prices, prices[1:])]
        )
    return [[covariance(x, y) for y in returns] for x in returns]


def audit(output: Path):
    check_inputs()
    original = original_prices()
    ids = list(FILES)
    start, end, cutoff = (t.isoformat() for t in (START, END, CUTOFF))
    args = dict(ids=ids, start=start, end=end, as_of=cutoff)
    require(not list(read_published(DB, **args)), "未开启研究假设却读到估计记录")
    records = list(read_published(DB, allow_estimated=True, **args))
    output.mkdir(parents=True, exist_ok=False)
    store = DataEngine(output / "market.sqlite3", allow_estimated=True)
    batch = store.ingest(records)
    require(store.ingest(records)["replayed"], "重复写入没有识别为原批次")
    selected = store.get_bars(ids, "1h", start, end, cutoff)
    check_prices(original, selected)
    risk = store.get_risk_snapshot(ids, WINDOW, cutoff)
    expected = independent_covariance(original)
    actual = risk["risk"]["covariance"]
    require(risk["risk"]["instrument_ids"] == ids, "风险矩阵顺序不符")
    require(risk["risk"]["effective_sample_size"] == WINDOW, "共同样本数量不符")
    error = max(abs(actual[i][j] - expected[i][j]) for i in range(2) for j in range(2))
    require(error < 1e-15, "协方差偏差超出容差")
    market = store.get_market_snapshot(ids, cutoff)
    require(market["status"] == "NO_NEW_DECISION", "在缺失独立报价时仍放行")
    check_inputs()
    return {
        "scope": "F02 · 已见开发数据。按收盘后 60 秒可得估计，未使用实录报价或账户。",
        "inputs": {
            file.relative_to(PROJECT.parent).as_posix(): value
            for file, value in HASHES.items()
        },
        "manifest": source_manifest(records),
        "batch": batch,
        "as_of": cutoff,
        "verified_rows": len(selected),
        "verified_columns": ["open", "high", "low", "close", "volume"],
        "without_estimates": 0,
        "replay_unchanged": True,
        "market": {"status": market["status"], "reasons": market["reasons"]},
        "risk": risk,
        "covariance_reference": expected,
        "max_absolute_error": error,
        "original_hashes_unchanged": True,
    }


if __name__ == "__main__":
    destination = (
        PROJECT / "runs" / datetime.now(UTC).strftime("slice-%Y%m%dT%H%M%S%fZ")
    )
    try:
        report = audit(destination)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"切片核对失败，{exc}") from exc
    path = destination / "F02.json"
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        path,
        report["verified_rows"],
        report["max_absolute_error"],
        report["market"]["status"],
    )
