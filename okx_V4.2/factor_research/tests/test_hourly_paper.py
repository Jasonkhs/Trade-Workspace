"""小时级因子与纸面账本的因果、记账和行情边界。"""

from __future__ import annotations

import json
import time

import pandas as pd
import pytest

from data.okx_hourly import HOUR_MS, OkxHourlyFeed, PublicDataError
from factors.hourly import cross_sectional_scores, raw_factors
from hourly_paper import PaperRun

SYMBOLS = [f"{base}-USDT-SWAP" for base in ("BTC", "ETH", "SOL", "XRP", "DOGE")]


def market_fixture(now_ms: int):
    last_open = (now_ms // HOUR_MS - 1) * HOUR_MS
    candles = []
    funding = []
    for index, symbol in enumerate(SYMBOLS):
        for offset in range(721):
            stamp = last_open - (720 - offset) * HOUR_MS
            close = (100 + 20 * index) * (1 + 0.00002 * (index + 1) * offset)
            candles.append(
                {
                    "symbol": symbol,
                    "ts_ms": stamp,
                    "open": close * 0.999,
                    "high": close * 1.001,
                    "low": close * 0.998,
                    "close": close,
                    "volume_usd": 1_000_000 * (index + 1) * (1 + offset / 1000),
                }
            )
        for event in range(21):
            funding.append(
                {
                    "symbol": symbol,
                    "ts_ms": last_open + HOUR_MS - (20 - event) * 8 * HOUR_MS,
                    "rate": 0.00001 * (index + 1),
                }
            )
    quotes = {}
    for index, symbol in enumerate(SYMBOLS):
        close = (100 + 20 * index) * (1 + 0.00002 * (index + 1) * 720)
        quotes[symbol] = {
            "symbol": symbol,
            "ts_ms": now_ms,
            "bid": close * 0.9999,
            "ask": close * 1.0001,
            "last": close,
        }
    return candles, funding, quotes


def test_hourly_factors_use_only_completed_past():
    now_ms = int(time.time() * 1000)
    candles, funding, _ = market_fixture(now_ms)
    signal_end = (now_ms // HOUR_MS) * HOUR_MS
    frames = {
        symbol: pd.DataFrame(row for row in candles if row["symbol"] == symbol)
        for symbol in SYMBOLS
    }
    funds = {
        symbol: pd.DataFrame(row for row in funding if row["symbol"] == symbol)
        for symbol in SYMBOLS
    }
    before = cross_sectional_scores(frames, funds, signal_end)
    frames[SYMBOLS[0]].loc[len(frames[SYMBOLS[0]])] = {
        **candles[0],
        "ts_ms": signal_end,
        "close": 999999,
    }
    after = cross_sectional_scores(frames, funds, signal_end)
    pd.testing.assert_frame_equal(before, after)
    assert set(before.columns) == {
        "momentum_30d",
        "reversal_3d",
        "max_30d",
        "amihud_illiq_30d",
        "funding_rate_7d",
        "score",
    }
    with pytest.raises(ValueError, match="不足"):
        raw_factors(frames[SYMBOLS[0]].tail(10), funds[SYMBOLS[0]], signal_end)


def test_paper_ledger_reconciles_cash_positions_fees_and_funding(tmp_path):
    run = PaperRun(tmp_path / "run", SYMBOLS, 10_000.0)
    now_ms = max(int(time.time() * 1000), run.state["started_ms"] + 1)
    candles, funding, quotes = market_fixture(now_ms)
    run.store_market(candles, funding)
    summary = run.cycle(now_ms, quotes)
    assert summary["paper_fills"] == 2
    assert summary["fees_usd"] > 0
    assert sum(value > 0 for value in summary["positions_base_units"].values()) == 1
    assert sum(value < 0 for value in summary["positions_base_units"].values()) == 1
    mark_value = sum(
        quantity * (quotes[symbol]["bid"] + quotes[symbol]["ask"]) / 2
        for symbol, quantity in summary["positions_base_units"].items()
    )
    assert summary["equity_usd"] == pytest.approx(summary["cash_usd"] + mark_value)
    assert summary["profit_usd"] == pytest.approx(summary["equity_usd"] - 10_000)
    assert run.cycle(now_ms + 1, quotes)["paper_fills"] == 2

    held_symbol = next(
        symbol for symbol, quantity in run.state["positions"].items() if quantity != 0
    )
    event_ms = now_ms + 2
    run.store_market([], [{"symbol": held_symbol, "ts_ms": event_ms, "rate": 0.001}])
    run.cycle(now_ms + 3, quotes)
    assert run.state["funding_usd"] == pytest.approx(
        -run.state["positions"][held_symbol]
        * (quotes[held_symbol]["bid"] + quotes[held_symbol]["ask"])
        / 2
        * 0.001
    )
    assert (
        run.database.execute(
            "SELECT COUNT(*) FROM events WHERE kind='funding'"
        ).fetchone()[0]
        == 1
    )
    assert run.cycle(now_ms + 4, quotes)["funding_usd"] == run.state["funding_usd"]
    assert (run.run_dir / "events.csv").exists()
    assert (
        json.loads((run.run_dir / "status.json").read_text(encoding="utf-8"))["mode"]
        == "local_paper_only"
    )


def test_quote_and_candle_format_fail_closed(monkeypatch):
    feed = OkxHourlyFeed()
    now_ms = int(time.time() * 1000)
    monkeypatch.setattr(
        feed,
        "_get",
        lambda _path, _params: [
            {"bidPx": "10", "askPx": "11", "last": "10.5", "ts": str(now_ms - 121_000)}
        ],
    )
    with pytest.raises(PublicDataError, match="报价"):
        feed.ticker(SYMBOLS[0], now_ms)
    monkeypatch.setattr(feed, "_get", lambda _path, _params: [[str(now_ms), "1"]])
    with pytest.raises(PublicDataError, match="字段不足"):
        feed.candles(SYMBOLS[0], now_ms - HOUR_MS, now_ms + 1)
