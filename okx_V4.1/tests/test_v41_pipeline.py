from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

import pytest

from v41.cli import BUNDLED
from v41.data import BarBook, HOUR, read_canonical, read_confirmed_v4_archive, utc
from v41.engine import _fixtures, known_rule, run_v41
from v41.pme.contracts import Product, load_scenario


def accepted():
    return load_scenario(BUNDLED / "scenario.json")


def test_late_or_partial_revision_cannot_rewrite_known_bar():
    first = _fixtures(accepted())[0]
    later = replace(first, revision_seq=2, close=Decimal("9999"), low=Decimal("9999"),
                    available_at=first.available_at + timedelta(seconds=10))
    partial = replace(first, revision_seq=3, is_final=False)
    book = BarBook([partial, first, later, first])
    assert book.select(first.inst_id, first.open_at, first.available_at) == first
    assert book.select(first.inst_id, first.open_at, later.available_at) == later


def test_cross_product_and_price_type_keys_do_not_collide():
    spot, perp = _fixtures(accepted())[:2]
    mark = replace(perp, price_type="mark", close=Decimal("9999"), low=Decimal("9999"))
    book = BarBook([spot, perp, mark])
    assert len(book.revisions) == 3
    assert book.select(perp.inst_id, perp.open_at, perp.available_at, price_type="mark") == mark
    assert book.select(perp.inst_id, perp.open_at, perp.available_at) == perp


def test_conflicting_same_revision_rejected():
    b = _fixtures(accepted())[0]
    with pytest.raises(ValueError, match="conflicting payload"):
        BarBook([b, replace(b, source_id="another")])


def test_estimated_archive_is_explicit_and_delayed(tmp_path):
    p = tmp_path / "confirmed.csv"
    p.write_text("ts,open,high,low,close,volume\n1767261600000,10,11,9,10,1\n")
    b, = read_confirmed_v4_archive(p, "BTC-USDT", 3000)
    book = BarBook([b])
    assert b.availability_basis == "estimated"
    assert book.select(b.inst_id, b.open_at, b.close_at, allow_estimated=True) is None
    assert book.select(b.inst_id, b.open_at, b.available_at) is None
    assert book.select(b.inst_id, b.open_at, b.available_at, allow_estimated=True) == b


def test_canonical_csv_drops_bad_provisional_row(tmp_path):
    p = tmp_path / "input.csv"
    p.write_text("inst_id,open_at,available_at,revision_seq,is_final,availability_basis,source_id,open,high,low,close,volume\n"
                 "BTC-USDT,2026-01-01T09:00:00Z,2026-01-01T09:30:00Z,1,0,observed,test,x,x,x,x,x\n"
                 "BTC-USDT,2026-01-01T09:00:00Z,2026-01-01T10:00:02Z,2,1,observed,test,10,11,9,10,1\n")
    b, = read_canonical(p)
    assert b.revision_seq == 2 and b.close == 10


def test_rule_switch_has_two_clocks():
    old = accepted().instruments[0]
    new = replace(old, rule_version="new", effective_at=utc("2026-01-01T12:00:00Z"),
                  available_at=utc("2026-01-01T11:52:00Z"))
    assert known_rule([old, new], Product.SPOT, utc("2026-01-01T11:59:00Z"), utc("2026-01-01T11:55:00Z")) == old
    assert known_rule([old, new], Product.SPOT, utc("2026-01-01T12:05:00Z"), utc("2026-01-01T11:55:00Z")) == new
    expired = replace(old, expires_at=new.effective_at)
    assert known_rule([expired, new], Product.SPOT, utc("2026-01-01T12:05:00Z"), utc("2026-01-01T11:51:00Z")) is None


def test_end_to_end_accepted_partial_fills_funding_and_no_early_fill():
    s = accepted()
    a, _, result = run_v41(s, _fixtures(s), synthetic=True)
    assert a["admitted_to_pme"] == 2
    fills = [e for e in result.events if type(e).__name__ == "FillEvent"]
    assert len(fills) == 6
    assert result.total_funding == Decimal("-1")
    assert result.states[-1].account.equity == Decimal("9999")
    assert a["adapter_fingerprint"] and a["original_input_fingerprint"]


def test_missing_perp_or_unpublished_risk_skips_new_decision():
    s = accepted()
    bars = _fixtures(s)
    report, _, _ = run_v41(s, bars[:1] + bars[2:], synthetic=True)
    assert report["decisions"][0]["reasons"] == ["BAR_NOT_AVAILABLE:BTC-USDT-SWAP"]
    s = replace(s, risk_snapshots=tuple(
        replace(r, available_at=s.decision_times[0] + timedelta(seconds=1)) for r in s.risk_snapshots))
    report, _, _ = run_v41(s, bars, synthetic=True)
    assert "RISK_UNAVAILABLE" in report["decisions"][0]["reasons"]


def test_same_hour_revision_after_decision_does_not_change_digest():
    s = accepted()
    bars = _fixtures(s)
    a, _, _ = run_v41(s, bars, synthetic=True)
    first = bars[0]
    revision = replace(first, revision_seq=2, close=Decimal(1), low=Decimal(1),
                       available_at=s.decision_times[0] + timedelta(seconds=1))
    b, _, _ = run_v41(s, [revision, *bars], synthetic=True)
    assert a["decisions"][0]["input_digest"] == b["decisions"][0]["input_digest"]


def test_rule_transition_before_arrival_fails_closed():
    s = accepted()
    old = s.instruments[0]
    new = replace(old, rule_version="switch", effective_at=s.decision_times[0] + timedelta(seconds=1))
    changed = replace(s, instruments=(*s.instruments, new))
    report, _, _ = run_v41(changed, _fixtures(changed), synthetic=True)
    assert "RULE_TRANSITION_BEFORE_ARRIVAL:BTC-USDT" in report["decisions"][0]["reasons"]


def test_explicit_ema_uses_contiguous_closed_data():
    s = accepted()
    futures = tuple(replace(m, tradable=True) for m in s.markets)
    s = replace(s, markets=futures)
    first = _fixtures(s)[0]
    bars = _fixtures(s)
    for n in range(1, 48):
        bar_open = first.open_at - n*HOUR
        close = first.close - n
        bars.append(replace(first, open_at=bar_open, available_at=bar_open+HOUR,
                            open=close, close=close, low=close, high=close))
    report, _, _ = run_v41(s, bars, synthetic=True, signal_source="ema", stop_fraction=Decimal(".05"))
    assert report["decisions"][0]["signal_id"].startswith("ema12-48-pit")
    assert len(report["decisions"][0]["bar_inputs"]) == 49


@pytest.mark.parametrize("fixture,fills", [("accepted", 6), ("rejected", 0)])
def test_v41_entrypoint_and_no_overwrite(tmp_path, fixture, fills):
    project = Path(__file__).resolve().parents[1]
    dest = tmp_path / "result.json"
    command = [sys.executable, "-B", "run.py", "replay-v41", "--fixture", fixture,
               "--check-expected", "--output", str(dest)]
    result = subprocess.run(command, cwd=project, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    saved = dest.read_bytes()
    data = json.loads(saved)
    assert data["fixture_acceptance"] == "passed" and data["mode"] == "offline"
    assert sum(e.get("event_id", "").startswith("fill:") for e in data["pme_result"]["events"]) == fills
    result = subprocess.run(command, cwd=project, capture_output=True, text=True, check=False)
    assert result.returncode != 0 and dest.read_bytes() == saved
