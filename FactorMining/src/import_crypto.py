"""离线转换 Binance USDⓈ-M 月归档。只枚举预热至验证末日，不触及测试月份。"""

import argparse
import hashlib
import io
import json
import re
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

from .data_loader import PILOT_FIELDS

START = "2022-09-01"
END = "2024-06-30"
COHORT_SIZE = 30
COHORT_DATE = "2022-12-31"
COHORT_PATH = "frozen/cohort_2023.json"
SOURCE_URL = "https://data.binance.vision/data/futures/um/monthly/"
KLINE = (
    "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
    "taker_buy_volume,taker_buy_quote_volume,ignore"
).split(",")
FUNDING = ["calc_time", "funding_interval_hours", "last_funding_rate"]
UNITS = {
    "open": "USDT/base",
    "high": "USDT/base",
    "low": "USDT/base",
    "close": "USDT/base",
    "volume": "base",
    "quote_volume": "USDT",
    "taker_buy_ratio": "taker_buy_volume / volume (base)",
    "funding_rate": "UTC 当日完整结算的逐笔小数费率之和，正值为多头支付",
}


def _verified(path: Path, *, text_lf: bool = False) -> tuple[bytes, str]:
    """同一份字节既做校验也做解析，不对目录做全量扫描。"""
    check = path.with_suffix(path.suffix + ".sha256")
    if (
        not path.is_file()
        or not check.is_file()
        or path.is_symlink()
        or check.is_symlink()
    ):
        raise ValueError(f"{path.name} 原档或 SHA-256 校验文件缺失或非普通文件")
    expected = check.read_text(encoding="utf-8").strip().lower()
    payload = path.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    # 冻结名单生成器对 LF 文本签名，Windows 上写盘后可能为 CRLF。
    # 仅名单允许这种变换，所有 ZIP 必须逐字节匹配。
    if text_lf and digest != expected:
        digest = hashlib.sha256(payload.replace(b"\r\n", b"\n")).hexdigest()
    if expected != digest:
        raise ValueError(f"{path.name} SHA-256 校验失败")
    return payload, digest


def _cohort(source: Path) -> tuple[list[str], dict]:
    payload, digest = _verified(source / COHORT_PATH, text_lf=True)
    record = json.loads(payload)
    symbols = record.get("selected")
    if (
        record.get("as_of") != COHORT_DATE
        or not isinstance(symbols, list)
        or len(symbols) != COHORT_SIZE
        or not all(
            isinstance(s, str) and re.fullmatch(r"[A-Z0-9]+USDT", s) for s in symbols
        )
        or len(set(symbols)) != COHORT_SIZE
    ):
        raise ValueError(
            f"冻结名单必须为 {COHORT_DATE} 确定的 {COHORT_SIZE} 个唯一 USDT 合约"
        )
    original = hashlib.sha256(payload).hexdigest()
    return symbols, {
        "path": COHORT_PATH,
        "as_of": COHORT_DATE,
        "sha256": digest,
        "raw_sha256": original,
        "checksum_mode": "raw" if original == digest else "LF",
    }


