"""Network-free tests for the five-minute decision scheduler."""

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from execution.demo_runner import (DemoDecisionLoop, HOUR_MS, StopTrading, _confirmed_bars,
                                   _single_process_lock, run_forever)
from execution.okx_client import OKXClient
from storage.database import Store


def _candles(now_ms, n=200):
    current_start = now_ms // HOUR_MS * HOUR_MS
    rows = []
    for i in range(n):
        ts = current_start - (n - i) * HOUR_MS
        close = 100 + i * 0.1
        rows.append([str(ts), str(close - 0.1), str(close + 1),
                     str(close - 1), str(close), "100", "0", "0", "1"])
    rows.append([str(current_start), "120", "121", "119", "120", "1",
                 "0", "0", "0"])
    return list(reversed(rows))


class PublicClient:
    demo = False

    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def candles(self, inst, bar="1H", limit=200):
        assert inst == "ETH-USDT-SWAP"
        assert bar == "1H"
        self.calls += 1
        return self.rows


def test_confirmed_bars_ignore_current_unfinished_bar_and_reject_gap():
    now = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 300_000
    rows = _candles(now)
    bars = _confirmed_bars(rows, now)
    assert len(bars) == 200
    assert bars.ts.iloc[-1] + HOUR_MS == now // HOUR_MS * HOUR_MS
    with pytest.raises(ValueError, match="discontinuous"):
        _confirmed_bars(rows[:50] + rows[51:], now)


def test_observe_cycle_checkpoints_bar_across_restart(tmp_path):
    now = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 300_000
    store = Store(str(tmp_path / "runner.db"))
    client = PublicClient(_candles(now))
    first = DemoDecisionLoop(client, ["ETH-USDT-SWAP"], store, now_ms=lambda: now)
    assert first.run_cycle()["instruments"]["ETH-USDT-SWAP"]["new_bar"] is True
    restarted = DemoDecisionLoop(client, ["ETH-USDT-SWAP"],
                                 Store(str(tmp_path / "runner.db")), now_ms=lambda: now)
    assert restarted.run_cycle()["instruments"]["ETH-USDT-SWAP"]["new_bar"] is False
    assert client.calls == 2


def test_demo_writes_reject_non_demo_client(tmp_path):
    with pytest.raises(ValueError, match="Demo client"):
        DemoDecisionLoop(PublicClient([]), ["ETH-USDT-SWAP"],
                         Store(str(tmp_path / "runner.db")), trade=True,
                         notifier=object(), ledger=object(), manager=object())


