"""固定切片的时点、修订、质量、风险与回放验收。"""

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from data_engine import DataEngine
from data_engine.analytics import get_features, get_market_snapshot, get_risk_snapshot


def time(hour, seconds=0):
    return (
        datetime.fromisoformat("2026-08-19T00:00:00Z")
        + timedelta(hours=hour, seconds=seconds)
    ).isoformat()


def event(kind, instrument="spot", available=None, **fields):
    return {
        "source_id": "test",
        "event_id": f"{kind}:{instrument}",
        "kind": kind,
        "instrument_id": instrument,
        "exchange": "TEST",
        "exchange_symbol": "BTCUSDT",
        "market_type": "spot" if instrument == "spot" else "perpetual",
        "received_at": available,
        "ingested_at": available,
        "validated_at": available,
        "available_at": available,
        "availability_basis": "observed" if available else "unknown",
        "revision_seq": 1,
        "data_version": "test-v1",
        **fields,
    }


def bar(
    hour=0,
    instrument="spot",
    *,
    close="100",
    revision=1,
    available=None,
    final=True,
    price_type="trade",
):
    return event(
        "bar",
        instrument,
        available or time(hour + 1, 2),
        event_id=f"{hour}:{revision}",
        revision_seq=revision,
        price_type=price_type,
        calendar_id="UTC",
        timeframe="1h",
        open_time=time(hour),
        close_time=time(hour + 1),
        is_final=final,
        open=close,
        high=close,
        low=close,
        close=close,
    )


def spec(version, start, end, available, **options):
    return event(
        "instrument_spec",
        "perp",
        available,
        event_id=f"spec-{version}",
        spec_version=version,
        version_seq=int(version),
        effective_from=start,
        effective_to=end,
        base_asset="BTC",
        quote_asset="USDT",
        settlement_asset="USDT",
        tick_size="0.1",
        lot_size="1",
        min_notional="10",
        contract_multiplier="0.01",
        min_qty="1",
        max_qty="100",
        status="trading",
        funding_interval_hours=8,
        margin_tiers=[],
        **options,
    )


class DataEngineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.engine = DataEngine(Path(self.temp.name) / "test.sqlite3")

    def bars(self, cutoff, **options):
        return self.engine.get_bars(
            ["spot", "perp"], "1h", time(0), time(2), cutoff, **options
        )

    def test_bar_identity_partial_and_late_revision(self):
        events = [
            bar(),
            bar(instrument="perp"),
            bar(instrument="perp", price_type="mark"),
            bar(revision=2, available=time(1, 3), final=False),
            bar(revision=3, available=time(1, 4), close="101"),
        ]
        self.assertEqual(self.engine.ingest(events), {"stored": 5})
        self.assertEqual(self.engine.ingest(events), {"duplicate": 5})
        self.assertEqual(self.bars(time(1, 1)), [])
        self.assertEqual([row["revision_seq"] for row in self.bars(time(1, 3))], [1, 1])
        self.assertEqual([row["revision_seq"] for row in self.bars(time(1, 4))], [1, 3])
        self.assertEqual(len(self.bars(time(1, 4), price_type="mark")), 1)

    def test_quality_quarantine_and_raw_conflict(self):
        original = bar()
        conflict = {**original, "open": "99"}
        invalid = {**bar(1), "high": "1"}
        self.assertEqual(
            self.engine.ingest([original, conflict, invalid, 42]),
            {"stored": 1, "rejected": 3},
        )
        self.assertEqual(self.engine.ingest([invalid]), {"rejected": 1})
        self.assertEqual(len(self.bars(time(2, 2))), 1)
        with self.engine.connection() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM raw_market_events").fetchone()[0], 2
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM data_quality_events").fetchone()[0],
                3,
            )

    def test_archive_evidence_and_end_normalization(self):
        unknown = {
            **bar(),
            "available_at": None,
            "received_at": None,
            "ingested_at": None,
            "validated_at": None,
            "availability_basis": "unknown",
        }
        estimated = {
            **unknown,
            "event_id": "archive-revision",
            "revision_seq": 2,
            "availability_basis": "estimated",
            "availability_model_version": "close-plus-2s",
            "available_at": time(1, 2),
            "close_time": time(1, -0.001),
            "end_convention": "inclusive_ms",
        }
        self.assertEqual(self.engine.ingest([unknown, estimated]), {"stored": 2})
        self.assertEqual(self.bars(time(1, 3)), [])
        (visible,) = self.bars(time(1, 3), bases=("estimated",))
        self.assertEqual(visible["availability_basis"], "estimated")
        self.assertTrue(visible["close_time"].startswith("2026-08-19T01:00:00"))

    def test_dual_time_rules_and_revocation(self):
        old = spec("1", time(0), time(12), time(0))
        new = spec("2", time(12), None, time(11, 56))
        revoke = event(
            "rule_revocation",
            "perp",
            time(12, 5),
            rule_kind="instrument_spec",
            rule_version="2",
            effective_from=time(12),
        )
        self.assertEqual(self.engine.ingest([old, new, revoke]), {"stored": 3})

        def rule(valid, known):
            return self.engine.get_instrument_specs(
                ["perp"], valid_at=valid, known_at=known
            )["perp"]

        self.assertEqual(rule(time(11, 59), time(11, 55))["value"]["spec_version"], "1")
        self.assertEqual(rule(time(12), time(11, 55))["status"], "RULE_UNKNOWN")
        self.assertEqual(rule(time(12), time(11, 56))["value"]["spec_version"], "2")
        self.assertEqual(rule(time(12), time(12, 5))["status"], "RULE_UNKNOWN")

    def test_snapshot_deadline_gap_and_frozen_manifest(self):
        self.engine.ingest([bar(), bar(instrument="perp", available=time(1, 4))])

        def snapshot(cutoff):
            return get_market_snapshot(
                self.engine,
                ["spot", "perp"],
                cutoff,
                required_fields=["last_price"],
                max_age_seconds={"last_price": 10},
                published_at=cutoff,
                publish_deadline=cutoff,
            )

        early = snapshot(time(1, 2))
        self.assertEqual(early["decision_status"], "NO_NEW_DECISION")
        self.assertEqual(early["blocking_reasons"][0]["instrument_id"], "perp")
        self.assertEqual(snapshot(time(1, 4))["decision_status"], "READY")
        self.engine.ingest([bar(revision=2, available=time(1, 5), close="101")])
        self.assertEqual(snapshot(time(1, 2)), early)
        self.assertEqual(self.engine.get_snapshot(early["snapshot_id"]), early)
        self.assertEqual(
            [
                row["revision_seq"]
                for row in self.engine.iter_market_events(time(1), time(2))
            ],
            [1, 1, 2],
        )

    def test_risk_common_returns_and_missing_features(self):
        events = []
        for product in ("spot", "perp"):
            for hour, close in enumerate(("100", "110", "110")):
                events.append(bar(hour, product, close=close))
        self.engine.ingest(events)
        kwargs = {"published_at": time(3, 3), "min_coverage": 1.0}
        risk = get_risk_snapshot(self.engine, ["spot", "perp"], 2, time(3, 2), **kwargs)
        same_risk = get_risk_snapshot(
            self.engine,
            ["perp", "spot"],
            2,
            time(3, 2),
            published_at=time(3, 3),
            min_coverage=1,
        )
        self.assertEqual(risk["snapshot_id"], same_risk["snapshot_id"])
        self.assertEqual(risk["instrument_ids"], ["perp", "spot"])
        self.assertEqual(risk["effective_sample_size"], 2)
        for row in risk["covariance"]:
            for cell in row:
                self.assertAlmostEqual(cell, 0.005)
        features = get_features(
            self.engine, ["perp"], "bar_1h", time(3, 2), published_at=time(3, 3)
        )
        values = features["features"][0]["values"]
        self.assertEqual(
            values, {"return_1h": 0.0, "ofi": None, "trade_imbalance": None}
        )
        gap = get_risk_snapshot(self.engine, ["spot", "perp"], 2, time(3, 1), **kwargs)
        self.assertEqual(gap["effective_sample_size"], 1)
        self.assertIsNone(gap["covariance"])
        self.assertEqual(
            risk["available_at"], time(3, 3).replace("+00:00", ".000000+00:00")
        )
        self.assertIsNone(
            self.engine.get_published_snapshot(risk["snapshot_id"], time(3, 2))
        )
        self.assertEqual(
            self.engine.get_published_snapshot(risk["snapshot_id"], time(3, 3)), risk
        )

    def test_stale_field_and_missed_deadline_are_reported(self):
        self.engine.ingest([bar()])
        result = get_market_snapshot(
            self.engine,
            ["spot"],
            time(1, 10),
            required_fields=["last_price"],
            max_age_seconds={"last_price": 5},
            published_at=time(1, 12),
            publish_deadline=time(1, 11),
        )
        self.assertEqual(result["decision_status"], "NO_NEW_DECISION")
        self.assertEqual(
            [item["reason"] for item in result["blocking_reasons"]],
            ["stale", "publish_deadline_exceeded"],
        )

    def test_fee_rules_are_scoped_to_account_tier(self):
        schedule = event(
            "fee_schedule",
            "perp",
            time(1),
            account_tier="demo",
            maker_rate="-0.0001",
            taker_rate="0.0003",
            fee_asset="USDT",
            effective_from=time(2),
            effective_to=time(3),
            schedule_version="s1",
            version_seq=1,
        )
        self.assertEqual(self.engine.ingest([schedule]), {"stored": 1})
        valid = self.engine.get_fee_schedules(
            ["perp"], "demo", known_at=time(1), valid_at=time(2)
        )
        other_tier = self.engine.get_fee_schedules(
            ["perp"], "vip", known_at=time(1), valid_at=time(2)
        )
        expired = self.engine.get_fee_schedules(
            ["perp"], "demo", known_at=time(1), valid_at=time(3)
        )
        self.assertEqual(valid["perp"]["value"]["maker_rate"], "-0.0001")
        self.assertEqual(other_tier["perp"]["status"], "RULE_UNKNOWN")
        self.assertEqual(expired["perp"]["status"], "RULE_UNKNOWN")

    def test_funding_observations_are_separate_from_settlements(self):
        observation = event(
            "funding_observation",
            "perp",
            time(7),
            event_time=time(7),
            funding_time=time(8),
            funding_rate="0.0001",
        )
        settlement = event(
            "funding_settlement",
            "perp",
            time(8, 1),
            funding_time=time(8),
            settlement_id="8h",
            funding_rate="0.0002",
            mark_price_at_settlement="100",
            funding_interval_hours=8,
            version="1",
        )
        self.assertEqual(self.engine.ingest([observation, settlement]), {"stored": 2})
        self.assertEqual(
            self.engine.get_funding_history(["perp"], time(0), time(9), time(8)), []
        )
        (visible,) = self.engine.get_funding_history(
            ["perp"], time(0), time(9), time(8), settled=False
        )
        self.assertEqual(visible["funding_rate"], "0.0001")
        (visible,) = self.engine.get_funding_history(
            ["perp"], time(0), time(9), time(8, 1)
        )
        self.assertEqual(visible["funding_rate"], "0.0002")
