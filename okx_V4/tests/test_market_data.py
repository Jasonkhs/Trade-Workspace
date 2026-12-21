import pandas as pd
import pytest
import hashlib
import json
import os
from pathlib import Path

from backtest.okx_market_data import (
    OkxDataFormatError,
    OkxMarketDataClient,
    _candles_frame,
    _to_ms,
)
from backtest.data_loader import load_ohlcv_csv


class _Response:
    status_code = 200
    headers = {}
    text = ""

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class _Session:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []
        self.headers = {}

    def get(self, url, params, timeout):
        self.calls.append((url, dict(params), timeout))
        return _Response(self.payloads.pop(0))


def _candle(ts, close, confirm="1"):
    return [str(ts), str(close), str(close + 1), str(close - 1), str(close),
            "10", "1", "10", confirm]


def test_history_candle_pagination_filters_unfinished_and_sorts_old_to_new():
    session = _Session([
        {"code": "0", "data": [_candle(7_200_000, 12), _candle(3_600_000, 11)]},
        {"code": "0", "data": [_candle(0, 10)]},
    ])
    client = OkxMarketDataClient(session=session, request_delay=0, max_retries=0)
    frame = client.fetch_history_candles(
        "BTC-USDT-SWAP", "1H", start=0, end=10_800_000, limit=2,
    )
    assert frame.ts.tolist() == [0, 3_600_000, 7_200_000]
    assert session.calls[0][1]["after"] == "10800000"
    assert session.calls[1][1]["after"] == "3600000"


def test_exact_duplicate_candles_are_removed_but_conflicts_fail():
    candle = (0, 10.0, 11.0, 9.0, 10.5, 1.0)
    assert len(_candles_frame([candle, candle])) == 1
    with pytest.raises(OkxDataFormatError, match="conflicting"):
        _candles_frame([candle, (0, 10.0, 11.0, 9.0, 10.6, 1.0)])


def test_history_candle_requires_confirm_field_and_api_limit_is_100():
    session = _Session([{"code": "0", "data": [["0", "10", "11", "9", "10", "1"]]}])
    client = OkxMarketDataClient(session=session, request_delay=0, max_retries=0)
    with pytest.raises(OkxDataFormatError, match="9 fields"):
        client.fetch_history_candles("BTC-USDT-SWAP", "1H", limit=1)
    with pytest.raises(ValueError, match=r"\[1, 100\]"):
        client.fetch_history_candles("BTC-USDT-SWAP", "1H", limit=101)


def test_funding_records_keep_realized_rate_and_settlement_method():
    session = _Session([{
        "code": "0",
        "data": [{
            "fundingTime": "7200000", "fundingRate": "0.001",
            "realizedRate": "0.0008", "method": "current_period",
        }],
    }, {"code": "0", "data": []}])
    client = OkxMarketDataClient(session=session, request_delay=0, max_retries=0)
    frame = client.fetch_funding_rate_history(
        "BTC-USDT-SWAP", start=0, end=10_000_000, limit=2,
    )
    assert frame.iloc[0].to_dict() == {
        "fundingTime": 7_200_000,
        "fundingRate": 0.001,
        "realizedRate": 0.0008,
        "method": "current_period",
    }


def test_short_page_does_not_stop_range_pagination_early():
    session = _Session([
        {"code": "0", "data": [_candle(7_200_000, 12)]},
        {"code": "0", "data": [_candle(3_600_000, 11)]},
        {"code": "0", "data": [_candle(0, 10)]},
    ])
    client = OkxMarketDataClient(session=session, request_delay=0, max_retries=0)
    frame = client.fetch_history_candles(
        "BTC-USDT-SWAP", "1H", start=0, end=10_800_000, limit=2,
    )
    assert frame.ts.tolist() == [0, 3_600_000, 7_200_000]
    assert len(session.calls) == 3


def test_pagination_rejects_a_cursor_that_does_not_advance():
    session = _Session([{"code": "0", "data": [_candle(10_800_000, 12)]}])
    client = OkxMarketDataClient(session=session, request_delay=0, max_retries=0)
    with pytest.raises(OkxDataFormatError, match="cursor did not move"):
        client.fetch_history_candles(
            "BTC-USDT-SWAP", "1H", start=0, end=10_800_000, limit=1,
        )


