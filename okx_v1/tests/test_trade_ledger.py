import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from decimal import Decimal

import pytest

from storage.trade_ledger import (
    TradeLedger,
    LedgerError,
    UnknownOrderError,
    ConflictError,
    MissingMarketDataError,
)


BTC = "BTC-USDT-SWAP"
CV = "0.01"


def test_long_round_trip_realized_unrealized_and_fees(tmp_path):
    ledger = TradeLedger(str(tmp_path / "ledger.db"))
    ledger.record_order("o1", BTC, "buy", "1", 1000, "50000")
    assert ledger.record_fill("f1", "o1", "buy", "0.5", "50000", "1.0", 1001, CV)["created"] is True
    assert ledger.record_fill("f2", "o1", "buy", "0.5", "51000", "1.0", 1002, CV)["created"] is True
    ledger.mark(BTC, "52000", 2000)

    snap = ledger.snapshot()
    pos = snap["positions"][BTC]
    assert pos["side"] == "long"
    assert pos["size"] == Decimal("1")
    assert pos["avg_entry_price"] == Decimal("50500")
    assert pos["unrealized_pnl"] == Decimal("15")
    assert snap["totals"]["total_fees"] == Decimal("2")
    assert snap["totals"]["unrealized_pnl"] == Decimal("15")
    assert snap["totals"]["net_pnl"] == Decimal("13")

    ledger.record_order("o1c", BTC, "sell", "1", 3000, "52000")
    ledger.record_fill("f3", "o1c", "sell", "1", "52000", "1.0", 3001, CV)

    snap = ledger.snapshot()
    assert snap["positions"][BTC]["size"] == Decimal("0")
    assert snap["totals"]["realized_pnl"] == Decimal("15")
    assert snap["totals"]["unrealized_pnl"] == Decimal("0")
    assert snap["totals"]["total_fees"] == Decimal("3")
    assert snap["totals"]["net_pnl"] == Decimal("12")


def test_order_summary_attributes_fees_and_realized_to_closing_order(tmp_path):
    ledger = TradeLedger(str(tmp_path / "ledger.db"))
    ledger.record_order("o1", BTC, "buy", "1", 1000, "50000")
    ledger.record_fill("f1", "o1", "buy", "0.5", "50000", "1.0", 1001, CV)
    ledger.record_fill("f2", "o1", "buy", "0.5", "51000", "1.0", 1002, CV)
    ledger.mark(BTC, "52000", 2000)
    ledger.record_order("o1c", BTC, "sell", "1", 3000, "52000")
    ledger.record_fill("f3", "o1c", "sell", "1", "52000", "1.0", 3001, CV)

    opening = ledger.order_summary("o1")
    assert opening["filled_contracts"] == Decimal("1")
    assert opening["fill_notional_usdt"] == Decimal("505")
    assert opening["total_fee_usdt"] == Decimal("2")
    assert opening["realized_pnl"] == Decimal("0")

    closing = ledger.order_summary("o1c")
    assert closing["filled_contracts"] == Decimal("1")
    assert closing["realized_pnl"] == Decimal("15")
    assert closing["total_fee_usdt"] == Decimal("1")


def test_fill_and_order_idempotency_and_conflict(tmp_path):
    ledger = TradeLedger(str(tmp_path / "ledger.db"))
    assert ledger.record_order("o1", BTC, "buy", "1", 0, "50000")["created"] is True
    assert ledger.record_order("o1", BTC, "buy", "1", 0, "50000")["created"] is False
    with pytest.raises(ConflictError):
        ledger.record_order("o1", BTC, "buy", "2", 0, "50000")

    first = ledger.record_fill("f1", "o1", "buy", "1", "50000", "0.5", 1, CV)
    assert first["created"] is True
    second = ledger.record_fill("f1", "o1", "buy", "1", "50000", "0.5", 1, CV)
    assert second["created"] is False
    assert second["realized_pnl"] == first["realized_pnl"]
    with pytest.raises(ConflictError):
        ledger.record_fill("f1", "o1", "buy", "2", "50000", "0.5", 1, CV)

    summary = ledger.order_summary("o1")
    assert summary["filled_contracts"] == Decimal("1")
    assert summary["total_fee_usdt"] == Decimal("0.5")


