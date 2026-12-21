"""Command-line entry for the phase-1 paper-trading harness.

Run with: python -m bot. This is deterministic and network-free: it never
contacts OKX and refuses live mode.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from storage.database import Store

from .config import load_config, build_runtime
from .data import synthetic_ohlcv, load_ohlcv_csv
from .orchestrator import TradingOrchestrator
from .paper_broker import PaperBroker, ILLUSTRATIVE_SPECS


def _build_parser():
    parser = argparse.ArgumentParser(
        description="Phase-1 paper trading harness (network-free, fail-closed)",
    )
    parser.add_argument("--config-dir", default=None, help="directory holding the four YAML config files")
    parser.add_argument("--data", help="OHLCV CSV path with ts,open,high,low,close,volume")
    parser.add_argument("--instrument", default=None)
    parser.add_argument("--strategy", choices=("ema", "factor"), default=None)
    parser.add_argument("--mode", choices=("paper", "demo"), default="paper",
                        help="demo is a documented flag; phase 1 still runs network-free paper")
    parser.add_argument("--bars", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--db", default="paper_trading.db")
    parser.add_argument("--initial-equity", type=float, default=None)
    parser.add_argument("--fee", type=float, default=None)
    parser.add_argument("--slippage", type=float, default=None)
    parser.add_argument("--stop-distance-pct", type=float, default=None)
    parser.add_argument("--risk-pct", type=float, default=None)
    parser.add_argument("--expected-net-return-pct", type=float, default=None,
                        help="assumed expected net return; 0 (default) blocks all entries (fail-closed)")
    parser.add_argument("--ema-fast", type=int, default=None)
    parser.add_argument("--ema-slow", type=int, default=None)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--telegram-alerts", action="store_true",
                        help="send paper fill and close alerts to the configured Telegram chat")
    return parser


def main(argv=None):
    args = _build_parser().parse_args(argv)
    config = load_config(args.config_dir)
    overrides = {"mode": args.mode}
    if args.instrument:
        overrides["instrument"] = args.instrument
    if args.strategy:
        overrides["strategy"] = args.strategy
    if args.initial_equity is not None:
        overrides["initial_equity"] = args.initial_equity
    if args.fee is not None:
        overrides["fee_rate"] = args.fee
    if args.slippage is not None:
        overrides["slippage"] = args.slippage
    if args.stop_distance_pct is not None:
        overrides["stop_distance_pct"] = args.stop_distance_pct
    if args.risk_pct is not None:
        overrides["risk_pct"] = args.risk_pct
    if args.expected_net_return_pct is not None:
        overrides["min_expected_net_return"] = args.expected_net_return_pct
    if args.ema_fast is not None:
        overrides["ema_fast"] = args.ema_fast
    if args.ema_slow is not None:
        overrides["ema_slow"] = args.ema_slow

    runtime = build_runtime(config, overrides)

    if args.mode == "demo":
        print("WARNING: demo mode in phase 1 is still network-free paper simulation; "
              "no OKX Demo API key or order is ever used.")
    if runtime.strategy == "factor":
        print("NOTE: factor strategy recomputes point-in-time signals each bar and is "
              "batch-oriented; prefer --strategy ema for a quick run.")

    if args.data:
        frame = load_ohlcv_csv(
            args.data, expected_interval_ms=runtime.bar_interval_ms,
            require_contiguous=True,
        )
        bars = frame.to_dict("records")
    else:
        bars = synthetic_ohlcv(
            args.bars, args.seed, runtime.bar_interval_ms,
        ).to_dict("records")

    db_path = Path(args.db)
    if db_path.parent != Path("."):
        db_path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(str(db_path))

    notifier = None
    if args.telegram_alerts:
        from execution.notification_factory import configured_telegram_notifier
        notifier = configured_telegram_notifier()
    orchestrator = TradingOrchestrator(
        runtime,
        broker=PaperBroker(
            instruments=ILLUSTRATIVE_SPECS,
            initial_equity=runtime.initial_equity,
            fee_rate=runtime.fee_rate,
            slippage=runtime.slippage,
            margin_mode=runtime.margin_mode,
            position_mode=runtime.position_mode,
        ),
        store=store,
        notifier=notifier,
    )
    report = orchestrator.run(bars)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        _print_report(report)
    return 0


def _print_report(report):
    broker = report["broker"]
    print(f"mode={report['mode']} strategy={report['strategy']} instrument={report['instrument']}")
    print(f"bars={report['bars']} final_equity={report['final_equity']:.2f}")
    print(f"trades={broker['trade_count']} wins={broker['winning_trades']} "
          f"losses={broker['losing_trades']} realized_pnl={broker['realized_pnl']:.4f}")
    print(f"positions={broker['positions']}")
    if report["kill_switch_active"]:
        print(f"KILL SWITCH ACTIVE: {report['kill_switch_reason']}")
    if report["blocked"]:
        print(f"blocked={report['blocked']}")
    if report["reconciliation_mismatches"]:
        print(f"reconciliation_mismatches={report['reconciliation_mismatches']}")
    if report["mode"] != "paper":
        print("WARNING: this run was network-free paper simulation only.")
    if broker["trade_count"] == 0 and not report["kill_switch_active"]:
        print("NOTE: no trades. This is the fail-closed default when "
              "expected_net_return <= 0 or no signal matured; pass "
              "--expected-net-return-pct with a positive value to exercise fills.")