def test_timestamp_parser_rejects_fractional_milliseconds():
    assert _to_ms("2024-01-01T00:00:00Z", "start") == 1_704_067_200_000
    with pytest.raises(ValueError, match="whole number of milliseconds"):
        _to_ms("1704067200000.5", "start")


class _DownloadClient:
    def __init__(self, shift=0):
        self.shift = shift

    def fetch_history_candles(self, inst_id, bar, start, end):
        base = ((start + 3_600_000 - 1) // 3_600_000) * 3_600_000 + self.shift
        timestamps = [base + hour * 3_600_000 for hour in range(4)]
        prices = [100 + hour for hour in range(4)]
        return pd.DataFrame({
            "ts": timestamps, "open": prices, "high": [p + 1 for p in prices],
            "low": [p - 1 for p in prices], "close": [p + .5 for p in prices],
            "volume": [1] * 4,
        })


def _download_config(tmp_path):
    config = tmp_path / "settings.yaml"
    config.write_text(
        "universe:\n  instruments: [BTC-USDT-SWAP]\n  bar: 1H\n",
        encoding="utf-8",
    )
    return config


def test_downloader_validates_window_edges_and_writes_hash_manifest(tmp_path):
    from backtest.fetch_market_data import fetch_and_align

    output = tmp_path / "data"
    output.mkdir()
    (output / "old.csv").write_text("stale", encoding="utf-8")
    (output / "metadata_1H.json").write_text(json.dumps({
        "artifacts": [{"file": "old.csv"}],
    }), encoding="utf-8")
    metadata = fetch_and_align(
        _download_config(tmp_path), output,
        start="2024-01-01T00:00:00Z", end="2024-01-01T04:00:00Z",
        client=_DownloadClient(),
    )
    assert not (output / "old.csv").exists()
    assert metadata["aligned_timestamps"] == 4
    assert metadata["prepared_timestamps"] == 3
    prepared = pd.read_csv(output / "prepared_1H.csv")
    assert len(prepared) == 3
    assert not prepared.isna().any().any()
    assert prepared.open.iloc[0] == 101
    single = pd.read_csv(output / "prepared_BTC-USDT-SWAP_1H.csv")
    assert single.ts.tolist() == prepared.ts.tolist()
    assert "instId" not in single.columns
    loaded = load_ohlcv_csv(output / "prepared_BTC-USDT-SWAP_1H.csv",
                            expected_interval_ms=3_600_000, require_contiguous=True)
    assert loaded.ts.tolist() == single.ts.tolist()
    for artifact in metadata["artifacts"]:
        path = output / artifact["file"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == artifact["sha256"]
        assert len(pd.read_csv(path)) == artifact["rows"]


def test_downloader_rejects_missing_window_head_without_writing_partial_artifacts(tmp_path):
    from backtest.fetch_market_data import fetch_and_align

    output = tmp_path / "data"
    with pytest.raises(ValueError, match="requested range may be truncated"):
        fetch_and_align(
            _download_config(tmp_path), output,
            start="2024-01-01T00:00:00Z", end="2024-01-01T04:00:00Z",
            client=_DownloadClient(shift=3_600_000),
        )
    assert list(output.iterdir()) == []


def test_artifact_commit_rolls_back_all_files_when_replace_fails(tmp_path, monkeypatch):
    import backtest.fetch_market_data as downloader

    old_a, old_b = tmp_path / "a.csv", tmp_path / "b.csv"
    old_a.write_text("old-a", encoding="utf-8")
    old_b.write_text("old-b", encoding="utf-8")
    staged_a, staged_b = tmp_path / "stage-a", tmp_path / "stage-b"
    staged_a.write_text("new-a", encoding="utf-8")
    staged_b.write_text("new-b", encoding="utf-8")
    metadata = tmp_path / "metadata.json"
    original_replace = os.replace

    def failing_replace(source, destination):
        if Path(destination) == old_b and Path(source) == staged_b:
            raise OSError("simulated replace failure")
        return original_replace(source, destination)

    monkeypatch.setattr(downloader.os, "replace", failing_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        downloader._commit_staged_files(
            [(staged_a, old_a), (staged_b, old_b)], metadata,
            {"artifacts": []},
        )
    assert old_a.read_text(encoding="utf-8") == "old-a"
    assert old_b.read_text(encoding="utf-8") == "old-b"
    assert not metadata.exists()
