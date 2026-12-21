"""从已核验的 chenditc/investment_data 日线归档转换行情，不联网、不解压到磁盘。"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
import sys
import tarfile
import zlib
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

import numpy as np

from .data import _VWAP_TOLERANCE

# chenditc/investment_data 2026-12-17 发布清单中 qlib_bin.tar.gz 的 archive_sha256。
DEFAULT_SHA256 = "0131fd2ee2089075315e7514fa07af64da6fe86d006cb147a02a59c69947ac21"
_BENCHMARKS = {"csi500": "SH000905", "csi1000": "SH000852"}
_FIELDS = ("open", "high", "low", "close", "volume", "amount", "vwap")
_CALENDAR = "qlib_bin/calendars/day.txt"
_MAX_FILE_BYTES = 4 * 1024**2
_MAX_ARCHIVE_BYTES = 4 * 1024**3
_MAX_PENDING_BYTES = 256 * 1024**2
_MAX_EXAMPLES = 10


def _feature_path(symbol: str, name: str) -> str:
    return f"qlib_bin/features/{symbol.lower()}/{name}.day.bin"


def _read_members(source: BinaryIO, wanted: set[str]) -> Iterator[tuple[str, bytes]]:
    """只读请求的普通文件，拒绝链接、父目录跳转和重名内容。"""
    source.seek(0)
    seen = set()
    options = {"stream": True} if sys.version_info >= (3, 13) else {}
    total = 0
    with (
        gzip.GzipFile(fileobj=source, mode="rb") as compressed,
        tarfile.open(
            fileobj=compressed, mode="r|", bufsize=65536, **options
        ) as archive,
    ):
        for index, member in enumerate(archive):
            name = member.name.removeprefix("./")
            if (
                name.startswith("/")
                or ".." in name.split("/")
                or "\\" in name
                or ":" in name
                or not (member.isfile() or member.isdir())
                or member.issparse()
            ):
                raise ValueError(f"归档含不允许的路径、链接或特殊文件 {name!r}")
            total += member.size
            if total > _MAX_ARCHIVE_BYTES or index >= 200_000:
                raise ValueError("归档超出本工具支持的日线文件规模")
            if name not in wanted:
                continue
            if (
                name in seen
                or not member.isfile()
                or not 0 < member.size <= _MAX_FILE_BYTES
            ):
                raise ValueError(f"归档成员重名、为空或大小异常 {name}")
            seen.add(name)
            with archive.extractfile(member) as handle:
                yield name, handle.read()


def _iso(value: str) -> str:
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise ValueError(f"日期格式应为 YYYY-MM-DD，实际为 {value!r}")


@dataclass
class _Layout:
    days: list[str]
    begin: int
    calendar_size: int
    # 区间按日期切片为左闭右开下标。每只股票可以多次进入、退出。
    members: dict[str, list[tuple[int, int]]]
    benchmark: np.ndarray | None = None

    def in_pool(self, symbol: str) -> np.ndarray:
        mask = np.zeros(len(self.days), dtype=bool)
        for left, right in self.members[symbol]:
            mask[left:right] = True
        return mask


def _slice_binary(raw: bytes, layout: _Layout, name: str) -> np.ndarray:
    """首元素是 Qlib 全局日历偏移，其余为小端 float32，不应再次乘复权因子。"""
    if len(raw) < 8 or len(raw) % 4:
        raise ValueError(f"二进制字段长度异常 {name}")
    values = np.frombuffer(raw, dtype="<f4")
    offset = float(values[0])
    if (
        not offset.is_integer()
        or offset < 0
        or offset + len(values) - 1 > layout.calendar_size
    ):
        raise ValueError(f"二进制字段起点或长度超出交易日历 {name}")
    left = max(layout.begin, int(offset))
    right = min(layout.begin + len(layout.days), int(offset) + len(values) - 1)
    output = np.full(len(layout.days), np.nan)
    if left < right:
        output[left - layout.begin : right - layout.begin] = values[
            1 + left - int(offset) : 1 + right - int(offset)
        ]
    return output


def _read_layout(
    source: BinaryIO, index: str, start: str, end: str, limit: int | None
) -> _Layout:
    if index not in _BENCHMARKS:
        raise ValueError("index 应为 csi500 或 csi1000")
    if _iso(start) > _iso(end):
        raise ValueError("起始日期不能晚于结束日期")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("limit 应为正整数")
    instrument_path = f"qlib_bin/instruments/{index}.txt"
    benchmark_path = _feature_path(_BENCHMARKS[index], "close")
    files = dict(_read_members(source, {_CALENDAR, instrument_path, benchmark_path}))
    if _CALENDAR not in files or instrument_path not in files:
        raise ValueError(f"归档缺少 {_CALENDAR} 或 {instrument_path}")
    calendar = [_iso(day) for day in files[_CALENDAR].decode("utf-8-sig").splitlines()]
    if not calendar or calendar != sorted(set(calendar)):
        raise ValueError("交易日历须严格升序且不重复")
    begin = bisect_left(calendar, start)
    days = calendar[begin : bisect_right(calendar, end)]
    if not days:
        raise ValueError("指定区间内没有交易日")
    if end > calendar[-1]:
        raise ValueError(f"请求的结束日期超出已发布日历末日 {calendar[-1]}")

    members = defaultdict(list)
    for line in files[instrument_path].decode("utf-8-sig").splitlines():
        parts = line.split()
        if len(parts) != 3 or not re.fullmatch(
            r"(?:SH|SZ|BJ)[0-9]{6}", parts[0].upper()
        ):
            raise ValueError(f"成分表格式异常 {line!r}")
        symbol, first, last = parts
        if _iso(first) > _iso(last):
            raise ValueError(f"{symbol} 的成分股区间起点晚于终点")
        # 成分表两端日期均包含在池中，可能落在非交易日。
        left, right = bisect_left(days, first), bisect_right(days, last)
        if left < right:
            members[symbol.upper()].append((left, right))
    if not members:
        raise ValueError(f"{index} 在指定区间内没有成分股记录")
    if limit is not None:
        # 不能从今日仍上市、有后续收益或样本内曾入池的股票中倒推初始名单。
        initial = sorted(
            code
            for code, periods in members.items()
            if any(left == 0 for left, _ in periods)
        )
        if len(initial) < limit:
            raise ValueError(
                f"首个交易日 {days[0]} 只有 {len(initial)} 个有效成员，少于 limit"
            )
        members = {symbol: members[symbol] for symbol in initial[:limit]}

    layout = _Layout(days, begin, len(calendar), dict(members))
    if benchmark_path in files:
        levels = _slice_binary(files[benchmark_path], layout, benchmark_path)
        if not (np.isfinite(levels) & (levels > 0)).all():
            raise ValueError("归档中的基准指数不能完整覆盖请求区间")
        layout.benchmark = levels
    return layout


def _quotes(
    source: BinaryIO, layout: _Layout
) -> Iterator[tuple[str, dict[str, np.ndarray]]]:
    """按证券流式读取，字段齐全后立即释放，不缓存整个市场的历史。"""
    wanted = {
        _feature_path(symbol, field): (symbol, field)
        for symbol in layout.members
        for field in _FIELDS
    }
    pending = defaultdict(dict)
    emitted = set()
    buffered = 0
    for filename, contents in _read_members(source, set(wanted)):
        symbol, field = wanted[filename]
        values = _slice_binary(contents, layout, filename)
        pending[symbol][field] = values
        buffered += values.nbytes
        if buffered > _MAX_PENDING_BYTES:
            raise ValueError("同一股票的字段过于分散，超出可用转换缓冲区")
        if len(pending[symbol]) == len(_FIELDS):
            columns = pending.pop(symbol)
            emitted.add(symbol)
            buffered -= sum(column.nbytes for column in columns.values())
            yield symbol, columns
    missing = sorted(set(layout.members).difference(emitted))
    if missing:
        raise ValueError(
            f"归档缺少 {len(missing)} 只股票的必要字段，例如 {missing[:5]}"
        )


def _validate_quotes(
    columns: dict[str, np.ndarray],
) -> tuple[dict[str, np.ndarray], np.ndarray, np.ndarray]:
    """失去可靠报价时跳过该行，只有成交信息有疑问时保留价格并同时遮掉金额和均价。"""
    opening, high, low, close, volume, amount, vwap = (columns[key] for key in _FIELDS)
    # 这个发布包的量已随价格反向复权，手转股、千元转元后应满足量×均价≈额。
    volume *= 100
    amount *= 1000
    quoted = (
        np.isfinite(opening)
        & np.isfinite(high)
        & np.isfinite(low)
        & np.isfinite(close)
        & np.isfinite(volume)
    )
    consistent = (
        (low > 0)
        & (high >= np.maximum(opening, close))
        & (low <= np.minimum(opening, close))
        & (volume >= 0)
    )
    valid = quoted & consistent
    reliable = (
        np.isfinite(amount)
        & np.isfinite(vwap)
        & (amount > 0)
        & (volume > 0)
        & (vwap > 0)
        & (vwap >= low * (1 - _VWAP_TOLERANCE))
        & (vwap <= high * (1 + _VWAP_TOLERANCE))
        & (np.abs(volume * vwap - amount) <= _VWAP_TOLERANCE * amount)
    )
    anomalies = {
        "no_quote": ~quoted,
        "invalid_ohlcv": quoted & ~consistent,
        "masked_amount_vwap": valid & ~reliable,
    }
    return anomalies, valid, reliable


def _write_csv(source: BinaryIO, layout: _Layout, output: Path) -> dict:
    count = Counter()
    active_count = Counter()
    examples = defaultdict(list)
    n_days = len(layout.days)
    expected = np.zeros(n_days, dtype=int)
    observed = np.zeros(n_days, dtype=int)
    day_counts = np.zeros(n_days, dtype=int)
    missing_symbols = []
    with output.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        header = ["date", "symbol", *_FIELDS, "in_universe"]
        if layout.benchmark is not None:
            header.append("benchmark_close")
        writer.writerow(header)

        for symbol, columns in _quotes(source, layout):
            active = layout.in_pool(symbol)
            issues, valid, reliable = _validate_quotes(columns)
            expected += active
            observed += active & valid
            day_counts += valid
            if not valid.any():
                missing_symbols.append(symbol)
            for reason, positions in issues.items():
                count[reason] += int(positions.sum())
                active_count[reason] += int((positions & active).sum())
                capacity = _MAX_EXAMPLES - len(examples[reason])
                if capacity > 0:
                    examples[reason].extend(
                        [symbol, layout.days[i]]
                        for i in np.flatnonzero(positions)[:capacity]
                    )

            # 不回填停牌，不在退池后删掉本来可以估值的行情。
            positions = np.flatnonzero(valid)
            dates = [layout.days[i] for i in positions]
            values = {name: columns[name][positions].tolist() for name in _FIELDS}
            for i in np.flatnonzero(~reliable[positions]):
                values["amount"][i] = ""
                values["vwap"][i] = ""
            series = [
                dates,
                [symbol] * len(positions),
                *values.values(),
                active[positions].astype(int).tolist(),
            ]
            if layout.benchmark is not None:
                series.append(layout.benchmark[positions].tolist())
            writer.writerows(zip(*series, strict=True))

    if not day_counts.sum():
        raise ValueError("区间内没有可用 OHLCV 行情，不能生成空文件")
    if (day_counts == 0).any():
        absent = [layout.days[i] for i in np.flatnonzero(day_counts == 0)]
        raise ValueError(
            f"有 {len(absent)} 个交易日全体缺测，无法保持完整交易日历，例如 {absent[:5]}"
        )
    if day_counts.sum() == count["masked_amount_vwap"]:
        raise ValueError("所有样本的成交额与成交均价均不可靠，请核对归档单位")
    return {
        "rows": int(day_counts.sum()),
        "symbols": len(layout.members),
        "symbols_without_quotes": sorted(missing_symbols),
        "calendar_days": n_days,
        "first_date": layout.days[0],
        "last_date": layout.days[-1],
        "expected_member_days": int(expected.sum()),
        "in_universe_rows": int(observed.sum()),
        "first_day_members": int(expected[0]),
        "last_day_members": int(expected[-1]),
        "days_without_members": int((expected == 0).sum()),
        "days_without_in_pool_quotes": int((observed == 0).sum()),
        "skipped": count["no_quote"] + count["invalid_ohlcv"],
        "issues": dict(count),
        "in_universe_issues": dict(active_count),
        "examples": dict(examples),
        "handling": {
            "no_quote": "OHLCV 有缺测，跳过该行。含尚未上市、停牌或已不再报价等情形。",
            "invalid_ohlcv": "OHLC 区间、正值或成交量异常，跳过该行。",
            "masked_amount_vwap": "量、额、均价无法相互核对或均价超出价格区间，保留 OHLCV，成交额与均价同时留空。",
        },
    }


def convert_archive(
    archive: Path,
    *,
    index: str,
    start: str,
    end: str,
    output: Path,
    limit: int | None = None,
    sha256: str = DEFAULT_SHA256,
) -> dict:
    """先校验完整归档，再写全新的日线 CSV 和同名 .quality.json 质检记录。"""
    archive, output = Path(archive), Path(output)
    quality = output.with_suffix(".quality.json")
    if output.suffix.lower() != ".csv" or output.exists() or quality.exists():
        raise ValueError("请指定未使用的 .csv 路径，不覆盖旧行情或质检记录")
    digest = sha256.lower().removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("SHA256 必须为发布清单中的 64 位十六进制摘要")
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        # 文件通过全部校验前只写临时目录，切勿把半份日线当作完整输入。
        with (
            archive.open("rb") as source,
            TemporaryDirectory(prefix=".qlib-", dir=output.parent) as folder,
        ):
            actual = hashlib.file_digest(source, "sha256").hexdigest()
            if actual != digest:
                raise ValueError("归档 SHA256 校验失败，请核对发布版本和完整性")
            layout = _read_layout(source, index, start, end, limit)
            pending_csv = Path(folder) / "quotes.csv"
            pending_quality = Path(folder) / "quality.json"
            results = _write_csv(source, layout, pending_csv)
            results.update(
                {
                    "archive": archive.name,
                    "sha256": digest,
                    "index": index,
                    "benchmark": _BENCHMARKS[index]
                    if layout.benchmark is not None
                    else None,
                    "start": start,
                    "end": end,
                    "limit": limit,
                    "membership": "首日按代码取前 N，只在实际成分日参与"
                    if limit
                    else "按历史成分区间逐日判断",
                    "units": "沿用发布包归一化价格，成交量乘 100，成交额乘 1000",
                    "vwap_tolerance": _VWAP_TOLERANCE,
                }
            )
            with pending_quality.open("x", encoding="utf-8") as handle:
                json.dump(
                    results, handle, ensure_ascii=False, indent=2, allow_nan=False
                )
                handle.write("\n")
            # 同目录无覆盖发布。Windows 的 rename 已拒绝同名目标。
            if sys.platform == "win32":
                pending_quality.rename(quality)
                pending_csv.rename(output)
            else:
                quality.hardlink_to(pending_quality)
                output.hardlink_to(pending_csv)
        return results
    except (OSError, tarfile.TarError, EOFError, zlib.error, csv.Error) as error:
        raise ValueError(f"无法读取归档或写入转换结果。{error}") from error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive", required=True, type=Path, help="本地 qlib_bin.tar.gz"
    )
    parser.add_argument(
        "--index", required=True, choices=tuple(_BENCHMARKS), help="指数股票池"
    )
    parser.add_argument("--start", required=True, help="起始日期 YYYY-MM-DD，含当日")
    parser.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD，含当日")
    parser.add_argument("--output", required=True, type=Path, help="新的 CSV 路径")
    parser.add_argument(
        "--limit", type=int, help="仅从首个交易日的成分中按代码取前 N，只用于小样本"
    )
    parser.add_argument(
        "--sha256",
        default=DEFAULT_SHA256,
        help="默认为 2026-12-17 发布清单，其他版本须显式提供可信摘要",
    )
    arguments = parser.parse_args()
    try:
        report = convert_archive(**vars(arguments))
    except ValueError as error:
        parser.error(str(error))
    print(
        f"已写入 {arguments.output}，{report['symbols']} 只股票，{report['rows']} 行。"
        f"跳过 {report['skipped']} 行，另有 {report['issues']['masked_amount_vwap']} 行成交额和均价留空。"
    )
    print(f"质检记录见 {arguments.output.with_suffix('.quality.json')}")


if __name__ == "__main__":
    main()