def read_month(path: Path, kind: str, month: str) -> pd.DataFrame:
    """校验本地 ZIP 和 UTC 时间，返回以开盘日或实际结算毫秒为索引的月表。"""
    if kind not in ("klines", "fundingRate"):
        raise ValueError(f"未知归档类型 {kind}")
    if (
        not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month)
        or not START[:7] <= month <= END[:7]
    ):
        raise ValueError(f"月份超出允许范围 {month}")
    path = Path(path)
    if not path.name.endswith(f"-{month}.zip"):
        raise ValueError(f"{path.name} 与请求月份 {month} 不符")
    payload, digest = _verified(path)
    columns = KLINE if kind == "klines" else FUNDING
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if archive.namelist() != [path.with_suffix(".csv").name]:
            raise ValueError(f"{path.name} 应只含同名 CSV")
        with archive.open(archive.namelist()[0]) as src:
            frame = pd.read_csv(src, float_precision="round_trip")
    if (
        frame.empty
        or list(frame.columns) != columns
        or not isinstance(frame.index, pd.RangeIndex)
    ):
        raise ValueError(f"{path.name} 缺少记录或 CSV 字段不符")
    if not np.isfinite(frame.to_numpy(dtype=float)).all():
        raise ValueError(f"{path.name} 原始记录含非有限值")
    raw_time = frame.pop(columns[0])
    if not pd.api.types.is_integer_dtype(raw_time):
        raise ValueError(f"{path.name} 时间必须为 UTC 毫秒整数")
    # 与项目原数据接口一致，持久化 UTC 的无时区日期。原结算时间仍精确到毫秒。
    idx = pd.DatetimeIndex(pd.to_datetime(raw_time, unit="ms", utc=True)).tz_localize(
        None
    )
    first = pd.Timestamp(f"{month}-01")
    if (
        idx.hasnans
        or not idx.is_unique
        or idx.min() < first
        or idx.max() >= first + pd.offsets.MonthBegin(1)
    ):
        raise ValueError(f"{path.name} 有重复时间、无效时间或跨月记录")
    if kind == "klines":
        if (
            not idx.equals(idx.normalize())
            or not (frame["close_time"] - raw_time).eq(86_399_999).all()
        ):
            raise ValueError(f"{path.name} 未按 UTC 整日开收盘")
        prices = frame[["open", "close"]]
        if (
            frame["low"].le(0).any()
            or frame["low"].gt(prices.min(axis=1)).any()
            or frame["high"].lt(prices.max(axis=1)).any()
            or frame[["count", "volume", "quote_volume"]].lt(0).any().any()
        ):
            raise ValueError(f"{path.name} 价格区间或成交量非法")
    else:
        frame["calc_time_ms"] = raw_time
    frame.index = idx
    frame = frame.sort_index()
    frame.attrs["sha256"] = digest
    return frame


def daily_funding(events: pd.DataFrame) -> pd.Series:
    """按每币 UTC 结算时刻核验全日覆盖，不固定为三次，也不查看次日数据。

    交易所变更频次时，声明间隔可在变更点两侧切换。逐段核对相邻实际时差
    与两端声明，再核对首尾时段。缺档或跨日换频无法核实则返回 NaN。
    """
    return _checked_funding(events)[0]


def _checked_funding(events: pd.DataFrame) -> tuple[pd.Series, pd.DatetimeIndex]:
    """保留不确定的跨日边界供质量报告诊断，不猜测缺失的具体结算时刻。"""
    events = events.sort_index()
    idx = events.index
    if not isinstance(idx, pd.DatetimeIndex) or idx.hasnans:
        raise ValueError("资金费必须按 UTC 结算时间索引")
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    # 原档有毫秒级结算延迟。保留原证，仅在检查相邻时段时消除抖动。
    slots = idx.floor("h")
    if not slots.is_unique:
        raise ValueError("重复资金费结算时段")
    if ((idx - slots) >= pd.Timedelta(seconds=1)).any():
        raise ValueError("资金费结算未对齐 UTC 小时")
    intervals = events["funding_interval_hours"]
    rates = events["last_funding_rate"]
    if (
        not intervals.isin([1, 2, 3, 4, 6, 8, 12, 24]).all()
        or not np.isfinite(rates).all()
    ):
        raise ValueError("资金费声明间隔或费率非法")
    day = slots.normalize()
    hour = pd.Series(slots.hour, index=events.index)
    gap = hour.diff()
    first = ~day.duplicated(keep="first")
    last = ~day.duplicated(keep="last")
    # 先校验日内各段和末笔，首笔单独根据截至当日的已知历史判断。
    covered = gap.eq(intervals) | gap.eq(intervals.shift()) | first
    covered &= ~last | (hour + intervals).ge(24)
    amount = rates.groupby(day).sum(min_count=1)
    complete = covered.groupby(day).all().to_numpy(copy=True)
    uncertain = np.zeros(len(amount), dtype=bool)
    first_hour, last_hour = hour.to_numpy()[first], hour.to_numpy()[last]
    first_step, last_step = intervals.to_numpy()[first], intervals.to_numpy()[last]
    consecutive = (amount.index[1:] - amount.index[:-1]) == pd.Timedelta(days=1)
    for i in range(len(amount)):
        if not complete[i]:
            continue
        if not i or not consecutive[i - 1] or not complete[i - 1]:
            # 前日不可核实时按本日声明独立恢复。04/12/20 的 8 小时周期也完整。
            complete[i] = first_hour[i] < first_step[i]
            continue
        elapsed = 24 - last_hour[i - 1] + first_hour[i]
        scheduled = last_step[i - 1]
        if elapsed == scheduled or (elapsed < scheduled and elapsed == first_step[i]):
            continue  # 按前一周期准时结算，或换为更短的周期后提前结算。
        # 如前日 20 点声明 4 小时，今日 04 点起声明 8 小时，仅凭月档
        # 无法区分变频和漏档。只标记今日，并允许次日重新独立校验。
        uncertain[i] = first_hour[i] < first_step[i]
        complete[i] = False
    return amount.where(complete).rename("funding_rate"), amount.index[uncertain]


