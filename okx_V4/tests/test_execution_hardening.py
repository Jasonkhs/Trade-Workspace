import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from decimal import Decimal
import pytest
from execution.instrument_rules import InstrumentRules, floor_to_step
from storage.state_recovery import _position_map, _orders_map
from execution.order_manager import OrderManager
from storage.database import Store
from storage.state_recovery import StateRecovery

def test_floor_to_step_rounds_down():
    assert floor_to_step("1.239", "0.1") == Decimal("1.2")

def test_contract_size_below_min_is_zero():
    rules = InstrumentRules({"instId":"DOGE-USDT-SWAP","lotSz":"1","minSz":"10","tickSz":"0.0001","ctVal":"10","state":"live"})
    assert rules.contracts_for_notional(1, 0.1) == 0

def test_contract_conversion():
    rules = InstrumentRules({"instId":"BTC-USDT-SWAP","lotSz":"0.01","minSz":"0.01","tickSz":"0.1","ctVal":"0.01","state":"live"})
    assert rules.contracts_for_notional(100, 50000) == Decimal("0.20")

def test_snapshot_normalization():
    assert _position_map([{"instId":"BTC-USDT-SWAP","pos":"2","posSide":"net"}]) == {"BTC-USDT-SWAP:net":2.0}
    assert "abc" in _orders_map([{"clOrdId":"abc","state":"live"}])

class TimeoutClient:
    def __init__(self):
        self.place_calls = 0
        self.query_calls = 0
    def place_order(self, **kwargs):
        self.place_calls += 1
        import requests
        raise requests.Timeout("simulated timeout")
    def order(self, inst_id, cl_ord_id=None, ord_id=None):
        self.query_calls += 1
        return []

def test_timeout_does_not_resubmit():
    c = TimeoutClient()
    m = OrderManager(c)
    payload={"instId":"BTC-USDT-SWAP","clOrdId":"qv2test"}
    try:
        m.submit_order_idempotent(payload)
        assert False
    except RuntimeError as e:
        assert "UNKNOWN" in str(e)
    assert c.place_calls == 1
    assert c.query_calls == 1
    assert "qv2test" in m.unknown_orders


class ProtectedEntryClient:
    def __init__(self, stop_rows=None, algo_rows=None):
        self.stop_rows = stop_rows or [{"sCode": "0", "algoId": "algo-1"}]
        self.algo_rows = algo_rows or [{"instId":"BTC-USDT-SWAP", "side":"sell", "posSide":"net",
                                       "sz":"0.20", "slTriggerPx":"49000.0", "slOrdPx":"-1", "state":"live"}]
    def instruments(self, *_):
        return [{"instId":"BTC-USDT-SWAP", "lotSz":"0.01", "minSz":"0.01",
                 "tickSz":"0.1", "ctVal":"0.01", "state":"live"}]
    def place_order(self, **payload):
        return [{"sCode":"0", "clOrdId":payload["clOrdId"]}]
    def order(self, *_args, **_kwargs):
        return [{"state":"filled", "accFillSz":"0.20", "clOrdId":"entry-1"}]
    def place_algo_order(self, **_):
        return self.stop_rows
    def algo_order(self, _):
        return self.algo_rows
    def close_position(self, *_):
        pass


def test_protected_entry_requires_exchange_algo_detail_verification(tmp_path):
    store = Store(str(tmp_path / "store.db"))
    manager = OrderManager(ProtectedEntryClient(), store=store)
    result = manager.place_protected_entry("BTC-USDT-SWAP", "buy", 100, 50000, 49000)
    assert result["status"] == "protected"
    assert result["stop"]["state"] == "live"
    assert "algo-1" in store.load_snapshot()["algo_orders"]


