"""Binance 公开归档访问（只读、可校验、可复现）。

只做三件事：枚举符号/月份、下载月档 ZIP 及其 ``.CHECKSUM``、解析成 DataFrame。
不做业务映射（那是 ``data/ingest.py`` 的职责），不读任何凭据，不连接交易接口。

硬约束：

- **校验必须**：每个 ZIP 必须配对一个 ``.CHECKSUM`` 文件；缺失即 ``ChecksumError``，
  sha256 不一致即 ``ChecksumError``，绝不静默使用损坏文件。
- **来源可追溯**：每次真实下载往 ``provenance.jsonl`` 追加 URL、时间、sha256、字节数。
- **有界限速**：全局最小请求间隔 + 指数退避重试；不做无界并发。
- **缓存优先**：已下载且校验记录一致的 ZIP 直接复用，不再发起网络请求。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import pandas as pd

VISION_ROOT = "https://data.binance.vision"
S3_ROOT = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"

#: (market, kind) -> 月档目录前缀（S3 key 前缀）
_PREFIX: dict[tuple[str, str], str] = {
    ("um", "klines"): "data/futures/um/monthly/klines/",
    ("um", "fundingRate"): "data/futures/um/monthly/fundingRate/",
    ("spot", "klines"): "data/spot/monthly/klines/",
}

_TEMPLATE: dict[tuple[str, str], str] = {
    ("um", "klines"): (
        "{root}/data/futures/um/monthly/klines/{symbol}/1d/{symbol}-1d-{month}.zip"
    ),
    ("um", "fundingRate"): (
        "{root}/data/futures/um/monthly/fundingRate/{symbol}/"
        "{symbol}-fundingRate-{month}.zip"
    ),
    ("spot", "klines"): (
        "{root}/data/spot/monthly/klines/{symbol}/1d/{symbol}-1d-{month}.zip"
    ),
}

UA = "crypto-factor-lab-public-data/1.0 (research; read-only)"


class ArchiveError(RuntimeError):
    """归档访问失败（网络、缺文件、校验）。"""


class ChecksumError(ArchiveError):
    """ZIP 缺少 CHECKSUM 或 sha256 不一致。"""


@dataclass(frozen=True)
class ArchiveFile:
    """一次归档获取的结果（缓存命中时 ``from_cache=True``）。"""

    market: str
    kind: str
    symbol: str
    month: str
    url: str
    path: str
    sha256: str
    bytes: int
    fetched_at: str
    from_cache: bool


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_checksum(text: str) -> str:
    """``<sha256>  <file>`` 或只有 sha256 两种格式。"""

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        token = line.split()[0]
        if re.fullmatch(r"[0-9a-fA-F]{64}", token):
            return token.lower()
    raise ChecksumError(f"CHECKSUM 内容无法解析：{text[:120]!r}")


def _unit_of(raw: str) -> str:
    """按数量级判断 K 线时间戳单位：13 位毫秒、16 位微秒。"""

    digits = len(raw.strip().lstrip("-"))
    if digits >= 16:
        return "us"
    if digits >= 11:
        return "ms"
    return "s"


def read_klines_zip(path: str | Path) -> pd.DataFrame:
    """读取月档 K 线 ZIP，自动识别有无表头与时间戳单位。"""

    frame = pd.read_csv(path, header=None)
    if frame.empty:
        return pd.DataFrame(
            columns=[
                "open_time",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "close_time",
                "quote_volume",
                "count",
                "taker_buy_volume",
                "taker_buy_quote_volume",
                "ignore",
            ]
        )
    first = str(frame.iloc[0, 0]).strip()
    if not re.fullmatch(r"-?\d+", first):
        frame = pd.read_csv(path)
        time_col = frame.columns[0]
    else:
        frame.columns = [
            "open_time",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "close_time",
            "quote_volume",
            "count",
            "taker_buy_volume",
            "taker_buy_quote_volume",
            "ignore",
        ][: len(frame.columns)]
        time_col = "open_time"
    unit = _unit_of(str(frame[time_col].iloc[0]))
    for col in ("open_time", "close_time"):
        if col in frame.columns:
            frame[col] = pd.to_datetime(
                pd.to_numeric(frame[col], errors="coerce"), unit=unit, utc=True
            )
    numeric = [col for col in frame.columns if col not in {"open_time", "close_time"}]
    for col in numeric:
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    return frame.sort_values("open_time", kind="stable").reset_index(drop=True)


def read_funding_zip(path: str | Path) -> pd.DataFrame:
    """读取月档资金费率 ZIP（表头可选，兼容早期无表头/两列格式）。"""

    frame = pd.read_csv(path, header=None)
    if frame.empty:
        return pd.DataFrame(
            columns=["calc_time", "funding_interval_hours", "funding_rate_8h"]
        )
    first = str(frame.iloc[0, 0]).strip()
    if re.fullmatch(r"-?\d+", first):
        if frame.shape[1] >= 3:
            frame = frame.iloc[:, :3].copy()
            frame.columns = [
                "calc_time",
                "funding_interval_hours",
                "last_funding_rate",
            ]
        else:
            frame = frame.iloc[:, :2].copy()
            frame.columns = ["calc_time", "last_funding_rate"]
            frame["funding_interval_hours"] = 8.0
    else:
        frame = pd.read_csv(path)
        frame.columns = [str(column) for column in frame.columns]
        if "calc_time" not in frame.columns:
            raw = pd.read_csv(path, header=None).iloc[:, :3]
            raw.columns = ["calc_time", "funding_interval_hours", "last_funding_rate"]
            frame = raw
        if "last_funding_rate" not in frame.columns:
            frame = frame.rename(columns={frame.columns[-1]: "last_funding_rate"})
    if "funding_interval_hours" not in frame.columns:
        frame["funding_interval_hours"] = 8.0
    unit = _unit_of(str(frame["calc_time"].iloc[0]))
    frame["calc_time"] = pd.to_datetime(
        pd.to_numeric(frame["calc_time"], errors="coerce"), unit=unit, utc=True
    )
    frame["funding_interval_hours"] = pd.to_numeric(
        frame["funding_interval_hours"], errors="coerce"
    )
    frame["funding_rate_8h"] = pd.to_numeric(
        frame["last_funding_rate"], errors="coerce"
    )
    return frame.sort_values("calc_time", kind="stable").reset_index(drop=True)


class BinanceVisionArchive:
    """带限速、重试、校验与来源记录的公开归档客户端。"""

    def __init__(
        self,
        root: str | Path = "data_store/real/raw",
        *,
        min_interval: float = 0.25,
        timeout: float = 30.0,
        retries: int = 5,
        backoff: float = 1.8,
        max_backoff: float = 45.0,
        max_workers: int = 6,
        jitter: float = 0.15,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.min_interval = max(float(min_interval), 0.0)
        self.timeout = float(timeout)
        self.retries = max(int(retries), 1)
        self.backoff = float(backoff)
        self.max_backoff = float(max_backoff)
        self.max_workers = max(int(max_workers), 1)
        self.jitter = max(float(jitter), 0.0)
        self._lock = threading.Lock()
        self._last_request = 0.0
        self._months_cache: dict[tuple[str, str, str], list[str]] = {}
        self.provenance_path = self.root.parent / "provenance.jsonl"
        self.cache_dir = self.root.parent / "cache"
        self.n_requests = 0
        self.n_cache_hits = 0
        self._provenance_lock = threading.Lock()

    # ---------------------------------------------------------------- network
    def _throttle(self) -> None:
        # 全局串行化请求起点，保证并发下载时总速率仍受限。
        with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
        if self.jitter:
            time.sleep(random.uniform(0, self.jitter))

    def _get(self, url: str, *, binary: bool = True):
        last: Exception | None = None
        for attempt in range(self.retries):
            self._throttle()
            with self._lock:
                self.n_requests += 1
            request = urllib.request.Request(url, headers={"User-Agent": UA})
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    body = resp.read()
                    return body if binary else body.decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise ArchiveError(f"404 {url}") from exc
                last = exc
                if exc.code == 429:
                    retry_after = float(exc.headers.get("Retry-After", 0) or 0)
                    time.sleep(min(self.max_backoff, max(retry_after, 2.0)))
                    continue
                if exc.code < 500:
                    raise ArchiveError(f"HTTP {exc.code} {url}") from exc
            except Exception as exc:  # noqa: BLE001 - 网络抖动/SSL EOF/超时：退避后重试
                last = exc
            delay = min(self.max_backoff, self.backoff ** (attempt + 1))
            time.sleep(delay + random.uniform(0, self.jitter))
        raise ArchiveError(
            f"请求失败（重试 {self.retries} 次）：{url}；最后错误：{last}"
        )

    # ---------------------------------------------------------------- listing
    def list_symbols(
        self, market: str = "um", kind: str = "klines", interval: str = "1d"
    ) -> list[str]:
        """枚举完整历史符号目录（含已退市符号的归档）。"""

        prefix = _PREFIX[(market, kind)]
        found: set[str] = set()
        marker = ""
        for _ in range(20):
            url = f"{S3_ROOT}?delimiter=/&max-keys=1000&prefix={prefix}"
            if marker:
                url += f"&marker={quote(marker, safe='')}"
            text = self._get(url, binary=False)
            for tag in re.findall(r"<Prefix>(.*?)</Prefix>", text):
                if (
                    tag.startswith(prefix)
                    and tag.endswith("/")
                    and len(tag) > len(prefix)
                ):
                    found.add(tag[len(prefix) : -1])
            next_marker = re.search(r"<NextMarker>(.*?)</NextMarker>", text)
            marker = next_marker.group(1) if next_marker else ""
            if "<IsTruncated>true</IsTruncated>" not in text or not marker:
                break
        if not found:
            raise ArchiveError(f"未枚举到任何符号：{prefix}")
        return sorted(found)

    def list_months(
        self,
        symbol: str,
        market: str = "um",
        kind: str = "klines",
        interval: str = "1d",
    ) -> list[str]:
        """单符号已存在的月份（``YYYY-MM`` 降序）。"""

        base = _PREFIX[(market, kind)]
        key = (market, kind, symbol)
        if key in self._months_cache:
            return self._months_cache[key]
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self.cache_dir / f"months_{market}_{kind}_{symbol}.json"
        if cache_path.is_file():
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            if payload.get("symbol") == symbol:
                months = [str(item) for item in payload.get("months", [])]
                self._months_cache[key] = months
                return months
        if kind == "klines":
            prefix = f"{base}{symbol}/{interval}/"
        else:
            prefix = f"{base}{symbol}/"
        url = f"{S3_ROOT}?max-keys=1000&prefix={quote(prefix, safe=':/')}"
        text = self._get(url, binary=False)
        months: set[str] = set()
        for key_name in re.findall(r"<Key>(.*?)</Key>", text):
            match = re.search(r"(\d{4}-\d{2})\.zip$", key_name)
            if match:
                months.add(match.group(1))
        ordered = sorted(months, reverse=True)
        cache_path.write_text(
            json.dumps({"symbol": symbol, "months": ordered, "fetched_at": _now()}),
            encoding="utf-8",
        )
        self._months_cache[key] = ordered
        return ordered

    # ------------------------------------------------------------------ fetch
    def _destination(self, symbol: str, month: str, market: str, kind: str) -> Path:
        if kind == "klines":
            name = f"{symbol}-1d-{month}.zip"
        else:
            name = f"{symbol}-fundingRate-{month}.zip"
        return self.root / market / kind / symbol / name

    def _url(self, symbol: str, month: str, market: str, kind: str) -> str:
        return _TEMPLATE[(market, kind)].format(
            root=VISION_ROOT, symbol=symbol, month=month
        )

    def _record(self, payload: dict) -> None:
        with (
            self._provenance_lock,
            self.provenance_path.open("a", encoding="utf-8") as handle,
        ):
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def fetch(
        self,
        symbol: str,
        month: str,
        *,
        market: str = "um",
        kind: str = "klines",
    ) -> ArchiveFile:
        """下载并校验单个月档；缓存命中不触网。"""

        url = self._url(symbol, month, market, kind)
        dest = self._destination(symbol, month, market, kind)
        sidecar = dest.with_suffix(dest.suffix + ".sha256")
        if dest.is_file() and sidecar.is_file():
            digest = sidecar.read_text(encoding="utf-8").strip()
            if digest and _sha256(dest.read_bytes()) == digest:
                self.n_cache_hits += 1
                return ArchiveFile(
                    market=market,
                    kind=kind,
                    symbol=symbol,
                    month=month,
                    url=url,
                    path=str(dest),
                    sha256=digest,
                    bytes=dest.stat().st_size,
                    fetched_at=_now(),
                    from_cache=True,
                )

        try:
            checksum_text = self._get(url + ".CHECKSUM", binary=False)
        except ArchiveError as exc:
            raise ChecksumError(
                f"缺少或无法获取 CHECKSUM：{url}.CHECKSUM（{exc}）"
            ) from exc
        expected = _parse_checksum(checksum_text)

        payload = self._get(url, binary=True)
        actual = _sha256(payload)
        if actual != expected:
            raise ChecksumError(f"sha256 不一致：{url}；期望 {expected}，实际 {actual}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part")
        tmp.write_bytes(payload)
        os.replace(tmp, dest)
        sidecar.write_text(actual + "\n", encoding="utf-8")
        self._record(
            {
                "fetched_at": _now(),
                "url": url,
                "path": str(dest),
                "sha256": actual,
                "bytes": len(payload),
                "symbol": symbol,
                "month": month,
                "market": market,
                "kind": kind,
            }
        )
        return ArchiveFile(
            market=market,
            kind=kind,
            symbol=symbol,
            month=month,
            url=url,
            path=str(dest),
            sha256=actual,
            bytes=len(payload),
            fetched_at=_now(),
            from_cache=False,
        )

    def fetch_many(
        self, specs: list[tuple[str, str]], *, market: str = "um", kind: str = "klines"
    ) -> dict[tuple[str, str], object]:
        """有界并发下载 ``(symbol, month)`` 列表；异常作为值返回，由调用方记录。"""

        results: dict[tuple[str, str], object] = {}
        if not specs:
            return results
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = {
                pool.submit(self.fetch, symbol, month, market=market, kind=kind): (
                    symbol,
                    month,
                )
                for symbol, month in specs
            }
            for future, key in futures.items():
                try:
                    results[key] = future.result()
                except Exception as exc:  # noqa: BLE001 - 汇总给质量报告
                    results[key] = exc
        return results

    def asdict(self) -> dict:
        return {
            "root": str(self.root),
            "min_interval": self.min_interval,
            "n_requests": self.n_requests,
            "n_cache_hits": self.n_cache_hits,
        }


def load_archive_frame(
    archive: BinanceVisionArchive, files: list[ArchiveFile], reader
) -> pd.DataFrame:
    """把一组 ``ArchiveFile`` 读成拼接后的长表（空列表返回空表）。"""

    frames = [reader(item.path) for item in files]
    if not frames:
        return pd.DataFrame()
    return (
        pd.concat(frames, ignore_index=True)
        .sort_values(frames[0].columns[0], kind="stable")
        .reset_index(drop=True)
    )


__all__ = [
    "ArchiveError",
    "ArchiveFile",
    "BinanceVisionArchive",
    "ChecksumError",
    "load_archive_frame",
    "read_funding_zip",
    "read_klines_zip",
]
