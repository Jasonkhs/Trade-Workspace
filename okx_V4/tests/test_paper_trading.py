"""Tests for the phase-1 paper-trading orchestration layer.

All tests are deterministic and network-free. They never import requests or
the live OKX client.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from bot.config import load_config, build_runtime, parse_bar_interval
from bot.orchestrator import TradingOrchestrator
from bot.paper_broker import PaperBroker, ILLUSTRATIVE_SPECS
from bot.safety import SafetyPolicy
from storage.database import Store


def _cfg(overrides=None):
    return build_runtime(load_config(), overrides)


def _trend_bars(n=120, base=100.0, step=1.0):
    """Strictly rising bars: the EMA strategy should hold one long position."""
    rows = []
    for i in range(n):
        close = base + step * i
        rows.append({
            "ts": i * 3_600_000,
            "open": close - step * 0.5,
            "high": close + step,
            "low": close - step,
            "close": close,
            "volume": 100.0,
        })
    return rows


def test_config_loader_reads_existing_yaml():
    cfg = load_config()
    assert cfg["settings"]["app"]["environment"] == "demo"
    assert "BTC-USDT-SWAP" in cfg["settings"]["universe"]["instruments"]
    assert cfg["risk"]["risk"]["max_daily_loss_equity_pct"] == 0.03
    assert cfg["exchange"]["exchange"]["demo"] is True
    assert cfg["monitoring"]["monitoring"]["market_stale_after_seconds"] == 120


def test_bar_interval_parser():
    assert parse_bar_interval("1H") == 3_600_000
    assert parse_bar_interval("5m") == 300_000
    assert parse_bar_interval("1D") == 86_400_000
    try:
        parse_bar_interval("1X")
        assert False
    except ValueError:
        pass


def test_runtime_fail_closed_defaults():
    rt = _cfg()
    assert rt.mode == "paper"
    assert rt.live_trading_enabled is False
    assert rt.min_expected_net_return == 0.0
    assert rt.instrument == "BTC-USDT-SWAP"
    assert rt.bar_interval_ms == 3_600_000


def test_runtime_rejects_nonfinite_risk_and_out_of_range_leverage():
    import pytest
    with pytest.raises(ValueError, match="risk_pct"):
        _cfg({"risk_pct": float("nan")})
    with pytest.raises(ValueError, match="leverage_cap"):
        _cfg({"leverage_cap": 51})
    assert _cfg({"leverage_cap": 1}).leverage_cap == 1


def test_runtime_reads_strategy_and_account_defaults_from_yaml():
    config = load_config()
    config["settings"]["strategy"]["name"] = "factor"
    config["settings"]["strategy"]["min_expected_net_return"] = 0.002
    config["settings"]["account"]["demo_initial_equity"] = 12_345
    rt = build_runtime(config)
    assert rt.strategy == "factor"
    assert rt.min_expected_net_return == 0.002
    assert rt.initial_equity == 12_345


def test_live_mode_refused():
    try:
        _cfg({"mode": "live"})
        assert False
    except ValueError as exc:
        assert "live" in str(exc)
    try:
        _cfg({"live_trading_enabled": True})
        assert False
    except ValueError:
        pass


def test_paper_broker_market_fill_and_pnl():
    broker = PaperBroker(instruments=ILLUSTRATIVE_SPECS, initial_equity=10000)
    broker.set_mark("BTC-USDT-SWAP", 50000)
    order = broker.place_order(
        instId="BTC-USDT-SWAP", side="buy", sz="1", ordType="market", px="50000", clOrdId="c1"
    )[0]
    assert order["state"] == "filled"
    assert broker.position_sign("BTC-USDT-SWAP") == 1
    broker.set_mark("BTC-USDT-SWAP", 51000)
    broker.close_position("BTC-USDT-SWAP")
    assert broker.position_sign("BTC-USDT-SWAP") == 0
    assert broker.realized_pnl > 0


def test_paper_broker_lot_precision_rejects_below_minimum():
    broker = PaperBroker(instruments=ILLUSTRATIVE_SPECS)
    rules = broker.rules("DOGE-USDT-SWAP")
    assert rules.contracts_for_notional(1, 0.1) == 0


def test_paper_broker_stop_triggers_intra_bar():
    broker = PaperBroker(instruments=ILLUSTRATIVE_SPECS, fee_rate=0, slippage=0)
    broker.set_mark("BTC-USDT-SWAP", 50000)
    broker.place_order(instId="BTC-USDT-SWAP", side="buy", sz="1", ordType="market", px="50000")
    algo = broker.place_algo_order(
        instId="BTC-USDT-SWAP", side="sell", sz="1", slTriggerPx="49000", ordType="conditional"
    )[0]
    assert broker.position_sign("BTC-USDT-SWAP") == 1
    triggered = broker.trigger_stops("BTC-USDT-SWAP", {"high": 50050, "low": 48900})
    assert triggered
    assert broker.position_sign("BTC-USDT-SWAP") == 0
    assert broker.algo_orders[algo["algoId"]]["state"] == "triggered"
    assert broker.realized_pnl < 0


def test_reversing_position_cancels_old_protective_stop():
    rt = _cfg({"strategy": "ema", "min_expected_net_return": 0.001})
    broker = PaperBroker(instruments=ILLUSTRATIVE_SPECS, fee_rate=0, slippage=0)
    inst = "BTC-USDT-SWAP"
    broker.set_mark(inst, 50_000)
    broker.place_order(instId=inst, side="buy", sz="1", ordType="market", px="50000")
    old_stop = broker.place_algo_order(
        instId=inst, side="sell", sz="1", slTriggerPx="49000", ordType="conditional",
    )[0]
    orchestrator = TradingOrchestrator(rt, broker=broker)

    orchestrator._apply_desired(inst, -1, 50_000)
    assert broker.position_sign(inst) == -1
    assert broker.algo_orders[old_stop["algoId"]]["state"] == "canceled"

    broker.trigger_stops(inst, {"high": 50_000, "low": 48_900})
    assert broker.position_sign(inst) == -1


def test_stop_losses_count_toward_consecutive_loss_kill_switch():
    rt = _cfg({"strategy": "ema", "min_expected_net_return": 0.001})
    rt.max_consecutive_losses = 2
    broker = PaperBroker(instruments=ILLUSTRATIVE_SPECS, fee_rate=0, slippage=0)
    inst = "BTC-USDT-SWAP"
    orchestrator = TradingOrchestrator(rt, broker=broker)

    def open_long_with_stop():
        broker.set_mark(inst, 50_000)
        broker.place_order(instId=inst, side="buy", sz="1", ordType="market", px="50000")
        broker.place_algo_order(
            instId=inst, side="sell", sz="1", slTriggerPx="49000", ordType="conditional",
        )

    def bar(ts):
        return {
            "ts": ts, "open": 50_000, "high": 50_000, "low": 48_900,
            "close": 49_000, "volume": 100,
        }

    open_long_with_stop()
    orchestrator.pending[inst] = 1
    orchestrator._step(bar(0))
    assert orchestrator.safety.consecutive_losses == 1
    assert orchestrator.trade_log[-1]["action"] == "stop"

    # A neutral signal clears the post-stop same-direction re-entry block.
    orchestrator.pending[inst] = 0
    orchestrator._step(bar(3_600_000))
    open_long_with_stop()
    orchestrator.pending[inst] = 1
    orchestrator._step(bar(7_200_000))
    assert orchestrator.safety.consecutive_losses == 2
    assert orchestrator.safety.kill.active
    assert orchestrator.safety.kill.reason == "consecutive_losses_limit"


def test_orchestrator_ema_end_to_end(tmp_path):
    rt = _cfg({
        "strategy": "ema",
        "min_expected_net_return": 0.001,
        "ema_fast": 2,
        "ema_slow": 5,
    })
    store = Store(str(tmp_path / "db.db"))
    report = TradingOrchestrator(rt, store=store).run(_trend_bars())
    assert report["bars"] == 120
    assert report["broker"]["trade_count"] == 0  # the open position has not closed
    assert any(trade["action"] == "open" for trade in report["trades"])
    assert report["broker"]["positions"]["BTC-USDT-SWAP"] > 0
    assert report["final_equity"] > rt.initial_equity
    assert report["reconciliation_mismatches"] == []
    snapshot = store.load_snapshot()
    assert snapshot["positions"]["BTC-USDT-SWAP"] > 0
    assert snapshot["algo_orders"]


def test_orchestrator_fail_closed_without_expected_return(tmp_path):
    rt = _cfg({"strategy": "ema", "min_expected_net_return": 0.0, "ema_fast": 2, "ema_slow": 5})
    store = Store(str(tmp_path / "db.db"))
    report = TradingOrchestrator(rt, store=store).run(_trend_bars())
    assert report["broker"]["trade_count"] == 0
    assert report["broker"]["positions"] == {}
    assert report["blocked"] is not None


def test_orchestrator_fail_closed_on_stale_persisted_state(tmp_path):
    rt = _cfg({"strategy": "ema", "min_expected_net_return": 0.001, "ema_fast": 2, "ema_slow": 5})
    store = Store(str(tmp_path / "db.db"))
    store.save_position("BTC-USDT-SWAP", 1.0)
    report = TradingOrchestrator(rt, store=store).run(_trend_bars())
    assert report["kill_switch_active"]
    assert report["kill_switch_reason"] == "stale_persisted_state"
    assert report["broker"]["trade_count"] == 0


def test_orchestrator_factor_strategy_runs_without_crashing(tmp_path):
    rt = _cfg({
        "strategy": "factor",
        "min_expected_net_return": 0.001,
    })
    rt.ic_lookback_bars = 20
    rt.min_ic_observations = 10
    rt.alpha_horizon_bars = 2
    store = Store(str(tmp_path / "db.db"))
    report = TradingOrchestrator(rt, store=store).run(_trend_bars(200))
    assert report["bars"] == 200
    assert report["strategy"] == "factor"


def test_safety_daily_loss_and_consecutive_losses():
    policy = SafetyPolicy(max_daily_loss_pct=0.03, max_consecutive_losses=2)
    policy.set_day_start_equity(10000)
    assert not policy.check_daily_loss(9000)
    assert policy.block_reason() == ("kill_switch", "daily_loss_limit")

    policy2 = SafetyPolicy(max_consecutive_losses=2)
    policy2.on_trade_closed(-1)
    assert policy2.allowed()
    policy2.on_trade_closed(-1)
    assert not policy2.allowed()
    assert policy2.block_reason()[1] == "consecutive_losses_limit"


def test_bot_package_has_no_network_imports():
    bot_dir = Path(__file__).resolve().parent.parent / "bot"
    forbidden = ("import requests", "from requests", "okx_client", "OKXClient", "TelegramNotifier")
    for py in bot_dir.glob("*.py"):
        source = py.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in source, f"{py.name} contains forbidden token: {token}"


def test_paper_entry_and_close_alerts_follow_confirmed_fills():
    class Capture:
        def __init__(self):
            self.messages = []

        def send(self, message):
            self.messages.append(message)
            return True

    rt = _cfg({"strategy": "ema", "min_expected_net_return": 0.001})
    broker = PaperBroker(instruments=ILLUSTRATIVE_SPECS, fee_rate=0, slippage=0)
    capture = Capture()
    trader = TradingOrchestrator(rt, broker=broker, notifier=capture)
    inst = rt.instrument
    broker.set_mark(inst, 50_000)
    trader._open_position(inst, "buy", 50_000)
    assert len(capture.messages) == 1
    assert "paper entry" in capture.messages[0]
    trader._apply_desired(inst, 0, 50_000)
    assert len(capture.messages) == 2
    assert "paper close" in capture.messages[1]
    assert "net PnL" in capture.messages[1]


def test_paper_stop_alert_follows_stop_fill():
    class Capture:
        def __init__(self):
            self.messages = []

        def send(self, message):
            self.messages.append(message)

    rt = _cfg({"strategy": "ema", "min_expected_net_return": 0.001})
    broker = PaperBroker(instruments=ILLUSTRATIVE_SPECS, fee_rate=0, slippage=0)
    capture = Capture()
    trader = TradingOrchestrator(rt, broker=broker, notifier=capture)
    inst = rt.instrument
    broker.set_mark(inst, 50_000)
    trader._open_position(inst, "buy", 50_000)
    stop = float(broker.pending_algo_orders()[0]["slTriggerPx"])
    trader.pending[inst] = 1
    trader._step({"ts": 0, "open": 50_000, "high": 50_000,
                  "low": stop - 1, "close": stop, "volume": 100})
    assert any("paper stop close" in msg and "net PnL" in msg
               for msg in capture.messages)


def test_reversal_refuses_unconfirmed_stop_cancel():
    class AmbiguousCancelBroker(PaperBroker):
        def cancel_algo_order(self, items):
            return [{} for _ in items]

    rt = _cfg({"strategy": "ema", "min_expected_net_return": 0.001})
    broker = AmbiguousCancelBroker(instruments=ILLUSTRATIVE_SPECS)
    inst = rt.instrument
    broker.set_mark(inst, 50_000)
    broker.place_order(instId=inst, side="buy", sz="1", px="50000")
    broker.place_algo_order(instId=inst, side="sell", sz="1",
                            slTriggerPx="49000", ordType="conditional")
    trader = TradingOrchestrator(rt, broker=broker)
    import pytest
    with pytest.raises(RuntimeError, match="failed to cancel"):
        trader._apply_desired(inst, -1, 50_000)
    assert broker.position_sign(inst) == 1


def test_reversal_refuses_unconfirmed_close():
    class AmbiguousCloseBroker(PaperBroker):
        def close_position(self, inst_id, mgn_mode="isolated", pos_side=None):
            return [{"instId": inst_id, "state": "unknown"}]

    rt = _cfg({"strategy": "ema", "min_expected_net_return": 0.001})
    broker = AmbiguousCloseBroker(instruments=ILLUSTRATIVE_SPECS)
    inst = rt.instrument
    broker.set_mark(inst, 50_000)
    broker.place_order(instId=inst, side="buy", sz="1", px="50000")
    broker.place_algo_order(instId=inst, side="sell", sz="1",
                            slTriggerPx="49000", ordType="conditional")
    trader = TradingOrchestrator(rt, broker=broker)
    trader._apply_desired(inst, -1, 50_000)
    assert broker.position_sign(inst) == 1
    assert trader.safety.kill.active
    assert trader.safety.kill.reason == "close_unconfirmed"