def _flag(quality: dict, symbol: str, days, reason: str) -> None:
    quality["issues"].extend(
        {"symbol": symbol, "date": str(day.date()), "reason": reason} for day in days
    )


def _clean_bars(bars: pd.DataFrame, symbol: str, quality: dict) -> pd.DataFrame:
    """不猜测错误的是数量还是金额。保留原始价格，隔离不可靠的量和比率。"""
    v, q = bars["volume"], bars["quote_volume"]
    b, t = bars["taker_buy_volume"], bars["taker_buy_quote_volume"]
    idle = v.eq(0) | q.eq(0) | bars["count"].eq(0)
    low, high = bars["low"], bars["high"]

    def outside(amount, quantity):
        # 仅宽容原档报价的小数舍入，不修复隐含均价。
        return amount.lt(low * quantity * (1 - 1e-8)) | amount.gt(
            high * quantity * (1 + 1e-8)
        )

    invalid = outside(q, v) & ~idle
    bad_buy = (outside(t, b) | b.gt(v) | t.gt(q) | b.lt(0) | t.lt(0)) & ~idle & ~invalid
    for reason, mask in (
        ("zero_volume", idle),
        ("invalid_taker_buy", bad_buy),
    ):
        _flag(quality, symbol, bars.index[mask], reason)
    for day, row in bars.loc[invalid].iterrows():
        quality["issues"].append(
            {
                "symbol": symbol,
                "date": str(day.date()),
                "reason": "invalid_turnover",
                "trade_count": int(row["count"]),
                "volume": float(row["volume"]),
                "quote_volume": float(row["quote_volume"]),
            }
        )
    out = bars[["open", "high", "low", "close", "volume", "quote_volume"]].astype(float)
    out["taker_buy_ratio"] = b.div(v.where(v.gt(0))).mask(invalid | bad_buy | idle)
    out.loc[invalid, ["volume", "quote_volume"]] = np.nan
    if (idle & (v.ne(0) | q.ne(0))).any():
        raise ValueError(f"{symbol} 成交笔数和成交量的零值不一致")
    return out


def _load_symbol(source, symbol, calendar, archives, quality):
    frames = {}
    for kind, tag in (("klines", "1d"), ("fundingRate", "fundingRate")):
        chunks = []
        for month in calendar.strftime("%Y-%m").unique():
            path = source / "raw" / "um" / kind / symbol / f"{symbol}-{tag}-{month}.zip"
            relative = path.relative_to(source).as_posix()
            if not path.exists() and not path.with_suffix(".zip.sha256").exists():
                quality["missing_archives"].append(relative)
                continue
            if path.resolve() != path:
                raise ValueError(f"归档路径包含链接 {relative}")
            frame = read_month(path, kind, month)
            archives.append(
                {
                    "path": relative,
                    "sha256": frame.attrs.pop("sha256"),
                    "rows": len(frame),
                }
            )
            chunks.append(frame)
        if not chunks:
            raise ValueError(f"{symbol} 完全缺失 {kind}，无法评估")
        frames[kind] = pd.concat(chunks, verify_integrity=True)
    bars, events = frames["klines"], frames["fundingRate"]
    quality["kline_rows"] += len(bars)
    quality["funding_events"] += len(events)
    rates, uncertain = _checked_funding(events)
    _flag(quality, symbol, calendar.difference(bars.index), "missing_kline")
    _flag(quality, symbol, calendar.difference(rates.index), "missing_funding")
    _flag(
        quality,
        symbol,
        rates.index[rates.isna()].difference(uncertain),
        "incomplete_funding",
    )
    _flag(quality, symbol, uncertain, "ambiguous_funding_boundary")
    clean = _clean_bars(bars, symbol, quality).reindex(calendar)
    clean["funding_rate"] = rates.reindex(calendar)
    return clean, events.assign(symbol=symbol).reset_index()


