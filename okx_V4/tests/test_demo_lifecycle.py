"""离线复核 Demo 成交、进程重启和保护止损的完整对账。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from execution import demo_approval, demo_runner
from execution.demo_live_data import LiveMarketData
from execution.demo_pme_orders import entry_client_order_id
from execution.order_manager import OrderManager
from position_engine.pme.contracts import (
    OrderIntent,
    Product,
    RiskDecision,
    Side,
    Verdict,
)
from storage.database import Store
from storage.trade_ledger import TradeLedger


INSTRUMENT = "BTC-USDT-SWAP"
HOUR_MS = 3_600_000
NOW = datetime(2026, 12, 12, 10, 5, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)


class FakeDemo:
    demo = True

    def __init__(self):
        self.entry = None
        self.stop = None
        self.balance_value = "5000"
        self.position = Decimal("0")
        self.fills_by_order = {}
        self.writes = 0

    def _request(self, method, path, **options):
        assert options["private"] is True
        if method == "GET":
            assert path == "/api/v5/trade/order-algo"
            assert options["params"]["algoClOrdId"] == self.stop["algoClOrdId"]
            return [self.stop.copy()]
        assert (method, path) == ("POST", "/api/v5/trade/order")
        body = options["body"]
        assert body["ordType"] == "fok"
        self.writes += 1
        self.entry = {
            **body,
            "ordId": "entry1",
            "accFillSz": body["sz"],
            "state": "filled",
            "avgPx": "100",
            "cTime": str(NOW_MS),
        }
        self.position = (
            Decimal(body["sz"]) if body["side"] == "buy" else -Decimal(body["sz"])
        )
        opposite = "sell" if body["side"] == "buy" else "buy"
        attached = body["attachAlgoOrds"][0]
        self.stop = {
            **attached,
            "algoClOrdId": attached["attachAlgoClOrdId"],
            "algoId": "stop1",
            "instId": INSTRUMENT,
            "tdMode": "isolated",
            "side": opposite,
            "posSide": "net",
            "sz": body["sz"],
            "state": "live",
            "reduceOnly": "true",
        }
        self.fills_by_order["entry1"] = self._bill(
            "entry1", body["side"], "100", "-0.01"
        )
        return [{"ordId": "entry1", "clOrdId": body["clOrdId"], "sCode": "0"}]

    def _bill(self, order_id, side, price, fee):
        return {
            "ordId": order_id,
            "instId": INSTRUMENT,
            "billId": order_id + "-bill",
            "side": side,
            "fillSz": self.entry["sz"],
            "fillPx": price,
            "ts": str(NOW_MS),
            "feeCcy": "USDT",
            "fee": fee,
        }

    def trigger_stop(self, price):
        self.fills_by_order["stop-fill1"] = self._bill(
            "stop-fill1", self.stop["side"], price, "-0.02"
        )
        self.stop.update(
            state="effective",
            actualSide="sl",
            actualSz=str(abs(self.position)),
            ordIdList=["stop-fill1"],
        )
        self.position = Decimal("0")
        self.balance_value = "4999.695"

    def algo_order(self, algo_id):
        assert algo_id == self.stop["algoId"]
        return [self.stop.copy()]

    def order(self, instrument, *, cl_ord_id):
        assert instrument == INSTRUMENT
        if not self.entry or self.entry["clOrdId"] != cl_ord_id:
            return []
        return [self.entry.copy()]

    def account_config(self):
        return [{"acctLv": "2", "posMode": "net_mode"}]

    def balance(self, ccy):
        assert ccy == "USDT"
        return [{"details": [{"ccy": "USDT", "eq": self.balance_value}]}]

    def positions(self, inst_type):
        assert inst_type == "SWAP"
        if not self.position:
            return []
        return [
            {
                "instId": INSTRUMENT,
                "pos": str(self.position),
                "posSide": "net",
                "mgnMode": "isolated",
                "markPx": "100",
            }
        ]

    def pending_orders(self, inst_type):
        assert inst_type == "SWAP"
        return []

    def pending_algo_orders(self, order_type):
        assert order_type == "conditional"
        return [self.stop.copy()] if self.stop and self.stop["state"] == "live" else []

    def instruments(self, inst_type, instrument):
        assert (inst_type, instrument) == ("SWAP", INSTRUMENT)
        return [
            {
                "instId": instrument,
                "state": "live",
                "lotSz": "0.1",
                "minSz": "0.1",
                "tickSz": "0.1",
                "ctVal": "0.01",
                "ctValCcy": "BTC",
                "ctType": "linear",
            }
        ]

    def mark_price(self, instrument):
        assert instrument == INSTRUMENT
        return [{"instId": instrument, "markPx": "100", "ts": str(NOW_MS)}]

    def fills(self, instrument, *, limit, ord_id=None):
        assert (instrument, limit) == (INSTRUMENT, 100)
        if ord_id is not None:
            return [self.fills_by_order[ord_id].copy()]
        return [row.copy() for row in self.fills_by_order.values()]

    def candles(self, instrument, *, bar, limit):
        assert (instrument, bar, limit) == (INSTRUMENT, "1H", 200)
        end = NOW_MS // HOUR_MS * HOUR_MS
        return [
            [str(ts), "100", "101", "99", "100", "500", "5", "500", "1"]
            for ts in range(end - limit * HOUR_MS, end, HOUR_MS)
        ]


@pytest.mark.parametrize(
    ("side", "signal", "limit", "stop", "exit_price"),
    [
        (Side.BUY, 1, "100.1", "90", "89"),
        (Side.SELL, -1, "99.9", "110", "111"),
    ],
)
def test_demo_fill_restart_and_stop_bill_reconcile(
    tmp_path, monkeypatch, side, signal, limit, stop, exit_price
):
    client = FakeDemo()
    intent = OrderIntent(
        decision_id="demo-decision",
        order_intent_id="demo-intent",
        product=Product.PERP,
        side=side,
        quantity=Decimal("2.5"),
        limit_price=Decimal(limit),
        reduce_only=False,
        created_at=NOW,
        expires_at=NOW + timedelta(seconds=15),
    )
    approval = RiskDecision(
        verdict=Verdict.ALLOW,
        reasons=(),
        decision_id=intent.decision_id,
        order_intent_id=intent.order_intent_id,
        order_digest=intent.digest,
        snapshot_fingerprint="observed-snapshot",
        config_version="test",
        rule_versions=("1",),
        approved_at=NOW,
        expires_at=intent.expires_at,
    )
    monkeypatch.setattr(
        demo_approval,
        "approve_demo_entry",
        lambda *_: (intent, approval, Decimal(stop), Decimal("0.1")),
    )
    monkeypatch.setattr(
        demo_runner,
        "generate_signals",
        lambda bars, **_: bars.assign(signal=signal, ema_fast=100, ema_slow=100),
    )
    monkeypatch.setattr(demo_runner, "_btc_ahr_veto", lambda *_: False)

    def start_loop():
        database = str(tmp_path / "session.sqlite3")
        store = Store(database)
        ledger = TradeLedger(database)
        manager = OrderManager(client, store=store, ledger=ledger)
        return demo_runner.DemoDecisionLoop(
            client,
            [INSTRUMENT],
            store,
            trade=True,
            notifier=demo_runner.LocalNotifier(),
            ledger=ledger,
            manager=manager,
            now_ms=lambda: NOW_MS,
            live_market=LiveMarketData(tmp_path / "market.sqlite3", clock=lambda: NOW),
            automatic_entry=True,
        )

    loop = start_loop()
    assert loop.run_cycle()["action"] == f"opened:{INSTRUMENT}"
    entry_id = entry_client_order_id(intent)
    opened = loop.ledger.snapshot()
    assert opened["orders"][entry_id]["fills"][0]["fill_id"] == "entry1-bill"
    assert opened["positions"][INSTRUMENT]["size"] == signal * Decimal("2.5")
    assert loop.store.load_snapshot()["algo_orders"]["stop1"]["state"] == "live"

    restarted = start_loop()
    assert restarted.run_cycle()["action"] == "hold"
    assert restarted.store.entry_latch() is None
    client.trigger_stop(exit_price)
    assert restarted.run_cycle()["action"] == "hold"
    closed = restarted.ledger.snapshot()
    assert closed["positions"][INSTRUMENT]["size"] == 0
    assert (
        closed["orders"]["external:stop-fill1"]["fills"][0]["fill_id"]
        == "stop-fill1-bill"
    )
    assert closed["totals"]["total_fees"] == Decimal("0.03")
    assert closed["totals"]["net_pnl"] == Decimal("-0.305")
    assert (
        restarted.store.load_snapshot()["algo_orders"]["stop1"]["state"] == "effective"
    )
    assert restarted.store.entry_latch() is None
    assert restarted.run_cycle()["action"] == "hold"
    assert restarted.ledger.snapshot() == closed
    assert client.writes == 1
