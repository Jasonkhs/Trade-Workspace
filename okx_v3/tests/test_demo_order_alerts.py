"""Verified OKX Demo entry/close alert tests (network-free)."""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest

from execution.order_manager import OrderManager
from storage.database import Store
from storage.trade_ledger import TradeLedger


BTC = "BTC-USDT-SWAP"


class Capture:
    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(message)
        return True


class DemoClient:
    def __init__(self, position="0.2", close_state="filled", close_fill="0.2",
                 flat_after_close=True, cancel_success=True):
        self.position = Decimal(position)
        self.close_state = close_state
        self.close_fill = close_fill
        self.flat_after_close = flat_after_close
        self.cancel_success = cancel_success
        self.orders = {}
        self.algo = None
        self.algo_live = True
        self.cancel_calls = []
        self.place_calls = []

    def instruments(self, inst_type="SWAP", inst_id=None):
        return [{"instId": BTC, "lotSz": "0.01", "minSz": "0.01",
                 "tickSz": "0.1", "ctVal": "0.01", "state": "live"}]

    def place_order(self, **payload):
        self.place_calls.append(dict(payload))
        cid = payload["clOrdId"]
        is_close = bool(payload.get("reduceOnly"))
        order = {
            "instId": payload["instId"], "clOrdId": cid,
            "ordId": "ord-" + cid, "side": payload["side"], "sz": payload["sz"],
            "ordType": payload.get("ordType", "market"),
            "state": self.close_state if is_close else "filled",
            "accFillSz": self.close_fill if is_close else payload["sz"],
            "avgPx": "52000" if is_close else "50000",
            "cTime": "1700000000000",
        }
        self.orders[cid] = order
        if (is_close and self.flat_after_close and self.close_state == "filled"
                and self.close_fill == payload["sz"]):
            self.position = Decimal("0")
        return [{"sCode": "0", "clOrdId": cid, "ordId": order["ordId"]}]

    def order(self, inst_id, cl_ord_id=None, ord_id=None):
        cid = cl_ord_id
        if cid in self.orders:
            return [dict(self.orders[cid])]
        return []

    def fills(self, inst_id, ord_id=None, limit=100):
        for order in self.orders.values():
            if order["ordId"] == ord_id:
                return [{
                    "instId": inst_id, "ordId": ord_id,
                    "fillId": "fill-" + order["clOrdId"], "side": order["side"],
                    "fillSz": order["accFillSz"], "fillPx": order["avgPx"],
                    "fee": "-1.0", "feeCcy": "USDT", "ts": "1700000000001",
                }]
        return []

    def fills_history(self, inst_id, ord_id=None, limit=100):
        return []

    def mark_price(self, inst_id, inst_type="SWAP"):
        return [{"instId": inst_id, "markPx": "51000", "ts": "1700000000002"}]

    def place_algo_order(self, **payload):
        self.algo = {
            "algoId": "algo-1", "instId": payload["instId"], "side": payload["side"],
            "posSide": "net", "sz": payload["sz"], "slTriggerPx": payload["slTriggerPx"],
            "slOrdPx": payload.get("slOrdPx", "-1"), "state": "live",
        }
        return [{"sCode": "0", "algoId": "algo-1"}]

    def algo_order(self, algo_id):
        if self.algo_live and self.algo and self.algo["algoId"] == algo_id:
            return [dict(self.algo)]
        return []

    def positions(self, inst_type="SWAP"):
        if self.position == 0:
            return []
        return [{"instId": BTC, "pos": str(self.position), "posSide": "net"}]

    def pending_algo_orders(self, ord_type="conditional"):
        if self.algo_live and self.algo:
            return [dict(self.algo)]
        return []

    def cancel_algo_order(self, items):
        self.cancel_calls.append(list(items))
        if self.cancel_success:
            self.algo_live = False
            return [{"sCode": "0", "algoId": item["algoId"]} for item in items]
        return [{"sCode": "51000", "algoId": item["algoId"]} for item in items]


def _manager(tmp_path, client=None, position_mode="net"):
    store = Store(str(tmp_path / "store.db"))
    ledger = TradeLedger(str(tmp_path / "ledger.db"))
    capture = Capture()
    manager = OrderManager(client or DemoClient(), notifier=capture, store=store,
                           ledger=ledger, position_mode=position_mode)
    return manager, store, ledger, capture


def test_demo_entry_alert_includes_ledger_accounting(tmp_path):
    manager, _store, _ledger, capture = _manager(tmp_path)
    result = manager.place_protected_entry(BTC, "buy", 100, 50000, 49000)
    assert result["status"] == "protected"
    assert result["accounting"]["filled_contracts"] == Decimal("0.2")
    entry_alerts = [msg for msg in capture.messages if "Verified OKX Demo entry" in msg]
    assert entry_alerts
    alert = entry_alerts[-1]
    assert "filled notional" in alert
    assert "fees" in alert
    assert "realized PnL" in alert