def test_demo_credentials_reject_production_key_reuse(tmp_path):
    (tmp_path / ".env").write_text(
        "OKX_API_KEY=production-key\n", encoding="utf-8"
    )
    demo = tmp_path / ".env.demo"
    demo.write_text(
        "OKX_API_KEY=production-key\nOKX_API_SECRET=demo-secret\n"
        "OKX_PASSPHRASE=demo-passphrase\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="matches the production key"):
        OKXClient.from_demo_env(demo)
    demo.write_text(
        "OKX_API_KEY=separate-demo-key\nOKX_API_SECRET=demo-secret\n"
        "OKX_PASSPHRASE=demo-passphrase\n", encoding="utf-8"
    )
    assert OKXClient.from_demo_env(demo).demo is True


def test_leverage_endpoint_is_demo_only(monkeypatch):
    production = OKXClient(api_key="", api_secret="", passphrase="", demo=False)
    with pytest.raises(RuntimeError, match="Demo mode"):
        production.set_leverage("BTC-USDT-SWAP", 1)
    demo = OKXClient(api_key="", api_secret="", passphrase="", demo=True)
    calls = []

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        return [{"instId": "BTC-USDT-SWAP", "lever": "1"}]

    monkeypatch.setattr(demo, "_request", request)
    demo.set_leverage("BTC-USDT-SWAP", 1)
    assert calls[0][0] == ("POST", "/api/v5/account/set-leverage")
    assert calls[0][1]["body"]["lever"] == "1"


def test_runner_stops_from_file_before_fetch(tmp_path):
    now = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 300_000
    client = PublicClient(_candles(now))
    loop = DemoDecisionLoop(client, ["ETH-USDT-SWAP"],
                            Store(str(tmp_path / "runner.db")), now_ms=lambda: now)
    stop_file = tmp_path / "STOP"
    stop_file.write_text("stop")
    assert run_forever(loop, stop_file=stop_file) == "stop_file"
    assert client.calls == 0


def test_second_runner_cannot_lock_same_database(tmp_path):
    db = tmp_path / "runner.db"
    with _single_process_lock(db):
        with pytest.raises(OSError):
            with _single_process_lock(db):
                pass


def test_runner_once_executes_one_cycle(tmp_path):
    now = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 300_000
    client = PublicClient(_candles(now))
    loop = DemoDecisionLoop(client, ["ETH-USDT-SWAP"],
                            Store(str(tmp_path / "runner.db")), now_ms=lambda: now)
    assert run_forever(loop, stop_file=tmp_path / "STOP", once=True) == "once"
    assert client.calls == 1


def test_runner_once_reports_failed_cycle(tmp_path):
    now = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 300_000
    client = PublicClient([])
    loop = DemoDecisionLoop(client, ["ETH-USDT-SWAP"],
                            Store(str(tmp_path / "runner.db")), now_ms=lambda: now)
    assert run_forever(loop, stop_file=tmp_path / "STOP", once=True) == "single_cycle_error"


def test_daily_loss_baseline_persists_and_blocks(tmp_path):
    store = Store(str(tmp_path / "risk.db"))
    assert store.demo_daily_loss_allowed(20000, 10000)
    assert Store(str(tmp_path / "risk.db")).demo_daily_loss_allowed(20000, 9800)
    assert not store.demo_daily_loss_allowed(20000, 9700)
    assert store.demo_daily_loss_allowed(20001, 9700)


def test_demo_entry_is_once_per_bar_and_close_requires_new_bar(tmp_path, monkeypatch):
    from execution import demo_runner

    class DemoClient(PublicClient):
        demo = True
        pos = 0

        def account_config(self):
            return [{"posMode": "net_mode"}]

        def positions(self, *_):
            return ([{"instId": "ETH-USDT-SWAP", "pos": str(self.pos),
                      "posSide": "net", "markPx": "120"}] if self.pos else [])

        def pending_orders(self, *_):
            return []

        def pending_algo_orders(self, *_):
            return ([{"instId": "ETH-USDT-SWAP", "algoId": "stop1",
                      "state": "live", "side": "sell", "posSide": "net",
                      "sz": "1", "slTriggerPx": "110"}] if self.pos else [])

        def balance(self, *_):
            return [{"details": [{"ccy": "USDT", "eq": "10000",
                                  "availBal": "10000"}]}]

        def set_leverage(self, inst, leverage, mode):
            return [{"instId": inst, "lever": "1"}]

        def mark_price(self, inst):
            return [{"instId": inst, "markPx": "120", "ts": str(now[0])}]

    class Manager:
        opens = 0
        closes = 0

        def place_protected_entry(self, *args):
            self.opens += 1
            client.pos = 1
            return {"status": "protected"}

        def close_verified_position(self, *args):
            self.closes += 1
            client.pos = 0
            return {"status": "closed"}

    class Ledger:
        def mark(self, *_):
            return None

    class Notifier:
        def send(self, *_):
            return True

    now = [1_800_000_000_000 // HOUR_MS * HOUR_MS + 300_000]
    client = DemoClient(_candles(now[0]))
    manager = Manager()
    loop = DemoDecisionLoop(client, ["ETH-USDT-SWAP"],
                            Store(str(tmp_path / "runner.db")), trade=True,
                            notifier=Notifier(), ledger=Ledger(), manager=manager,
                            now_ms=lambda: now[0])
    monkeypatch.setattr(demo_runner, "audit_swap_account",
                        lambda *_args, **_kwargs: {"ETH-USDT-SWAP": {
                            "ready": True, "can_buy": True, "can_sell": True}})
    monkeypatch.setattr(demo_runner, "_available_usdt", lambda *_: 10000)
    monkeypatch.setattr(loop, "_sizing", lambda *_: SimpleNamespace(notional=100, reason="ok"))
    assert loop.run_cycle()["action"] == "opened:ETH-USDT-SWAP:buy"
    assert loop.run_cycle()["action"] == "hold"
    assert manager.opens == 1

    now[0] += HOUR_MS
    client.rows = _candles(now[0])
    original = demo_runner.generate_signals

    def neutral(*args, **kwargs):
        result = original(*args, **kwargs)
        result.loc[result.index[-1], "signal"] = 0
        return result

    monkeypatch.setattr(demo_runner, "generate_signals", neutral)
    assert loop.run_cycle()["action"] == "closed:ETH-USDT-SWAP"
    assert manager.closes == 1


def test_external_flat_position_calls_fill_reconciliation_and_stops(tmp_path):
    class FlatDemoClient:
        demo = True

        def account_config(self):
            return [{"posMode": "net_mode"}]

        def positions(self, *_):
            return []

        def pending_orders(self, *_):
            return []

        def pending_algo_orders(self, *_):
            return []

    class Manager:
        seen = None

        def reconcile_external_flat_position(self, inst, qty):
            self.seen = (inst, qty)

    class Notifier:
        def send(self, *_):
            return True

    store = Store(str(tmp_path / "runner.db"))
    store.save_position("ETH-USDT-SWAP:net", 1)
    manager = Manager()
    loop = DemoDecisionLoop(FlatDemoClient(), ["ETH-USDT-SWAP"], store, trade=True,
                            notifier=Notifier(), ledger=object(), manager=manager)
    with pytest.raises(StopTrading, match="recovery blocked"):
        loop._position_check()
    assert manager.seen == ("ETH-USDT-SWAP", 1.0)
    assert store.entry_latch()["active"]