def _json(path: Path, obj: dict) -> None:
    path.write_text(
        json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _publish(stage: Path, output: Path) -> None:
    """只发布完整产物。重复运行可复核同一批文件，绝不混入已有研究或覆盖不同结果。"""
    if not output.exists():
        stage.rename(output)
        return
    if not output.is_dir():
        raise FileExistsError(output)
    existing = {p.name for p in output.iterdir()}
    if not existing:
        for item in sorted(stage.iterdir(), key=lambda p: p.name == "manifest.json"):
            item.rename(output / item.name)
        return
    if existing != {p.name for p in stage.iterdir()} or any(
        (output / name).is_symlink()
        or not (output / name).is_file()
        or (output / name).read_bytes() != (stage / name).read_bytes()
        for name in existing
    ):
        raise FileExistsError(f"{output} 已有不同内容，请使用新的空目录")


def import_crypto(source: Path, output: Path) -> dict:
    """从校验过的冻结名单和月归档生成完整日历、逐笔原证与可复算清单。"""
    source, output = Path(source).resolve(), Path(output).resolve()
    if source == output or source in output.parents or output in source.parents:
        raise ValueError("输出目录和只读归档目录必须相互独立")
    symbols, cohort = _cohort(source)
    calendar = pd.date_range(START, END, freq="D", name="date")
    quality = {
        "days": len(calendar),
        "symbol_count": len(symbols),
        "kline_rows": 0,
        "funding_events": 0,
        "missing_archives": [],
        "missing_cells": {},
        "issues": [],
    }
    manifest = {
        "kind": "crypto_pilot",
        "research_only": True,
        "start": START,
        "end": END,
        "source": SOURCE_URL,
        "timezone": "UTC",
        "index": "UTC 开盘日，23:59:59.999 收盘",
        "cohort": cohort,
        "symbols": symbols,
        "fields": PILOT_FIELDS,
        "units": UNITS,
        "funding_events": "calc_time_ms 为原始 UTC 毫秒，last_funding_rate 为当次结算的小数费率",
        "archives": [],
        "sha256": {},
    }
    instruments, settlements = {}, []
    for symbol in symbols:
        instruments[symbol], events = _load_symbol(
            source, symbol, calendar, manifest["archives"], quality
        )
        settlements.append(events)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=output.parent, prefix=f".{output.name}-"
    ) as temporary:
        stage = Path(temporary)
        for field in PILOT_FIELDS:
            panel = pd.DataFrame(
                {s: instruments[s][field] for s in symbols}, index=calendar
            )
            quality["missing_cells"][field] = int(panel.isna().to_numpy().sum())
            panel.to_parquet(stage / f"{field}.parquet")
        pd.concat(settlements, ignore_index=True).to_parquet(
            stage / "funding_events.parquet", index=False
        )
        quality["issue_counts"] = dict(
            Counter(item["reason"] for item in quality["issues"])
        )
        _json(stage / "quality.json", quality)
        for path in sorted(stage.iterdir()):
            manifest["sha256"][path.name] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        _json(stage / "manifest.json", manifest)
        _publish(stage, output)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", type=Path, required=True, help="本地 real 目录，只读"
    )
    parser.add_argument("--output", type=Path, required=True, help="独立的试点输出目录")
    args = parser.parse_args()
    manifest = import_crypto(args.source, args.output)
    print(
        f"研究样例已校验 {len(manifest['archives'])} 份月档，"
        f"{len(manifest['symbols'])} 个合约，UTC {START} 至 {END}。"
        f"明细见 {args.output / 'quality.json'} 和 manifest.json"
    )


if __name__ == "__main__":
    main()
