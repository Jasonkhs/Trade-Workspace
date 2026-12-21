"""校验 SQLite 与 CSV 在同一离线场景中使用相同的决策输入。"""

import csv
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from v41.cli import BUNDLED
from v41.data import BarBook
from v41.engine import _fixtures
from v41.pme.contracts import load_scenario
from v41.sqlite_bars import read_data_engine_bars
from v41.sqlite_funding import read_data_engine_funding

ROOT = Path(__file__).resolve().parents[1]


def row_for(bar, *, quality="valid"):
    market_type = "perpetual" if bar.inst_id.endswith("-SWAP") else "spot"
    instrument_id = f"OKX:{market_type}:{bar.inst_id}"
    return {
        "schema_version": "1.0",
        "kind": "bar",
        "exchange": "OKX",
        "exchange_symbol": bar.inst_id,
        "market_type": market_type,
        "instrument_id": instrument_id,
        "price_type": bar.price_type,
        "calendar_id": bar.calendar_id,
        "timeframe": "1h",
        "open_time": bar.open_at.isoformat(timespec="microseconds"),
        "close_time": bar.close_at.isoformat(timespec="microseconds"),
        "available_at": bar.available_at.isoformat(timespec="microseconds"),
        "availability_basis": bar.availability_basis,
        "revision_seq": bar.revision_seq,
        "is_final": bar.is_final,
        "quality_status": quality,
        "source_id": bar.source_id,
        "source_row": {"volume_contracts": str(bar.volume)},
        "volume_base": str(bar.volume) if market_type == "spot" else None,
        **{
            field: str(getattr(bar, field))
            for field in ("open", "high", "low", "close")
        },
    }


def write_db(path, records):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            """CREATE TABLE published_versions (
                kind TEXT, instrument_id TEXT, event_time TEXT, available_at TEXT,
                availability_basis TEXT, revision_seq INTEGER, eligible INTEGER, payload TEXT
            )"""
        )
        connection.executemany(
            "INSERT INTO published_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    row["kind"],
                    row["instrument_id"],
                    row["open_time"],
                    row["available_at"],
                    row["availability_basis"],
                    row["revision_seq"],
                    row["is_final"] and row["quality_status"] == "valid",
                    json.dumps(row),
                )
                for row in records
            ],
        )


def write_csv(path, bars):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            [
                "inst_id",
                "open_at",
                "available_at",
                "availability_basis",
                "revision_seq",
                "is_final",
                "source_id",
                "open",
                "high",
                "low",
                "close",
                "volume",
            ]
        )
        for bar in bars:
            writer.writerow(
                [
                    bar.inst_id,
                    bar.open_at.isoformat().replace("+00:00", "Z"),
                    bar.available_at.isoformat().replace("+00:00", "Z"),
                    bar.availability_basis,
                    bar.revision_seq,
                    int(bar.is_final),
                    bar.source_id,
                    bar.open,
                    bar.high,
                    bar.low,
                    bar.close,
                    bar.volume,
                ]
            )


def test_sqlite_preserves_revisions_and_evidence_policy(tmp_path):
    spot, perp, *_ = _fixtures(load_scenario(BUNDLED / "scenario.json"))
    late = replace(
        spot, revision_seq=2, available_at=spot.available_at + timedelta(seconds=5)
    )
    partial = replace(spot, revision_seq=3, is_final=False)
    invalid = replace(spot, revision_seq=4)
    mark = replace(spot, price_type="mark")
    estimated = replace(perp, availability_basis="estimated")
    database = tmp_path / "行情 #1.sqlite3"
    archive = row_for(replace(estimated, source_id="okx_workspace_archive"))
    archive["source_row"] = {"volume": "23.5", "confirm": "1", "instId": perp.inst_id}
    write_db(
        database,
        [
            *(row_for(bar) for bar in (spot, late, partial, mark)),
            row_for(invalid, quality="invalid"),
            archive,
        ],
    )
    decision_times = [spot.available_at, late.available_at]
    observed = read_data_engine_bars(
        database, decision_times, lookback_hours=1, allow_estimated=False
    )
    assert observed == [spot, late]
    experiment = read_data_engine_bars(
        database, decision_times, lookback_hours=1, allow_estimated=True
    )
    book = BarBook(experiment)
    assert book.select(spot.inst_id, spot.open_at, spot.available_at) == spot
    assert book.select(spot.inst_id, spot.open_at, late.available_at) == late
    assert book.select(perp.inst_id, perp.open_at, perp.available_at) is None
    derived = book.select(
        perp.inst_id, perp.open_at, perp.available_at, allow_estimated=True
    )
    assert str(derived.volume) == "23.5"


@pytest.mark.parametrize(
    "fixture,expected_fills", [("scenario.json", 6), ("rejected-pending.json", 0)]
)
def test_sqlite_and_csv_produce_identical_replay(tmp_path, fixture, expected_fills):
    scenario = load_scenario(BUNDLED / fixture)
    bars = _fixtures(scenario)
    external = json.loads((BUNDLED / fixture).read_text(encoding="utf-8"))
    external["config"]["venue"] = "okx"
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(external), encoding="utf-8")
    database = tmp_path / "input.sqlite3"
    csv_path = tmp_path / "input.csv"
    write_db(database, [row_for(bar) for bar in bars])
    write_csv(csv_path, bars)
    original_bytes = database.read_bytes()
    reports = []
    for option, path in [("--bars", csv_path), ("--data-engine-db", database)]:
        output = tmp_path / f"{option[2:]}.json"
        command = [
            sys.executable,
            "-B",
            "run.py",
            "replay-v41",
            "--scenario",
            str(scenario_path),
            option,
            str(path),
            "--output",
            str(output),
        ]
        result = subprocess.run(command, cwd=ROOT, capture_output=True, check=False)
        assert result.returncode == 0, result.stderr
        reports.append(json.loads(output.read_text(encoding="utf-8")))
    assert reports[0] == reports[1]
    assert database.read_bytes() == original_bytes
    assert (
        sum(
            event.get("event_id", "").startswith("fill:")
            for event in reports[0]["pme_result"]["events"]
        )
        == expected_fills
    )


