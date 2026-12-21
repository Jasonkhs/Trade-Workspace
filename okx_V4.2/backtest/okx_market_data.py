"""Unauthenticated OKX V5 public market-data client.

This module only fetches and normalizes raw market data. It does not align
funding across instruments, does not resample or fill gaps, and never stores
API keys. Rate limiting, retry, pagination, and row-format checks are handled
here so downstream code receives clean, time-ordered frames.

Time-boundary convention
------------------------
start and end are inclusive and exclusive respectively: a returned candle or
funding record satisfies start <= ts < end, where ts is the candle open time
(history-candles) or funding settlement time (funding-rate-history) in
milliseconds. end defaults to now and start defaults to no lower bound.

Pagination convention
---------------------
Both endpoints return rows newest-first. The client walks backward from end
using the OKX after cursor (records earlier than the cursor timestamp) and
stops once a page is exhausted, the cursor stops advancing, or the requested
start boundary has been reached. Rows are deduplicated and returned in
ascending time order.

Candle semantics
----------------
Only completed candles are returned (confirm == "1"); the in-progress candle
(confirm == "0") is dropped. The volume column is OKX's vol field: contracts
for derivatives, base currency for spot. OHLC internal consistency is left to
downstream factor builders.

Funding semantics
-----------------
fundingTime, fundingRate, realizedRate and method are preserved as returned.
No settlement-interval assumption is made and no missing coverage period is
filled with zero; the frame contains exactly the records OKX reported.
"""

import datetime as _datetime
import math
import numbers
import random
import time
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

__all__ = [
    "OkxMarketDataClient",
    "OkxApiError",
    "OkxDataFormatError",
    "OHLCV_COLUMNS",
    "FUNDING_COLUMNS",
]

OHLCV_COLUMNS = ["ts", "open", "high", "low", "close", "volume"]
FUNDING_COLUMNS = ["fundingTime", "fundingRate", "realizedRate", "method"]

_MAX_CANDLE_LIMIT = 100
_MAX_FUNDING_LIMIT = 100


class OkxApiError(RuntimeError):
    """Raised when OKX returns a non-success code after retries are exhausted."""

    def __init__(self, code, message):
        self.code = str(code)
        super().__init__("OKX API error %s: %s" % (self.code, message))


class OkxDataFormatError(ValueError):
    """Raised when an OKX response does not match the documented row format."""


def _now_ms():
    return int(time.time() * 1000)