def test_short_position_pnl_funding_and_net(tmp_path):
    ledger = TradeLedger(str(tmp_path / "ledger.db"))
    ledger.record_order("s1", BTC, "sell", "1", 0, "10000")
    ledger.record_fill("sf1", "s1", "sell", "1", "100", "1", 1, CV)
    ledger.mark(BTC, "90", 2)

    snap = ledger.snapshot()
    assert snap["positions"][BTC]["side"] == "short"
    assert snap["positions"][BTC]["unrealized_pnl"] == Decimal("0.1")

    ledger.record_order("s2", BTC, "buy", "1", 3, "9000")
    ledger.record_fill("sf2", "s2", "buy", "1", "90", "1", 3, CV)
    snap = ledger.snapshot()
    assert snap["totals"]["realized_pnl"] == Decimal("0.1")
    assert snap["totals"]["unrealized_pnl"] == Decimal("0")
    assert snap["totals"]["total_fees"] == Decimal("2")

    ledger.record_funding(BTC, "0.5", 4)
    snap = ledger.snapshot()
    assert snap["totals"]["total_funding_fees"] == Decimal("0.5")
    assert snap["totals"]["net_pnl"] == Decimal("0.1") - Decimal("2") - Decimal("0.5")


def test_reversal_long_to_short(tmp_path):
    ledger = TradeLedger(str(tmp_path / "ledger.db"))
    ledger.record_order("o1", BTC, "buy", "10", 0, "100000")
    ledger.record_fill("f1", "o1", "buy", "10", "100", "1", 1, CV)
    ledger.record_order("o2", BTC, "sell", "15", 2, "165000")
    ledger.record_fill("f2", "o2", "sell", "15", "110", "2", 2, CV)
    ledger.mark(BTC, "120", 3)

    snap = ledger.snapshot()
    assert snap["positions"][BTC]["side"] == "short"
    assert snap["positions"][BTC]["size"] == Decimal("-5")
    assert snap["positions"][BTC]["avg_entry_price"] == Decimal("110")
    assert snap["totals"]["realized_pnl"] == Decimal("1.0")
    assert snap["positions"][BTC]["unrealized_pnl"] == Decimal("-0.5")
    assert snap["totals"]["net_pnl"] == Decimal("1.0") - Decimal("0.5") - Decimal("3")


def test_restart_recovers_state(tmp_path):
    path = str(tmp_path / "ledger.db")
    ledger = TradeLedger(path)
    ledger.record_order("o1", BTC, "buy", "1", 0, "50000")
    ledger.record_fill("f1", "o1", "buy", "1", "50000", "1", 1, CV)
    ledger.mark(BTC, "51000", 2)
    first = ledger.snapshot()

    reopened = TradeLedger(path)
    second = reopened.snapshot()
    assert second["positions"][BTC] == first["positions"][BTC]
    assert second["totals"] == first["totals"]
    assert second["orders"]["o1"] == first["orders"]["o1"]


def test_unknown_data_fails_instead_of_fabricating(tmp_path):
    ledger = TradeLedger(str(tmp_path / "ledger.db"))

    with pytest.raises(UnknownOrderError):
        ledger.record_fill("f1", "ghost", "buy", "1", "50000", "0", 1, CV)

    ledger.record_order("o1", BTC, "buy", "1", 0, "50000")
    ledger.record_fill("f1", "o1", "buy", "1", "50000", "0", 1, CV)
    with pytest.raises(MissingMarketDataError):
        ledger.snapshot()


def test_invalid_values_fail(tmp_path):
    ledger = TradeLedger(str(tmp_path / "ledger.db"))

    with pytest.raises(ValueError):
        ledger.record_order("o1", BTC, "hold", "1", 0, "50000")
    with pytest.raises(ValueError):
        ledger.record_order("o2", BTC, "buy", "0", 0, "50000")
    with pytest.raises(ValueError):
        ledger.record_order("o3", BTC, "buy", "1", 0, "-50000")

    ledger.record_order("o4", BTC, "buy", "1", 0, "50000")
    with pytest.raises(ValueError):
        ledger.record_fill("f1", "o4", "sell", "1", "50000", "0", 1, CV)
    with pytest.raises(ValueError):
        ledger.record_fill("f2", "o4", "buy", "1", "0", "0", 1, CV)
    with pytest.raises(ValueError):
        ledger.record_fill("f3", "o4", "buy", "1", "50000", "0", 1, "0")
    with pytest.raises(ValueError):
        ledger.mark(BTC, "0", 1)


def test_contract_value_mismatch_fails(tmp_path):
    ledger = TradeLedger(str(tmp_path / "ledger.db"))
    ledger.record_order("o1", BTC, "buy", "2", 0, "100000")
    ledger.record_fill("f1", "o1", "buy", "1", "50000", "0", 1, "0.01")
    with pytest.raises(ValueError):
        ledger.record_fill("f2", "o1", "buy", "1", "50000", "0", 2, "0.02")
