"""OKX V4.1 local replay; no exchange connector, credentials or order submission."""

import argparse
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from .data import OKX_IDS, number, read_canonical, read_confirmed_v4_archive, utc
from .engine import SLOW, _fixtures, run_v41
from .pme.backtest import verify_expected
from .pme.contracts import load_scenario, to_wire
from .sqlite_bars import read_data_engine_bars
from .sqlite_funding import read_data_engine_funding

BUNDLED = Path(__file__).resolve().parent / "fixtures"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--fixture", choices=("accepted", "rejected"),
                        help="bundled synthetic acceptance replay")
    inputs.add_argument("--scenario", type=Path, help="explicit local pme.v1 scenario")
    bars = parser.add_mutually_exclusive_group()
    bars.add_argument("--bars", type=Path, help="canonical revision-aware 1H CSV")
    bars.add_argument("--data-engine-db", type=Path, help="数据引擎 SQLite 行情库（只读）")
    bars.add_argument("--v4-archive", type=Path, nargs=2, metavar=("SPOT", "SWAP"),
                      help="V4 confirmed 1H CSVs, spot and swap in that order")
    parser.add_argument("--archive-delay-ms", type=int)
    parser.add_argument("--sqlite-funding-through", metavar="UTC_Z",
                        help="从行情库读取截至指定发布时间的 BTC 永续资金费结算")
    parser.add_argument("--allow-estimated", action="store_true")
    parser.add_argument("--deadline-seconds", type=int, default=30)
    parser.add_argument("--strategy", choices=("supplied", "ema"), default="supplied")
    parser.add_argument("--stop-fraction", help="explicit offline EMA stop e.g. 0.02")
    parser.add_argument("--output", type=Path, help="new JSON file (never overwritten)")
    parser.add_argument("--check-expected", action="store_true")
    args = parser.parse_args(argv)
    if args.sqlite_funding_through and not args.data_engine_db:
        parser.error("--sqlite-funding-through requires --data-engine-db")
    if args.fixture and (args.bars or args.v4_archive or args.data_engine_db or args.strategy != "supplied"):
        parser.error("bundled fixtures use only bundled synthetic evidence and supplied signals")
    if args.scenario and not (args.bars or args.v4_archive or args.data_engine_db):
        parser.error("external mode requires --bars, --v4-archive or --data-engine-db")
    if args.v4_archive and not (args.allow_estimated and args.archive_delay_ms and args.archive_delay_ms > 0):
        parser.error("--v4-archive requires --allow-estimated and positive --archive-delay-ms")
    if args.archive_delay_ms is not None and not args.v4_archive:
        parser.error("--archive-delay-ms requires --v4-archive")
    if args.check_expected and not args.fixture:
        parser.error("--check-expected is reserved for bundled fixtures")
    if args.strategy == "supplied" and args.stop_fraction is not None:
        parser.error("--stop-fraction requires --strategy ema")
    try:
        p = args.scenario or BUNDLED / ("scenario.json" if args.fixture == "accepted" else "rejected-pending.json")
        scenario = load_scenario(p)
        if args.sqlite_funding_through:
            if scenario.funding_events:
                raise ValueError("使用 SQLite 资金费时，场景 funding_events 须为空")
            through = utc(args.sqlite_funding_through)
            if through < max(scenario.decision_times, default=scenario.initial_account.available_at):
                raise ValueError("资金费截止时间须覆盖场景最后一次决策")
            scenario = replace(
                scenario,
                funding_events=read_data_engine_funding(
                    args.data_engine_db, scenario.initial_account, through,
                    allow_estimated=args.allow_estimated,
                ),
            )
        if args.fixture:
            records = _fixtures(scenario)
        elif args.bars:
            records = read_canonical(args.bars)
        elif args.data_engine_db:
            records = read_data_engine_bars(
                args.data_engine_db, scenario.decision_times,
                lookback_hours=SLOW if args.strategy == "ema" else 1,
                allow_estimated=args.allow_estimated,
            )
        else:
            records = [
                b for native, archive in zip(OKX_IDS, args.v4_archive, strict=True)
                for b in read_confirmed_v4_archive(archive, native, args.archive_delay_ms)
            ]
        stop: Decimal | None = number(args.stop_fraction) if args.stop_fraction is not None else None
        report, checked_scenario, result = run_v41(
            scenario, records, allow_estimated=args.allow_estimated, synthetic=bool(args.fixture),
            signal_source=args.strategy, stop_fraction=stop, deadline_seconds=args.deadline_seconds,
        )
        if args.sqlite_funding_through:
            report["sqlite_funding"] = {
                "published_through": args.sqlite_funding_through,
                "events_loaded": len(scenario.funding_events),
            }
        if args.check_expected:
            if report["blocked_before_pme"]:
                raise ValueError("bundled fixture did not reach the PME gate")
            verify_expected(checked_scenario, result)
            report["fixture_acceptance"] = "passed"
        payload = json.dumps(to_wire(report), ensure_ascii=False, indent=2) + "\n"
        if args.output is not None:
            # Do not clobber a previous run, even if input/output paths match.
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(payload)
            print(f"V4.1 offline decisions={report['requested_decisions']} admitted={report['admitted_to_pme']} "
                  f"blocked_before_pme={report['blocked_before_pme']} -> {args.output}")
        else:
            print(payload, end="")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"V4.1 replay failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