def test_close_verified_position_full_round_trip(tmp_path):
    client = DemoClient()
    manager, store, ledger, capture = _manager(tmp_path, client=client)
    manager.place_protected_entry(BTC, "buy", 100, 50000, 49000)

    result = manager.close_verified_position(BTC, 52000)

    assert result["status"] == "closed"
    assert result["accounting"]["realized_pnl"] == Decimal("4")
    assert result["accounting"]["total_fee_usdt"] == Decimal("1")
    assert result["cumulative_net"] == Decimal("2")
    assert any(call.get("reduceOnly") is True for call in client.place_calls)

    snapshot = ledger.snapshot()
    assert snapshot["positions"][BTC]["size"] == 0
    store_snapshot = store.load_snapshot()
    assert store_snapshot["positions"][f"{BTC}:net"] == 0.0
    assert store_snapshot["algo_orders"]["algo-1"]["state"] == "canceled"

    close_alerts = [msg for msg in capture.messages if "Verified OKX Demo close" in msg]
    assert close_alerts
    assert "realized PnL" in close_alerts[-1]
    assert "fees" in close_alerts[-1]
    assert "cumulative net PnL" in close_alerts[-1]
    assert not any("CRITICAL" in msg for msg in capture.messages)


def test_close_unfilled_latches_and_emits_critical_without_close_alert(tmp_path):
    client = DemoClient(close_state="partially_filled", close_fill="0.1")
    manager, store, _ledger, capture = _manager(tmp_path, client=client)
    manager.place_protected_entry(BTC, "buy", 100, 50000, 49000)

    with pytest.raises(RuntimeError, match="not fully filled"):
        manager.close_verified_position(BTC, 52000)

    assert any("CRITICAL" in msg for msg in capture.messages)
    assert not any("Verified OKX Demo close" in msg for msg in capture.messages)
    assert store.entry_latch()["active"]


def test_close_remote_position_not_flat_latches(tmp_path):
    client = DemoClient(flat_after_close=False)
    manager, store, _ledger, capture = _manager(tmp_path, client=client)
    manager.place_protected_entry(BTC, "buy", 100, 50000, 49000)

    with pytest.raises(RuntimeError, match="not flat"):
        manager.close_verified_position(BTC, 52000)

    assert any("CRITICAL" in msg for msg in capture.messages)
    assert not any("Verified OKX Demo close" in msg for msg in capture.messages)
    assert store.entry_latch()["active"]


def test_close_algo_cancel_unconfirmed_latches(tmp_path):
    client = DemoClient(cancel_success=False)
    manager, store, _ledger, capture = _manager(tmp_path, client=client)
    manager.place_protected_entry(BTC, "buy", 100, 50000, 49000)

    with pytest.raises(RuntimeError, match="cancel unconfirmed"):
        manager.close_verified_position(BTC, 52000)

    assert any("CRITICAL" in msg for msg in capture.messages)
    assert not any("Verified OKX Demo close" in msg for msg in capture.messages)
    assert store.entry_latch()["active"]


def test_close_rejects_non_net_position_mode(tmp_path):
    manager, _store, _ledger, _capture = _manager(tmp_path, position_mode="long_short")
    with pytest.raises(ValueError, match="net position mode"):
        manager.close_verified_position(BTC, 52000)


def test_external_stop_close_reconciles_fills_and_alerts(tmp_path):
    client = DemoClient()
    manager, store, ledger, capture = _manager(tmp_path, client=client)
    manager.place_protected_entry(BTC, "buy", 100, 50000, 49000)
    client.position = Decimal("0")
    client.algo_live = False
    original_fills = client.fills

    def fills(inst_id, ord_id=None, limit=100):
        if ord_id is not None:
            return original_fills(inst_id, ord_id=ord_id, limit=limit)
        return [{"instId": BTC, "ordId": "stop-order-1", "fillId": "stop-fill-1",
                 "side": "sell", "fillSz": "0.2", "fillPx": "49000",
                 "fee": "-1", "feeCcy": "USDT", "ts": "1700000000100"}]

    client.fills = fills
    result = manager.reconcile_external_flat_position(BTC, Decimal("0.2"))
    assert result["status"] == "reconciled_flat"
    assert result["cumulative_net"] == Decimal("-4")
    assert ledger.snapshot()["positions"][BTC]["size"] == 0
    assert store.entry_latch()["active"]
    assert any("external/stop close reconciled" in msg for msg in capture.messages)
