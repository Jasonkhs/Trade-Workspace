"""V4.01 仓位管理接入的离线行为验收。"""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from bot.config import build_runtime, load_config
from bot import orchestrator as orchestrator_module
from bot.orchestrator import TradingOrchestrator
from bot.paper_broker import ILLUSTRATIVE_SPECS, PaperBroker
from position_engine.pme.contracts import DecisionInput, Product, Verdict, load_scenario
from position_engine.pme.planner import plan
from position_engine.pme.risk import validate_batch
from execution import demo_runner
from storage.database import Store


def _paper(instrument):
    runtime = build_runtime(
        load_config(),
        {
            "mode": "paper",
            "instrument": instrument,
            "min_expected_net_return": 0.001,
        },
    )
    broker = PaperBroker(
        instruments=ILLUSTRATIVE_SPECS, initial_equity=10_000, fee_rate=0, slippage=0
    )
    broker.set_mark(instrument, 50_000 if instrument.startswith("BTC") else 2_000)
    return TradingOrchestrator(runtime, broker=broker), broker


def test_non_btc_paper_rejects_new_risk():
    orchestrator, broker = _paper("ETH-USDT-SWAP")

    orchestrator._apply_desired("ETH-USDT-SWAP", 1, 2_000)

    assert broker.position_sign("ETH-USDT-SWAP") == 0
    assert not [trade for trade in orchestrator.trade_log if trade["action"] == "open"]


def test_non_btc_paper_existing_position_can_close():
    orchestrator, broker = _paper("ETH-USDT-SWAP")
    broker.place_order(
        instId="ETH-USDT-SWAP", side="buy", sz="1", ordType="market", px="2000"
    )
    broker.place_algo_order(
        instId="ETH-USDT-SWAP",
        side="sell",
        sz="1",
        slTriggerPx="1900",
        ordType="conditional",
    )

    orchestrator._apply_desired("ETH-USDT-SWAP", 0, 2_000)

    assert broker.position_sign("ETH-USDT-SWAP") == 0
    assert any(trade["action"] == "close" for trade in orchestrator.trade_log)
    assert not broker.pending_algo_orders()


def test_perp_only_plan_and_approval_do_not_require_spot_market():
    fixture = (
        Path(__file__).resolve().parents[1]
        / "position_engine"
        / "fixtures"
        / "scenario.json"
    )
    scenario = load_scenario(fixture)
    allocation = replace(scenario.config.allocations[0], spot_weight=Decimal(0))
    decision = DecisionInput(
        decision_at=datetime.fromisoformat("2026-01-01T10:00:04Z"),
        config=replace(scenario.config, allocations=(allocation,)),
        instruments=tuple(
            row for row in scenario.instruments if row.product is Product.PERP
        ),
        markets=tuple(row for row in scenario.markets if row.product is Product.PERP),
        signal=scenario.signals[0],
        account=scenario.initial_account,
        risk=scenario.risk_snapshots[0],
    )

    result = plan(decision)
    assert len(result.intents) == 1
    assert result.intents[0].product is Product.PERP
    verdicts = validate_batch(result.target, result.intents, decision)
    assert len(verdicts) == 1
    assert verdicts[0].verdict is Verdict.ALLOW


@pytest.mark.parametrize("instrument", ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])
def test_demo_market_entry_is_blocked_without_bound_limit_order(
    tmp_path,
    monkeypatch,
    instrument,
):
    now_ms = 1_800_000_000_000
    bar_ms = now_ms // demo_runner.HOUR_MS * demo_runner.HOUR_MS - demo_runner.HOUR_MS

    class Client:
        demo = True

        def candles(self, *_args, **_kwargs):
            return []

        def balance(self, *_args):
            return [{"details": [{"ccy": "USDT", "eq": "10000", "availBal": "10000"}]}]

        def positions(self, *_args):
            return []

        def set_leverage(self, inst, *_args):
            return [{"instId": inst, "lever": "1", "sCode": "0"}]

        def mark_price(self, inst):
            return [{"instId": inst, "markPx": "2000", "ts": str(now_ms)}]

    class Manager:
        opens = 0

        def place_protected_entry(self, *_args):
            self.opens += 1
            return {"status": "protected"}

    class Notifier:
        def send(self, *_args):
            return True

    class Ledger:
        def mark(self, *_args):
            return None

    signals = pd.DataFrame(
        [{"ts": bar_ms, "signal": 1, "ema_fast": 1.01, "ema_slow": 1.0}]
    )
    monkeypatch.setattr(demo_runner, "_confirmed_bars", lambda *_args: signals)
    monkeypatch.setattr(
        demo_runner, "generate_signals", lambda *_args, **_kwargs: signals
    )
    monkeypatch.setattr(demo_runner, "_btc_ahr_veto", lambda *_args: False)
    monkeypatch.setattr(demo_runner, "_available_usdt", lambda *_args: 10_000)
    manager = Manager()
    loop = demo_runner.DemoDecisionLoop(
        Client(),
        [instrument],
        Store(str(tmp_path / "demo.db")),
        trade=True,
        notifier=Notifier(),
        ledger=Ledger(),
        manager=manager,
        now_ms=lambda: now_ms,
    )
    monkeypatch.setattr(loop, "_position_check", lambda: [])
    monkeypatch.setattr(
        loop,
        "_sizing",
        lambda *_args: type("Sizing", (), {"notional": 100, "reason": "ok"})(),
    )

    result = loop.run_cycle()

    assert result["action"] == "hold"
    assert manager.opens == 0
    assert result["instruments"][instrument]["skip"] == (
        "v4.01_pme_limit_execution_unavailable"
    )


def test_paper_execution_cannot_exceed_approved_limit(monkeypatch):
    orchestrator, broker = _paper("BTC-USDT-SWAP")
    approved = SimpleNamespace(quantity=Decimal("1"), limit_price=Decimal("49000"))
    monkeypatch.setattr(
        orchestrator_module, "approved_paper_entry", lambda *_args: (approved, "ok")
    )

    orchestrator._open_position("BTC-USDT-SWAP", "buy", 50_000)

    assert broker.position_sign("BTC-USDT-SWAP") == 0
