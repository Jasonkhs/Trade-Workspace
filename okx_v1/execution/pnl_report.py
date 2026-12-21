"""Read-only order ledger report; optionally refresh live OKX mark prices."""
from __future__ import annotations

import argparse
import json
from decimal import Decimal

from execution.okx_client import OKXClient
from storage.trade_ledger import TradeLedger


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="storage/quant_trading.db")
    parser.add_argument("--refresh-marks", action="store_true")
    args = parser.parse_args()
    ledger = TradeLedger(args.db)
    if args.refresh_marks:
        client = OKXClient()
        with ledger.connect() as db:
            open_instruments = [inst for inst, size in db.execute(
                "SELECT instrument,size FROM ledger_positions") if Decimal(size) != 0]
        for inst in open_instruments:
            rows = client.mark_price(inst)
            if len(rows) != 1 or rows[0].get("instId") != inst:
                raise RuntimeError(f"mark price unavailable for {inst}")
            ledger.mark(inst, rows[0]["markPx"], int(rows[0]["ts"]))
    report = ledger.snapshot()
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
