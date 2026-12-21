"""Separate V4.1 regression for the five-factor hourly archive clock."""

from datetime import datetime
import sqlite3

import pandas as pd
import pytest

import hourly_replay
from data.okx_hourly import HOUR_MS


def test_archive_executes_after_modeled_arrival(tmp_path, monkeypatch):
    src = tmp_path / "archive.sqlite3"
    dest = tmp_path / "result"
    symbols = list("ABCDE")
    with sqlite3.connect(src) as db:
        db.executescript(
            "CREATE TABLE candles (symbol TEXT, ts_ms INTEGER, open REAL, close REAL);"
            "CREATE TABLE funding_history (symbol TEXT, ts_ms INTEGER, rate REAL);"
        )
        for sym in symbols:
            db.executemany("INSERT INTO candles VALUES (?,?,?,?)",
                           [(sym,n*HOUR_MS,100.,100.) for n in range(726)])
            db.execute("INSERT INTO funding_history VALUES (?,?,?)", (sym,724*HOUR_MS,0.001))
    seen = []
    def score(candles, funding, signal_end):
        seen.append((int(candles["A"].ts_ms.max()), signal_end, len(funding["A"])))
        return pd.DataFrame(index=symbols)
    monkeypatch.setattr(hourly_replay, "cross_sectional_scores", score)
    report = hourly_replay.replay(src, dest, 2, funding_delay_ms=2000)
    assert report["availability_basis"] == "estimated"
    fills = pd.read_csv(dest / "trades.csv")
    for row in fills.itertuples():
        parse = datetime.fromisoformat
        assert parse(row.signal_end) < parse(row.decision_at) < parse(row.order_arrival_at) <= parse(row.simulated_fill_at)
    assert all(t + HOUR_MS == end for t, end, _ in seen)
    assert seen[-1][-1] == 0  # exactly at signal close but not yet published
    with pytest.raises(ValueError, match="为空"):
        hourly_replay.replay(src, dest, 2)


def test_missing_archive_is_never_created(tmp_path):
    src = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        hourly_replay.replay(src, tmp_path / "result")
    assert not src.exists()