def test_invalid_archive_confirmation_is_refused(tmp_path):
    perp = _fixtures(load_scenario(BUNDLED / "scenario.json"))[1]
    row = row_for(replace(perp, source_id="okx_workspace_archive"))
    row["source_row"] = {"volume": "12", "confirm": "0"}
    database = tmp_path / "input.sqlite3"
    write_db(database, [row])
    with pytest.raises(ValueError, match="收盘确认"):
        read_data_engine_bars(
            database, [perp.available_at], lookback_hours=1, allow_estimated=False
        )


def funding_row(event, **changes):
    at = event.effective_at.isoformat(timespec="microseconds")
    return {
        "schema_version": "1.0",
        "kind": "funding_settlement",
        "instrument_id": "OKX:perpetual:BTC-USDT-SWAP",
        "exchange": "OKX",
        "exchange_symbol": "BTC-USDT-SWAP",
        "market_type": "perpetual",
        "quality_status": "valid",
        "is_final": True,
        "open_time": at,
        "funding_time": at,
        "available_at": event.booked_at.isoformat(timespec="microseconds"),
        "availability_basis": "observed",
        "revision_seq": 1,
        "settlement_id": "funding-1",
        "mark_price_at_settlement": str(event.mark),
        "funding_rate": str(event.rate),
        **changes,
    }


def test_sqlite_funding_replays_same_cash_flow(tmp_path):
    fixture = BUNDLED / "scenario.json"
    scenario = load_scenario(fixture)
    settlement = scenario.funding_events[0]
    delayed = replace(settlement, booked_at=settlement.booked_at + timedelta(seconds=1))
    database = tmp_path / "inputs.sqlite3"
    write_db(
        database,
        [
            *(row_for(bar) for bar in _fixtures(scenario)),
            funding_row(delayed),
            funding_row(delayed, kind="funding_observation", funding_rate="99"),
            funding_row(delayed, revision_seq=2),
        ],
    )
    original = database.read_bytes()
    raw_scenario = json.loads(fixture.read_text(encoding="utf-8"))
    raw_scenario["config"]["venue"] = "okx"
    event_id = "data-engine-funding:OKX:perpetual:BTC-USDT-SWAP:2026-01-01T10:30:00+00:00:funding-1"
    raw_scenario["funding_events"][0]["event_id"] = event_id
    raw_scenario["funding_events"][0]["booked_at"] = (
        delayed.booked_at.isoformat().replace("+00:00", "Z")
    )
    reports = []
    for from_sqlite in (False, True):
        if from_sqlite:
            raw_scenario["funding_events"] = []
        path = tmp_path / f"scenario-{from_sqlite}.json"
        path.write_text(json.dumps(raw_scenario), encoding="utf-8")
        output = tmp_path / f"report-{from_sqlite}.json"
        command = [
            sys.executable,
            "-B",
            "run.py",
            "replay-v41",
            "--scenario",
            str(path),
            "--data-engine-db",
            str(database),
            "--output",
            str(output),
        ]
        if from_sqlite:
            command.extend(["--sqlite-funding-through", "2026-01-01T11:01:00Z"])
        result = subprocess.run(command, cwd=ROOT, capture_output=True, check=False)
        assert result.returncode == 0, result.stderr
        reports.append(json.loads(output.read_text(encoding="utf-8")))
    assert database.read_bytes() == original
    assert reports[1].pop("sqlite_funding") == {
        "published_through": "2026-01-01T11:01:00Z",
        "events_loaded": 1,
    }
    for report in reports:
        result = report["pme_result"]
        assert result["total_funding"] == "-1"
        (event,) = [
            event
            for event in result["events"]
            if "rate" in event and "booked_at" in event
        ]
        assert event["effective_at"] == "2026-01-01T10:30:00Z"
        assert event["booked_at"] == "2026-01-01T10:30:01Z"
        assert event["event_id"] == event_id
    assert reports[0] == reports[1]


def test_funding_revisions_and_evidence_respect_publication_cutoff(tmp_path):
    scenario = load_scenario(BUNDLED / "scenario.json")
    settlement = scenario.funding_events[0]
    later = settlement.booked_at + timedelta(seconds=1)
    database = tmp_path / "funding.sqlite3"
    write_db(
        database,
        [
            funding_row(settlement, availability_basis="estimated"),
            funding_row(
                settlement,
                availability_basis="estimated",
                revision_seq=2,
                available_at=later.isoformat(timespec="microseconds"),
                funding_rate="0.002",
            ),
        ],
    )
    assert (
        read_data_engine_funding(
            database, scenario.initial_account, later, allow_estimated=False
        )
        == ()
    )
    (event,) = read_data_engine_funding(
        database,
        scenario.initial_account,
        settlement.booked_at,
        allow_estimated=True,
    )
    assert event.rate == settlement.rate
    with pytest.raises(ValueError, match="冲突修订"):
        read_data_engine_funding(
            database, scenario.initial_account, later, allow_estimated=True
        )
