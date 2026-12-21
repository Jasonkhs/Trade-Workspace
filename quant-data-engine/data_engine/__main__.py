"""导入离线数据及从终端查询。"""

import argparse
import csv
import json
import sqlite3
import sys
from pathlib import Path

from .analytics import get_features, get_market_snapshot, get_risk_snapshot
from .archive import okx_archive_bars
from .store import DataEngine


def read_events(path):
    with path.open(encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                yield json.loads(line, parse_constant=reject_constant)
            except ValueError as error:
                # 用可序列化的原文保留失败行，后续有效行仍可导入。
                yield {
                    "line_number": line_number,
                    "invalid_json": line.rstrip("\r\n"),
                    "parse_error": str(error),
                }


def reject_constant(value):
    raise ValueError(f"JSON 不支持 {value}")


def csv_bars(path, metadata_path):
    """将独立序列的本地 CSV 转成统一 K 线事件。"""
    meta = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
    columns = {
        "event_id",
        "open_time",
        "close_time",
        "open",
        "high",
        "low",
        "close",
        "revision_seq",
        "is_final",
    }
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if not columns <= set(reader.fieldnames or []):
            raise ValueError(
                f"CSV 缺少列 {', '.join(sorted(columns - set(reader.fieldnames or [])))}"
            )
        for row in reader:
            record = {**meta, "kind": "bar", "source_row": row}
            record.update({column: row[column] for column in columns})
            for field in (
                "volume_base",
                "volume_quote",
                "available_at",
                "received_at",
                "ingested_at",
                "validated_at",
            ):
                record[field] = row.get(field) or None
            final = row["is_final"]
            if final in ("true", "false"):
                record["is_final"] = final == "true"
            revision = row["revision_seq"]
            if (
                revision
                and revision.isascii()
                and revision.isdecimal()
                and len(revision) < 20
            ):
                record["revision_seq"] = int(revision)
            yield record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("ingest", "ingest-csv"):
        command = commands.add_parser(name)
        command.add_argument("path", type=Path)
        if name == "ingest-csv":
            command.add_argument("metadata", type=Path)
    archive = commands.add_parser("ingest-okx-archive")
    archive.add_argument("path", type=Path)
    archive.add_argument("--symbol", required=True)
    archive.add_argument("--market-type", choices=("spot", "perpetual"), required=True)
    archive.add_argument("--start", required=True)
    archive.add_argument("--end", required=True)
    archive.add_argument("--delay-seconds", type=int)
    for name in ("bars", "replay", "market", "features", "risk"):
        command = commands.add_parser(name)
        command.add_argument("--allow-estimated", action="store_true")
        if name in ("replay", "bars"):
            command.add_argument("--start", required=True)
            command.add_argument("--end", required=True)
        if name != "replay":
            command.add_argument("--instruments", nargs="+", required=True)
            command.add_argument("--as-of", required=True)
        if name in ("market", "features", "risk"):
            command.add_argument("--published-at", required=True)
        if name == "bars":
            command.add_argument(
                "--price-type", choices=("trade", "mark", "index"), default="trade"
            )
        if name == "market":
            command.add_argument("--policy", type=Path, required=True)
            command.add_argument("--publish-deadline", required=True)
        if name == "risk":
            command.add_argument("--lookback", type=int, required=True)
            command.add_argument("--min-coverage", type=float, required=True)
    commands.add_parser("quality")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        print(f"操作失败 {error}", file=sys.stderr)
        return 1


def run(args):
    engine = DataEngine(args.db)
    if args.command == "ingest":
        result = engine.ingest(read_events(args.path))
    elif args.command == "ingest-csv":
        result = engine.ingest(csv_bars(args.path, args.metadata))
    elif args.command == "ingest-okx-archive":
        result = engine.ingest(
            okx_archive_bars(
                args.path,
                symbol=args.symbol,
                market_type=args.market_type,
                start=args.start,
                end=args.end,
                delay_seconds=args.delay_seconds,
            )
        )
    elif args.command == "quality":
        with engine.connection() as conn:
            result = [
                dict(row)
                for row in conn.execute(
                    "SELECT issue_id, reason FROM data_quality_events ORDER BY issue_id"
                )
            ]
    else:
        bases = ("observed", "estimated") if args.allow_estimated else ("observed",)
        result = query(engine, args, bases)
    print(json.dumps(result, ensure_ascii=True, indent=2, allow_nan=False))
    if args.command.startswith("ingest") and result.get("rejected"):
        return 2
    return 0


def query(engine, args, bases):
    if args.command == "replay":
        return list(engine.iter_market_events(args.start, args.end, bases=bases))
    if args.command == "bars":
        return engine.get_bars(
            args.instruments,
            "1h",
            args.start,
            args.end,
            args.as_of,
            price_type=args.price_type,
            bases=bases,
        )
    if args.command == "features":
        return get_features(
            engine,
            args.instruments,
            "bar_1h",
            args.as_of,
            published_at=args.published_at,
            bases=bases,
        )
    if args.command == "market":
        policy = json.loads(args.policy.read_text(encoding="utf-8-sig"))
        return get_market_snapshot(
            engine,
            args.instruments,
            args.as_of,
            required_fields=policy["required_fields"],
            max_age_seconds=policy["max_age_seconds"],
            publish_deadline=args.publish_deadline,
            published_at=args.published_at,
            bases=bases,
        )
    return get_risk_snapshot(
        engine,
        args.instruments,
        args.lookback,
        args.as_of,
        published_at=args.published_at,
        min_coverage=args.min_coverage,
        bases=bases,
    )


if __name__ == "__main__":
    raise SystemExit(main())
