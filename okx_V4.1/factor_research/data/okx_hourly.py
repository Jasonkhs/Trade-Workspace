"""OKX 公开小时行情。只访问无认证 GET 接口，不读取本地凭据。"""

from __future__ import annotations

import math
import time

import requests

HOUR_MS = 3_600_000
BASE_URL = "https://www.okx.com"


class PublicDataError(RuntimeError):
    """公开行情不可用或格式不符合预期。"""


class OkxHourlyFeed:
    def __init__(
        self, session: requests.Session | None = None, *, timeout: float = 15.0
    ):
        self.session = session or requests.Session()
        self.timeout = timeout
        self.last_request = 0.0

    def _get(self, path: str, params: dict[str, str]) -> list:
        wait = 0.12 - (time.monotonic() - self.last_request)
        if wait > 0:
            time.sleep(wait)
        self.last_request = time.monotonic()
        try:
            response = self.session.get(
                BASE_URL + path, params=params, timeout=self.timeout
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise PublicDataError(f"OKX 公开接口请求失败：{path}: {exc}") from exc
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise PublicDataError(f"OKX 公开接口返回错误：{path}: {payload!r}")
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise PublicDataError(f"OKX 公开接口缺少 data 列表：{path}")
        return rows

    def candles(self, symbol: str, start_ms: int, end_ms: int) -> list[dict]:
        """返回 [start,end) 内已确认 K 线；成交额取 volCcyQuote，单位 USDT。"""

        if not symbol.endswith("-USDT-SWAP") or start_ms >= end_ms:
            raise ValueError("仅支持 USDT 永续和递增时间区间")
        cursor = end_ms
        found: dict[int, dict] = {}
        for _ in range(12):
            page = self._get(
                "/api/v5/market/history-candles",
                {"instId": symbol, "bar": "1H", "after": str(cursor), "limit": "300"},
            )
            if not page:
                break
            oldest = cursor
            for raw in page:
                if not isinstance(raw, list) or len(raw) < 9:
                    raise PublicDataError(f"{symbol} K 线字段不足")
                try:
                    stamp = int(raw[0])
                    values = [float(raw[index]) for index in (1, 2, 3, 4, 7)]
                except (TypeError, ValueError) as exc:
                    raise PublicDataError(f"{symbol} K 线数值非法") from exc
                oldest = min(oldest, stamp)
                if raw[8] != "1" or stamp < start_ms or stamp >= end_ms:
                    continue
                opening, high, low, close, quote_volume = values
                if (
                    not all(math.isfinite(value) for value in values)
                    or min(opening, high, low, close) <= 0
                    or quote_volume < 0
                    or low > min(opening, close)
                    or high < max(opening, close)
                ):
                    raise PublicDataError(f"{symbol} K 线价格或成交额非法")
                row = {
                    "symbol": symbol,
                    "ts_ms": stamp,
                    "open": opening,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume_usd": quote_volume,
                }
                if stamp in found and found[stamp] != row:
                    raise PublicDataError(f"{symbol} 同时刻 K 线冲突")
                found[stamp] = row
            if oldest >= cursor:
                raise PublicDataError(f"{symbol} K 线分页未向过去推进")
            if oldest <= start_ms:
                break
            cursor = oldest
        else:
            raise PublicDataError(f"{symbol} K 线超过分页上限")
        return [found[stamp] for stamp in sorted(found)]

    def ticker(self, symbol: str, now_ms: int) -> dict:
        rows = self._get("/api/v5/market/ticker", {"instId": symbol})
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise PublicDataError(f"{symbol} 报价数量异常")
        row = rows[0]
        try:
            bid, ask, last = (float(row[name]) for name in ("bidPx", "askPx", "last"))
            stamp = int(row["ts"])
        except (KeyError, TypeError, ValueError) as exc:
            raise PublicDataError(f"{symbol} 报价字段非法") from exc
        if (
            not all(math.isfinite(value) and value > 0 for value in (bid, ask, last))
            or bid > ask
            or stamp > now_ms + 5_000
            or now_ms - stamp > 120_000
        ):
            raise PublicDataError(f"{symbol} 报价价格或时间非法")
        return {"symbol": symbol, "ts_ms": stamp, "bid": bid, "ask": ask, "last": last}

    def funding(self, symbol: str, start_ms: int, end_ms: int) -> list[dict]:
        if not symbol.endswith("-USDT-SWAP") or start_ms >= end_ms:
            raise ValueError("仅支持 USDT 永续和递增时间区间")
        cursor = end_ms
        found: dict[int, dict] = {}
        for _ in range(4):
            page = self._get(
                "/api/v5/public/funding-rate-history",
                {"instId": symbol, "after": str(cursor), "limit": "100"},
            )
            if not page:
                break
            oldest = cursor
            for raw in page:
                if not isinstance(raw, dict):
                    raise PublicDataError(f"{symbol} 资金费记录非法")
                try:
                    stamp = int(raw["fundingTime"])
                    rate = float(raw["realizedRate"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise PublicDataError(f"{symbol} 资金费字段非法") from exc
                oldest = min(oldest, stamp)
                if not math.isfinite(rate):
                    raise PublicDataError(f"{symbol} 资金费率不是有限数")
                if start_ms <= stamp < end_ms:
                    entry = {"symbol": symbol, "ts_ms": stamp, "rate": rate}
                    if stamp in found and found[stamp] != entry:
                        raise PublicDataError(f"{symbol} 同时刻资金费记录冲突")
                    found[stamp] = entry
            if oldest >= cursor:
                raise PublicDataError(f"{symbol} 资金费分页未向过去推进")
            if oldest <= start_ms:
                break
            cursor = oldest
        else:
            raise PublicDataError(f"{symbol} 资金费超过分页上限")
        return [found[stamp] for stamp in sorted(found)]