def _to_ms(value, name):
    """Convert a millisecond timestamp, datetime, or ISO-8601 string to ms."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("%s must not be a boolean" % name)
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        if float(value).is_integer():
            return int(value)
        raise ValueError("%s must be a whole number of milliseconds" % name)
    if isinstance(value, _datetime.datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("%s must not be empty" % name)
        try:
            numeric = float(text)
            if not math.isfinite(numeric) or not numeric.is_integer():
                raise ValueError
            return int(numeric)
        except ValueError:
            if text.replace(".", "", 1).isdigit():
                raise ValueError("%s must be a whole number of milliseconds" % name)
        try:
            dt = _datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                "%s must be a millisecond timestamp, datetime, or ISO-8601 string" % name
            ) from exc
    else:
        raise ValueError(
            "%s must be a millisecond timestamp, datetime, or ISO-8601 string" % name
        )
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_datetime.timezone.utc)
    else:
        dt = dt.astimezone(_datetime.timezone.utc)
    return int(dt.timestamp() * 1000)


def _parse_candle_row(row):
    """Validate one history-candles row and return (ts, o, h, l, c, vol, confirm)."""
    if not isinstance(row, (list, tuple)) or len(row) < 9:
        field_count = len(row) if isinstance(row, (list, tuple)) else type(row).__name__
        raise OkxDataFormatError(
            "history-candles row must contain 9 fields including confirm, got %s"
            % field_count
        )
    try:
        ts = int(row[0])
        o = float(row[1])
        h = float(row[2])
        low = float(row[3])
        c = float(row[4])
        vol = float(row[5])
    except (TypeError, ValueError) as exc:
        raise OkxDataFormatError("history-candles row contains a non-numeric field") from exc
    if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(low)
            and math.isfinite(c) and math.isfinite(vol)):
        raise OkxDataFormatError("history-candles row contains a non-finite value")
    confirm = str(row[8])
    if confirm not in {"0", "1"}:
        raise OkxDataFormatError("history-candles confirm must be '0' or '1'")
    return ts, o, h, low, c, vol, confirm


def _candle_record(row):
    """Return (ts, record_or_None); None marks an in-progress candle to skip."""
    ts, o, h, low, c, vol, confirm = _parse_candle_row(row)
    if confirm == "0":
        return ts, None
    return ts, (ts, o, h, low, c, vol)


def _parse_funding_row(item):
    """Validate one funding-rate-history record and return the preserved fields."""
    if not isinstance(item, dict):
        raise OkxDataFormatError("funding-rate-history row must be a JSON object")
    try:
        funding_time = int(item["fundingTime"])
    except (KeyError, TypeError, ValueError) as exc:
        raise OkxDataFormatError("funding-rate-history row missing or invalid fundingTime") from exc
    try:
        funding_rate = float(item["fundingRate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise OkxDataFormatError("funding-rate-history row missing or invalid fundingRate") from exc
    try:
        realized_rate = float(item["realizedRate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise OkxDataFormatError("funding-rate-history row missing or invalid realizedRate") from exc
    if not (math.isfinite(funding_rate) and math.isfinite(realized_rate)):
        raise OkxDataFormatError("funding-rate-history row contains a non-finite rate")
    method = item.get("method")
    method = str(method) if method is not None else ""
    return funding_time, funding_rate, realized_rate, method


def _funding_record(item):
    """Return (funding_time, record) for a funding-history record."""
    record = _parse_funding_row(item)
    return record[0], record


def _candles_frame(rows):
    if not rows:
        return pd.DataFrame({
            "ts": pd.Series(dtype="int64"),
            "open": pd.Series(dtype="float64"),
            "high": pd.Series(dtype="float64"),
            "low": pd.Series(dtype="float64"),
            "close": pd.Series(dtype="float64"),
            "volume": pd.Series(dtype="float64"),
        })
    frame = pd.DataFrame(rows, columns=OHLCV_COLUMNS)
    frame = frame.drop_duplicates()
    if frame["ts"].duplicated().any():
        raise OkxDataFormatError("conflicting candle records share a timestamp")
    frame = frame.sort_values("ts").reset_index(drop=True)
    frame["ts"] = frame["ts"].astype("int64")
    for col in ("open", "high", "low", "close", "volume"):
        frame[col] = frame[col].astype("float64")
    return frame


def _funding_frame(rows):
    if not rows:
        return pd.DataFrame({
            "fundingTime": pd.Series(dtype="int64"),
            "fundingRate": pd.Series(dtype="float64"),
            "realizedRate": pd.Series(dtype="float64"),
            "method": pd.Series(dtype="object"),
        })
    frame = pd.DataFrame(rows, columns=FUNDING_COLUMNS).drop_duplicates()
    if frame["fundingTime"].duplicated().any():
        raise OkxDataFormatError("conflicting funding records share a fundingTime")
    frame = frame.sort_values("fundingTime").reset_index(drop=True)
    frame["fundingTime"] = frame["fundingTime"].astype("int64")
    frame["fundingRate"] = frame["fundingRate"].astype("float64")
    frame["realizedRate"] = frame["realizedRate"].astype("float64")
    frame["method"] = frame["method"].astype("object")
    return frame


class OkxMarketDataClient:
    """Unauthenticated OKX V5 public market-data client with retry and pagination."""

    BASE_URL = "https://www.okx.com"
    HISTORY_CANDLES_PATH = "/api/v5/market/history-candles"
    FUNDING_RATE_HISTORY_PATH = "/api/v5/public/funding-rate-history"

    _TRANSIENT_HTTP_STATUS = {429, 500, 502, 503, 504}
    _TRANSIENT_API_CODES = {"50011", "50013", "50026"}

    def __init__(self, base_url=BASE_URL, timeout=20.0, max_retries=5,
                 retry_backoff=0.5, retry_backoff_max=15.0, request_delay=0.05,
                 max_pages=None, session=None):
        load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
        if not isinstance(base_url, str) or not base_url:
            raise ValueError("base_url must be a non-empty string")
        if isinstance(timeout, bool) or not isinstance(timeout, numbers.Real) or timeout <= 0:
            raise ValueError("timeout must be a positive number of seconds")
        if (isinstance(max_retries, bool) or not isinstance(max_retries, numbers.Integral)
                or max_retries < 0):
            raise ValueError("max_retries must be a non-negative integer")
        if retry_backoff < 0 or retry_backoff_max < retry_backoff:
            raise ValueError("invalid retry backoff bounds")
        if request_delay < 0:
            raise ValueError("request_delay must be non-negative")
        if max_pages is not None and (
            isinstance(max_pages, bool) or not isinstance(max_pages, numbers.Integral)
            or max_pages < 1
        ):
            raise ValueError("max_pages must be None or a positive integer")

        self._base_url = base_url.rstrip("/")
        self._timeout = float(timeout)
        self._max_retries = int(max_retries)
        self._retry_backoff = float(retry_backoff)
        self._retry_backoff_max = float(retry_backoff_max)
        self._request_delay = float(request_delay)
        self._max_pages = int(max_pages) if max_pages is not None else None
        self._session = session if session is not None else requests.Session()
        self._session.headers.update({
            "User-Agent": "okx-quant-v2-public/0.1",
            "Accept": "application/json",
        })
        self._last_request = 0.0

    def _throttle(self, path):
        endpoint_delay = 0.2 if path == self.FUNDING_RATE_HISTORY_PATH else 0.1
        delay = max(self._request_delay, endpoint_delay)
        if delay > 0:
            now = time.monotonic()
            wait = delay - (now - self._last_request)
            if wait > 0:
                time.sleep(wait)
        self._last_request = time.monotonic()

    def _backoff(self, attempt, resp=None):
        delay = self._retry_backoff * (2 ** attempt)
        retry_after_delay = None
        if resp is not None:
            retry_after = resp.headers.get("Retry-After")
            if retry_after:
                try:
                    retry_after_delay = max(delay, float(retry_after))
                except ValueError:
                    pass
        if retry_after_delay is not None:
            time.sleep(retry_after_delay)
            return
        delay = min(delay, self._retry_backoff_max)
        time.sleep(delay * (0.5 + random.random() * 0.5))

    def _request(self, path, params):
        url = self._base_url + path
        last_error = None
        for attempt in range(self._max_retries + 1):
            self._throttle(path)
            resp = None
            try:
                resp = self._session.get(url, params=params, timeout=self._timeout)
            except requests.RequestException as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    break
                self._backoff(attempt)
                continue

            if resp.status_code in self._TRANSIENT_HTTP_STATUS:
                last_error = OkxApiError(resp.status_code, "HTTP %d" % resp.status_code)
                if attempt >= self._max_retries:
                    break
                self._backoff(attempt, resp)
                continue

            if resp.status_code != 200:
                raise OkxApiError(resp.status_code, resp.text[:300])

            try:
                payload = resp.json()
            except ValueError as exc:
                raise OkxDataFormatError("OKX returned a non-JSON body") from exc

            if not isinstance(payload, dict):
                raise OkxDataFormatError("OKX response payload must be a JSON object")

            code = str(payload.get("code", ""))
            if code == "0":
                data = payload.get("data")
                if data is None:
                    return []
                if not isinstance(data, list):
                    raise OkxDataFormatError("OKX data field must be a list")
                return data

            message = str(payload.get("msg", ""))
            if code in self._TRANSIENT_API_CODES:
                last_error = OkxApiError(code, message)
                if attempt >= self._max_retries:
                    break
                self._backoff(attempt, resp)
                continue

            raise OkxApiError(code, message)

        raise OkxApiError(
            -1, "request failed after %d attempts: %s" % (self._max_retries + 1, last_error)
        )

    def _paginate(self, path, params_base, parse_record, start_ms, end_ms, limit):
        rows = []
        cursor = end_ms if end_ms is not None else _now_ms()
        pages = 0
        while True:
            if self._max_pages is not None and pages >= self._max_pages:
                raise OkxApiError(
                    "MAX_PAGES", "pagination stopped at max_pages before the requested range ended"
                )
            params = dict(params_base)
            params["after"] = str(cursor)
            params["limit"] = str(limit)
            data = self._request(path, params)
            pages += 1
            if not data:
                break
            page_min_ts = None
            for item in data:
                ts, record = parse_record(item)
                page_min_ts = ts if page_min_ts is None else min(page_min_ts, ts)
                if record is None:
                    continue
                if start_ms is not None and ts < start_ms:
                    continue
                if end_ms is not None and ts >= end_ms:
                    continue
                rows.append(record)
            if page_min_ts is None:
                break
            if start_ms is not None and page_min_ts <= start_ms:
                break
            if page_min_ts >= cursor:
                raise OkxDataFormatError(
                    "pagination cursor did not move to an older timestamp"
                )
            cursor = page_min_ts
        return rows

    def fetch_history_candles(self, inst_id, bar, start=None, end=None,
                              limit=_MAX_CANDLE_LIMIT):
        """Fetch completed OHLCV candles in [start, end) as an ascending frame."""
        if not isinstance(inst_id, str) or not inst_id:
            raise ValueError("inst_id must be a non-empty string")
        if not isinstance(bar, str) or not bar:
            raise ValueError("bar must be a non-empty string")
        limit = self._validate_limit(limit, _MAX_CANDLE_LIMIT, "limit")
        start_ms = _to_ms(start, "start")
        end_ms = _to_ms(end, "end")
        _validate_range(start_ms, end_ms)
        rows = self._paginate(
            self.HISTORY_CANDLES_PATH, {"instId": inst_id, "bar": bar},
            _candle_record, start_ms, end_ms, limit,
        )
        return _candles_frame(rows)

    def fetch_funding_rate_history(self, inst_id, start=None, end=None,
                                   limit=_MAX_FUNDING_LIMIT):
        """Fetch funding-rate history in [start, end) preserving OKX field semantics."""
        if not isinstance(inst_id, str) or not inst_id:
            raise ValueError("inst_id must be a non-empty string")
        limit = self._validate_limit(limit, _MAX_FUNDING_LIMIT, "limit")
        start_ms = _to_ms(start, "start")
        end_ms = _to_ms(end, "end")
        _validate_range(start_ms, end_ms)
        rows = self._paginate(
            self.FUNDING_RATE_HISTORY_PATH, {"instId": inst_id},
            _funding_record, start_ms, end_ms, limit,
        )
        return _funding_frame(rows)

    @staticmethod
    def _validate_limit(limit, maximum, name):
        if (isinstance(limit, bool) or not isinstance(limit, numbers.Integral)
                or limit < 1 or limit > maximum):
            raise ValueError("%s must be an integer in [1, %d]" % (name, maximum))
        return int(limit)


def _validate_range(start_ms, end_ms):
    if start_ms is not None and end_ms is not None and start_ms >= end_ms:
        raise ValueError("start must be strictly before end")
