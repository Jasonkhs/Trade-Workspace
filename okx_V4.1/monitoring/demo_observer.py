"""在 OKX 模拟盘运行限时策略循环，并逐周期记录账户权益与盈亏。"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import time

from execution.demo_runner import DemoDecisionLoop, _single_process_lock, run_forever
from execution.notification_factory import configured_telegram_notifier
from execution.okx_client import OKXClient
from execution.order_manager import OrderManager
from storage.database import Store
from storage.trade_ledger import TradeLedger


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def account_snapshot(client, ledger, initial_equity: Decimal) -> dict[str, str]:
    """读取 Demo 账户和本地账本，返回不含凭据的单次权益记录。"""
    details = [detail for account in client.balance("USDT")
               for detail in account.get("details", []) if detail.get("ccy") == "USDT"]
    if len(details) != 1:
        raise RuntimeError("USDT balance is missing or ambiguous")
    equity = Decimal(str(details[0]["eq"]))
    available = Decimal(str(details[0]["availBal"]))
    if not equity.is_finite() or not available.is_finite():
        raise RuntimeError("USDT balance is not finite")
    positions = client.positions("SWAP")
    ledger_totals = ledger.snapshot()["totals"]
    profit = equity - initial_equity
    return {
        "time_utc": _utc_now(),
        "equity_usdt": str(equity),
        "available_usdt": str(available),
        "profit_usdt": str(profit),
        "return_pct": str(profit / initial_equity * 100),
        "btc_contracts": str(sum(
            (Decimal(str(row.get("pos") or 0)) for row in positions
             if row.get("instId") == "BTC-USDT-SWAP"), Decimal("0"))),
        "ledger_realized_usdt": str(ledger_totals["realized_pnl"]),
        "ledger_unrealized_usdt": str(ledger_totals["unrealized_pnl"]),
        "ledger_fees_usdt": str(ledger_totals["total_fees"]),
        "ledger_funding_usdt": str(ledger_totals["total_funding_fees"]),
    }


def _append_snapshot(path: Path, row: dict[str, str]) -> None:
    """每次完整写入一行，便于运行中查看和结束后复盘。"""
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(row))
        if handle.tell() == 0:
            writer.writeheader()
        writer.writerow(row)
        handle.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--stop-file", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--initial-equity", type=Decimal, required=True)
    parser.add_argument("--hours", type=float, default=12.0)
    args = parser.parse_args(argv)
    if args.hours < 12 or not args.initial_equity.is_finite() or args.initial_equity <= 0:
        parser.error("hours must be >= 12 and initial-equity must be positive and finite")
    if args.stop_file.exists() or args.output_dir.exists():
        parser.error("stop file or output directory already exists")

    client = OKXClient.from_demo_env()
    notifier = configured_telegram_notifier()
    store = Store(str(args.db))
    ledger = TradeLedger(str(args.db))
    manager = OrderManager(client, notifier=notifier, store=store, ledger=ledger)
    loop = DemoDecisionLoop(client, ["BTC-USDT-SWAP"], store, trade=True,
                            notifier=notifier, ledger=ledger, manager=manager)
    args.output_dir.mkdir(parents=True)
    csv_path = args.output_dir / "equity.csv"
    status_path = args.output_dir / "status.json"
    started = _utc_now()
    deadline = time.monotonic() + args.hours * 3600

    original_cycle = loop.run_cycle

    def observed_cycle():
        result = original_cycle()
        _append_snapshot(csv_path, account_snapshot(client, ledger, args.initial_equity))
        return result

    def bounded_sleep(seconds):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            args.stop_file.write_text("12-hour observation complete\n", encoding="utf-8")
            return
        time.sleep(min(seconds, remaining))

    loop.run_cycle = observed_cycle
    with _single_process_lock(args.db):
        reason = run_forever(loop, stop_file=args.stop_file, sleep=bounded_sleep)
    status_path.write_text(json.dumps({
        "started_utc": started, "ended_utc": _utc_now(), "reason": reason,
        "initial_equity_usdt": str(args.initial_equity),
        "snapshot_file": str(csv_path),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if reason == "stop_file" else 2


if __name__ == "__main__":
    raise SystemExit(main())
