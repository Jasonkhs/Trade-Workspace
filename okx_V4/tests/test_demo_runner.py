"""Network-free tests for the five-minute decision scheduler."""

import os
import sys
from decimal import Decimal
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from execution.demo_runner import (DemoDecisionLoop, HOUR_MS, StopTrading, _confirmed_bars,
                                   _fresh_mark, _single_process_lock, run_forever)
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


@pytest.mark.parametrize(
    "outcome", ["filled", "canceled", "uncertain", "approval_denied", "approval_retry", "liquidity_pending"]
)
def test_automatic_demo_uses_live_bars_and_records_entry_once(tmp_path, monkeypatch, outcome):
    from execution import demo_runner

    now = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 60_000
    position = []
    client = SimpleNamespace(
        demo=True,
        balance=lambda *_: [{"details": [{"ccy": "USDT", "eq": "5000"}]}],
        mark_price=lambda inst: [{"instId": inst, "markPx": "120", "ts": str(now)}],
    )
    instrument = "BTC-USDT-SWAP"
    quote = {"last": "120"}
    live_market = SimpleNamespace(
        candles=lambda supplied_client, inst: _candles(now),
        latest_intrabar=lambda inst: quote,
    )
    store = Store(str(tmp_path / "auto.db"))
    captured = []
    manager = SimpleNamespace(
        get_rules=lambda inst: SimpleNamespace(ct_val=Decimal("0.01")),
        _record_entry_fills=lambda *args: captured.append(args),
    )
    ledger = SimpleNamespace(mark=lambda *_: None)
    loop = DemoDecisionLoop(
        client, [instrument], store, trade=True, notifier=object(), ledger=ledger,
        manager=manager, now_ms=lambda: now, live_market=live_market, automatic_entry=True,
    )
    monkeypatch.setattr(loop, "_position_check", lambda: position)
    monkeypatch.setattr(demo_runner, "_btc_ahr_veto", lambda *_: False)
    intent = SimpleNamespace(quantity=Decimal("1"), limit_price=Decimal("120"))
    verdict = object()
    approvals, submissions = [], []

    class DemoApprovalDenied(ValueError):
        pass

    class DemoLiquidityPending(ValueError):
        pass

    def approve(*args):
        approvals.append(args)
        if outcome == "approval_denied":
            raise DemoApprovalDenied("no approved entry")
        if outcome == "approval_retry" and len(approvals) == 1:
            raise ValueError("book temporarily unavailable")
        if outcome == "liquidity_pending" and len(approvals) == 1:
            raise DemoLiquidityPending("no executable ask size")
        return intent, verdict, Decimal("118"), Decimal("0.1")

    def submit(*args, **kwargs):
        submissions.append((args, kwargs))
        assert store.load_snapshot()["orders"]["pme1"]["state"] == "submitting"
        if outcome == "uncertain":
            raise RuntimeError("exchange state unknown")
        if outcome == "filled":
            position.append({"instId": instrument, "pos": "1", "posSide": "net"})
        status = "canceled" if outcome in {"approval_retry", "liquidity_pending"} else outcome
        return {"status": status, "cl_ord_id": "pme1", "algo_id": "stop1", "stop": {}}

    monkeypatch.setitem(
        sys.modules, "execution.demo_approval",
        SimpleNamespace(
            approve_demo_entry=approve, DemoApprovalDenied=DemoApprovalDenied,
            DemoLiquidityPending=DemoLiquidityPending,
        ),
    )
    monkeypatch.setitem(
        sys.modules, "execution.demo_pme_orders",
        SimpleNamespace(entry_client_order_id=lambda intent: "pme1", submit_approved_entry=submit),
    )
    if outcome == "uncertain":
        with pytest.raises(StopTrading, match="demo_pme_entry_uncertain"):
            loop.run_cycle()
        assert store.entry_latch()["reason"] == "unknown_order_intent"
        assert "pme1" in store.unknown_intents()
    else:
        if outcome == "approval_retry":
            with pytest.raises(ValueError, match="temporarily unavailable"):
                loop.run_cycle()
            assert store.last_decision_bar(instrument) is None
        if outcome == "liquidity_pending":
            pending = loop.run_cycle()
            assert pending["instruments"][instrument]["entry_status"] == "waiting_for_liquidity"
            assert store.last_decision_bar(instrument) is None
        result = loop.run_cycle()
        assert result["instruments"][instrument]["live_quote"] == quote
        expected = {
            "approval_denied": "pme_not_approved", "approval_retry": "canceled",
            "liquidity_pending": "canceled",
        }
        assert result["instruments"][instrument]["entry_status"] == expected.get(outcome, outcome)
        assert loop.run_cycle()["instruments"][instrument]["new_bar"] is False
        assert not store.entry_latch()
        if outcome == "filled":
            assert result["action"] == f"opened:{instrument}"
            assert store.load_snapshot()["positions"] == {f"{instrument}:net": 1}
            assert len(captured) == 1
    assert approvals == [(client, "long", now // HOUR_MS * HOUR_MS - HOUR_MS)] * (
        2 if outcome in {"approval_retry", "liquidity_pending"} else 1
    )
    assert len(submissions) == (0 if outcome == "approval_denied" else 1)


def test_demo_auto_recovery_cannot_treat_failed_positions_as_flat(tmp_path):
    client = SimpleNamespace(demo=True, account_config=lambda: [{}], positions=lambda _: None,
                             pending_orders=lambda _: [], pending_algo_orders=lambda _: [])
    store = Store(str(tmp_path / "auto.db"))
    instrument = "BTC-USDT-SWAP"
    store.save_position(f"{instrument}:net", 1)
    loop = DemoDecisionLoop(
        client, [instrument], store, trade=True, notifier=object(), ledger=object(),
        manager=object(), live_market=object(), automatic_entry=True,
    )
    with pytest.raises(RuntimeError, match="exchange snapshot unavailable"):
        loop._position_check()
    assert store.load_snapshot()["positions"] == {f"{instrument}:net": 1}
    assert not store.entry_latch()


def test_auto_exit_retries_when_mark_is_temporarily_unavailable(tmp_path, monkeypatch):
    from execution import demo_runner

    instrument = "BTC-USDT-SWAP"
    now = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 60_000
    mark = [{"instId": instrument, "markPx": "120", "ts": str(now)}]
    responses = [[], mark, mark]
    client = SimpleNamespace(
        demo=True,
        balance=lambda *_: [{"details": [{"ccy": "USDT", "eq": "5000"}]}],
        mark_price=lambda inst: responses.pop(0),
    )
    store = Store(str(tmp_path / "auto.db"))
    closes = []

    def close(inst, px, *, before_submit):
        assert before_submit()
        closes.append((inst, px))
        return {"status": "closed"}

    loop = DemoDecisionLoop(
        client, [instrument], store, trade=True, notifier=object(),
        ledger=SimpleNamespace(mark=lambda *_: None),
        manager=SimpleNamespace(close_verified_position=close),
        now_ms=lambda: now,
        live_market=SimpleNamespace(candles=lambda *_: _candles(now), latest_intrabar=lambda _: None),
        automatic_entry=True,
    )
    monkeypatch.setattr(demo_runner, "_btc_ahr_veto", lambda *_: False)
    monkeypatch.setattr(
        loop, "_position_check", lambda: [{"instId": instrument, "posSide": "net", "pos": "-1"}]
    )
    with pytest.raises(RuntimeError, match="exit mark price unavailable"):
        loop.run_cycle()
    assert store.last_decision_bar(instrument) is None
    assert loop.run_cycle()["action"] == f"closed:{instrument}"
    assert closes == [(instrument, 120.0)]


def test_fresh_mark_validates_against_response_arrival_time():
    start = 1_800_000_000_000
    late = start + 12_000

    def client(ts):
        return SimpleNamespace(
            mark_price=lambda inst: [{"instId": inst, "markPx": "120", "ts": str(ts)}]
        )

    # 决策周期已运行 12 秒：回包时间相对周期开始是“未来”，相对到达时刻仍然新鲜。
    assert _fresh_mark(client(late), "BTC-USDT-SWAP", lambda: late) == (120.0, late)
    with pytest.raises(StopTrading, match="invalid or stale"):
        _fresh_mark(client(start - 400_000), "BTC-USDT-SWAP", lambda: start)


def test_auto_cycle_longer_than_ten_seconds_closes_with_late_mark_response(tmp_path, monkeypatch):
    from execution import demo_runner

    instrument = "BTC-USDT-SWAP"
    start = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 60_000
    clock = [start]

    def mark_price(inst):
        clock[0] += 12_000  # 行情请求耗时超过 10 秒的 future-skew 允许值
        return [{"instId": inst, "markPx": "120", "ts": str(clock[0])}]

    client = SimpleNamespace(
        demo=True,
        balance=lambda *_: [{"details": [{"ccy": "USDT", "eq": "5000"}]}],
        mark_price=mark_price,
    )
    closes, marks = [], []

    def close(inst, px, *, before_submit):
        assert before_submit()
        closes.append((inst, px))
        return {"status": "closed"}

    loop = DemoDecisionLoop(
        client, [instrument], Store(str(tmp_path / "auto.db")), trade=True, notifier=object(),
        ledger=SimpleNamespace(mark=lambda *args: marks.append(args)),
        manager=SimpleNamespace(close_verified_position=close),
        now_ms=lambda: clock[0],
        live_market=SimpleNamespace(candles=lambda *_: _candles(start),
                                    latest_intrabar=lambda _: None),
        automatic_entry=True,
    )
    monkeypatch.setattr(demo_runner, "_btc_ahr_veto", lambda *_: False)
    monkeypatch.setattr(loop, "_position_check",
                        lambda: [{"instId": instrument, "posSide": "net", "pos": "-1"}])

    result = loop.run_cycle()
    assert result["action"] == f"closed:{instrument}"
    assert closes == [(instrument, 120.0)]
    assert marks == [(instrument, 120.0, clock[0])]
    assert clock[0] - start > 10_000


@pytest.mark.parametrize("automatic", [True, False])
def test_position_valuation_failure_is_retryable_only_in_auto_mode(tmp_path, monkeypatch, automatic):
    from execution import demo_runner

    instrument = "BTC-USDT-SWAP"
    start = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 60_000
    client = SimpleNamespace(
        demo=True,
        balance=lambda *_: [{"details": [{"ccy": "USDT", "eq": "5000"}]}],
        mark_price=lambda inst: [{"instId": inst, "markPx": "120", "ts": str(start - 400_000)}],
        candles=lambda inst, bar="1H", limit=200: _candles(start),
    )
    loop = DemoDecisionLoop(
        client, [instrument], Store(str(tmp_path / "runner.db")), trade=True, notifier=object(),
        ledger=SimpleNamespace(mark=lambda *_: None), manager=SimpleNamespace(),
        now_ms=lambda: start,
        live_market=(SimpleNamespace(candles=lambda *_: _candles(start),
                                     latest_intrabar=lambda _: None) if automatic else None),
        automatic_entry=automatic,
    )
    monkeypatch.setattr(demo_runner, "_btc_ahr_veto", lambda *_: False)
    monkeypatch.setattr(loop, "_position_check",
                        lambda: [{"instId": instrument, "posSide": "net", "pos": "1"}])
    if automatic:
        with pytest.raises(RuntimeError, match="position mark price unavailable") as info:
            loop.run_cycle()
        assert type(info.value) is RuntimeError
    else:
        with pytest.raises(StopTrading, match="invalid or stale"):
            loop.run_cycle()


def test_auto_position_valuation_failure_retries_three_times(tmp_path, monkeypatch):
    from execution import demo_runner

    instrument = "BTC-USDT-SWAP"
    start = 1_800_000_000_000 // HOUR_MS * HOUR_MS + 60_000
    client = SimpleNamespace(
        demo=True,
        balance=lambda *_: [{"details": [{"ccy": "USDT", "eq": "5000"}]}],
        mark_price=lambda inst: [{"instId": inst, "markPx": "120", "ts": str(start - 400_000)}],
    )
    store = Store(str(tmp_path / "runner.db"))
    loop = DemoDecisionLoop(
        client, [instrument], store, trade=True,
        notifier=SimpleNamespace(send=lambda _: True),
        ledger=SimpleNamespace(mark=lambda *_: None), manager=SimpleNamespace(),
        now_ms=lambda: start,
        live_market=SimpleNamespace(candles=lambda *_: _candles(start),
                                    latest_intrabar=lambda _: None),
        automatic_entry=True,
    )
    monkeypatch.setattr(demo_runner, "_btc_ahr_veto", lambda *_: False)
    monkeypatch.setattr(loop, "_position_check",
                        lambda: [{"instId": instrument, "posSide": "net", "pos": "1"}])
    calls = []
    original = loop.run_cycle
    monkeypatch.setattr(loop, "run_cycle", lambda: (calls.append(1), original())[1])
    tick = [0]

    def monotonic():
        tick[0] += 1000
        return tick[0]

    assert run_forever(loop, stop_file=tmp_path / "STOP", sleep=lambda _: None,
                       monotonic=monotonic) == "repeated_errors"
    assert len(calls) == 3
    assert store.entry_latch()["reason"] == "demo_loop_repeated_errors"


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
    first = loop.run_cycle()
    assert first["action"] == "hold"
    assert first["instruments"]["ETH-USDT-SWAP"]["skip"] == "v4.01_pme_limit_execution_unavailable"
    assert loop.run_cycle()["action"] == "hold"
    assert manager.opens == 0

    # V4.01 暂停新开仓；已有非 BTC 仓位仍须能够按新信号退出。
    client.pos = 1
    loop.store.sync_positions({"ETH-USDT-SWAP:net": 1})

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