def test_filled_entry_terminal_persistence_failure_requests_emergency_close(tmp_path):
    class FailingTerminalStore(Store):
        def save_order_record(self, client_order_id, instrument, side, size, state):
            if state == "filled":
                raise OSError("simulated terminal persistence failure")
            return super().save_order_record(client_order_id, instrument, side, size, state)

    class CloseTrackingClient(ProtectedEntryClient):
        def __init__(self):
            super().__init__()
            self.close_calls = 0

        def close_position(self, *_args, **_kwargs):
            self.close_calls += 1
            return [{"sCode": "0"}]

    client = CloseTrackingClient()
    store = FailingTerminalStore(str(tmp_path / "persistence-failure.db"))
    manager = OrderManager(client, store=store)

    with pytest.raises(RuntimeError, match="terminal persistence failed"):
        manager.place_protected_entry("BTC-USDT-SWAP", "buy", 100, 50000, 49000)

    assert client.close_calls == 1
    assert manager.unknown_orders
    assert store.entry_latch()["active"]


def test_protected_entry_without_algo_id_persists_unknown_and_latch(tmp_path):
    store = Store(str(tmp_path / "store.db"))
    manager = OrderManager(ProtectedEntryClient(stop_rows=[{"sCode":"0"}]), store=store)
    try:
        manager.place_protected_entry("BTC-USDT-SWAP", "buy", 100, 50000, 49000)
        assert False
    except RuntimeError as exc:
        assert "Stop placement failed" in str(exc)
    snapshot = store.load_snapshot()
    assert snapshot["unknown_intents"]
    assert snapshot["entry_latch"]["active"]
    assert OrderManager(ProtectedEntryClient(), store=store).unknown_orders


def test_partial_fill_canceled_remainder_still_gets_protection(tmp_path):
    class PartialClient(ProtectedEntryClient):
        def __init__(self):
            super().__init__(algo_rows=[{"instId":"BTC-USDT-SWAP", "side":"sell", "posSide":"net",
                                         "sz":"0.10", "slTriggerPx":"49000.0", "slOrdPx":"-1", "state":"live"}])
            self.lookups = 0
        def order(self, *_args, **_kwargs):
            self.lookups += 1
            if self.lookups == 1:
                return [{"state":"partially_filled", "accFillSz":"0.10", "clOrdId":"entry-1"}]
            return [{"state":"canceled", "accFillSz":"0.10", "clOrdId":"entry-1"}]
        def cancel_order(self, *_args, **_kwargs):
            return [{"sCode":"0"}]
    result = OrderManager(PartialClient(), store=Store(str(tmp_path / "partial.db"))).place_protected_entry(
        "BTC-USDT-SWAP", "buy", 100, 50000, 49000)
    assert result["status"] == "protected"
    assert result["entry"]["state"] == "canceled"


def test_persisted_submitting_intent_latches_on_restart(tmp_path):
    store = Store(str(tmp_path / "crash.db"))
    store.save_order_record("cid-crashed", "BTC-USDT-SWAP", "buy", "1", "submitting")
    manager = OrderManager(ProtectedEntryClient(), store=store)
    assert manager.unknown_orders
    assert store.entry_latch()["active"]


class RecoveryClient:
    def __init__(self): self.with_stop = False
    def account_config(self): return [{}]
    def positions(self, *_): return [{"instId":"BTC-USDT-SWAP", "pos":"1", "posSide":"net", "markPx":"50000"}]
    def pending_orders(self, *_): return []
    def pending_algo_orders(self, *_):
        if self.with_stop:
            return [{"algoId":"algo-1", "instId":"BTC-USDT-SWAP", "side":"sell",
                     "posSide":"net", "sz":"1", "slTriggerPx":"49000",
                     "state":"live"}]
        return []


def test_recovery_mismatch_latch_survives_snapshot_replace_and_restart(tmp_path):
    store = Store(str(tmp_path / "store.db"))
    client = RecoveryClient()
    first = StateRecovery(client, store).recover()
    assert not first["ready"]
    assert store.entry_latch()["active"]
    client.with_stop = True
    second = StateRecovery(client, store).recover()
    assert not second["ready"]
    assert second["reason"] == "persistent_operator_review_latch"
    assert store.entry_latch()["active"]
