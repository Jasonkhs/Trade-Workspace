from datetime import UTC, datetime, timedelta

import pytest

from execution.demo_live_data import LiveMarketData


NOW = datetime(2026, 12, 12, 9, 5, tzinfo=UTC)
LAST_HOUR = NOW.replace(hour=8, minute=0)
INSTRUMENT = "BTC-USDT-SWAP"
CANONICAL_ID = "OKX:perpetual:BTC-USDT-SWAP"


def _candle(opening, *, close="102", status="1"):
    return [
        str(int(opening.timestamp() * 1000)),
        "100",
        "110",
        "95",
        close,
        "500",
        "5",
        "500",
        status,
    ]


class FakeMarket:
    def __init__(self, rows):
        self.rows = rows

    def candles(self, instrument, *, bar, limit):
        assert instrument in (INSTRUMENT, "BTC-USDT")
        assert (bar, limit) == ("1H", 200)
        return self.rows


def _visible(feed, as_of, canonical_id=CANONICAL_ID):
    return feed.engine.get_bars(
        [canonical_id], "1h", LAST_HOUR, LAST_HOUR + timedelta(hours=1), as_of
    )


def test_market_poll_writes_only_final_and_uses_real_poll_time(tmp_path):
    confirmed = _candle(LAST_HOUR)
    unconfirmed = _candle(LAST_HOUR + timedelta(hours=1), status="0", close="107")
    feed = LiveMarketData(tmp_path / "live.db", clock=lambda: NOW)
    assert feed.candles(FakeMarket([unconfirmed, confirmed]), INSTRUMENT) == [confirmed]
    assert feed.latest_intrabar(INSTRUMENT)["last"] == "107"
    assert _visible(feed, NOW - timedelta(microseconds=1)) == []
    stored = _visible(feed, NOW)[0]
    assert stored["availability_basis"] == "observed"
    assert datetime.fromisoformat(stored["received_at"]) == NOW
    assert stored["volume_base"] == "5"
    assert stored["volume_quote"] == "500"
    assert stored["source_row"]["volume_contracts"] == "500"


def test_market_retry_and_revisions_keep_their_original_visibility(tmp_path):
    now = NOW
    feed = LiveMarketData(tmp_path / "live.db", clock=lambda: now)
    initial = _candle(LAST_HOUR)
    assert feed.candles(FakeMarket([initial]), INSTRUMENT) == [initial]
    now += timedelta(minutes=5)
    assert feed.candles(FakeMarket([initial]), INSTRUMENT) == [initial]
    assert _visible(feed, now)[0]["revision_seq"] == 1
    assert datetime.fromisoformat(_visible(feed, now)[0]["available_at"]) == NOW
    corrected = _candle(LAST_HOUR, close="103")
    assert feed.candles(FakeMarket([corrected]), INSTRUMENT) == [corrected]
    assert _visible(feed, now)[0]["revision_seq"] == 2
    assert _visible(feed, NOW)[0]["close"] == "102"
    assert feed.candles(FakeMarket([]), INSTRUMENT) == []
    assert feed.latest_intrabar(INSTRUMENT) is None


def test_market_rejects_conflicting_response_before_ingestion(tmp_path):
    feed = LiveMarketData(tmp_path / "live.db", clock=lambda: NOW)
    with pytest.raises(ValueError, match="冲突"):
        feed.candles(
            FakeMarket([_candle(LAST_HOUR), _candle(LAST_HOUR, close="104")]),
            INSTRUMENT,
        )
    assert _visible(feed, NOW) == []


def test_spot_volume_is_base_amount_and_has_distinct_identity(tmp_path):
    feed = LiveMarketData(tmp_path / "live.db", clock=lambda: NOW)
    spot_row = _candle(LAST_HOUR)
    assert feed.candles(FakeMarket([spot_row]), "BTC-USDT") == [spot_row]
    assert _visible(feed, NOW) == []
    spot = _visible(feed, NOW, "OKX:spot:BTC-USDT")[0]
    assert spot["volume_base"] == "500"
    assert "volume_contracts" not in spot["source_row"]
