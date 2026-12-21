"""Fetch, clean, and align public OKX OHLCV data for research backtests."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

import pandas as pd
import yaml

from backtest.data_loader import (
    PREPARED_FEATURES,
    align_ohlcv_frames,
    clean_ohlcv_frame,
    prepare_research_panel,
)
from backtest.data_paths import snapshot_dir
from backtest.okx_market_data import OkxMarketDataClient


def _bar_interval_ms(bar):
    text = str(bar).strip()
    units = {"m": 60_000, "H": 3_600_000, "D": 86_400_000}
    unit = text[-1:]
    amount_text = text[:-1]
    if unit not in units or not amount_text.isdigit() or int(amount_text) <= 0:
        raise ValueError(f"unsupported configured bar interval: {bar!r}")
    return int(amount_text) * units[unit]


def _utc_ms(value, field):
    if value is None:
        return None
    parsed = pd.to_datetime(value, errors="coerce", utc=True)
    if pd.isna(parsed):
        raise ValueError(f"{field} must be an ISO-8601 date/time")
    return int(parsed.value // 1_000_000)


def _iso_ms(value):
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()


def _expected_candle_bounds(start_ms, end_ms, interval_ms, now_ms):
    """Return expected first/last confirmed candle opens for a half-open range."""
    first = ((start_ms + interval_ms - 1) // interval_ms) * interval_ms
    last_allowed_by_end = ((end_ms - 1) // interval_ms) * interval_ms
    last_confirmed_now = (now_ms // interval_ms) * interval_ms - interval_ms
    return first, min(last_allowed_by_end, last_confirmed_now)


def _stage_artifact(frame, destination, validator=None):
    """Write, reread, validate, and hash a staged CSV before replacing output."""
    temp_name = f".{destination.name}.{uuid.uuid4().hex}.tmp"
    temp_path = destination.with_name(temp_name)
    try:
        frame.to_csv(temp_path, index=False)
        reread = pd.read_csv(temp_path)
        if list(reread.columns) != list(frame.columns) or len(reread) != len(frame):
            raise IOError(f"CSV round-trip validation failed for {destination.name}")
        if validator is not None:
            validator(reread)
        digest = hashlib.sha256(temp_path.read_bytes()).hexdigest()
        return temp_path, {
            "file": destination.name,
            "rows": int(len(reread)),
            "bytes": int(temp_path.stat().st_size),
            "sha256": digest,
            "columns": list(reread.columns),
        }
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _stage_metadata(path, metadata):
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
        json.loads(temp_path.read_text(encoding="utf-8"))
        return temp_path
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _commit_staged_files(staged, metadata_path, metadata):
    metadata_temp = _stage_metadata(metadata_path, metadata)
    targets = [*staged, (metadata_temp, metadata_path)]
    backups = {}
    installed = set()
    committed = False
    try:
        for temp_path, destination in targets:
            backup = None
            if destination.exists():
                backup = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.bak")
                os.replace(destination, backup)
            backups[destination] = backup
            os.replace(temp_path, destination)
            installed.add(destination)
        committed = True
    except BaseException:
        for _, destination in reversed(targets):
            if destination in installed:
                destination.unlink(missing_ok=True)
            backup = backups.get(destination)
            if backup is not None and backup.exists():
                os.replace(backup, destination)
        raise
    finally:
        for temp_path, _ in targets:
            temp_path.unlink(missing_ok=True)
        if committed:
            for backup in backups.values():
                if backup is not None:
                    backup.unlink(missing_ok=True)


def fetch_and_align(config_path, output_dir, start=None, end=None, days=730,
                    include_funding=False, funding_days=90, client=None):
    """Fetch configured instruments, validate complete bars, and save CSVs.

    Candle windows are [start, end). Funding events are written separately so
    unavailable funding coverage is never represented as a zero rate.
    """
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError("days must be a positive integer")
    if (isinstance(funding_days, bool) or not isinstance(funding_days, int)
            or funding_days < 1):
        raise ValueError("funding_days must be a positive integer")
    config_path = Path(config_path)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    universe = config.get("universe", {})
    instruments = universe.get("instruments") or []
    if not instruments:
        raise ValueError("config universe.instruments must contain at least one instrument")
    if (not isinstance(instruments, list)
            or any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", item)
                   for item in instruments)):
        raise ValueError("config universe.instruments must be a list of valid OKX instrument IDs")
    if len(set(instruments)) != len(instruments):
        raise ValueError("config universe.instruments must not contain duplicates")
    bar = universe.get("bar", "1H")
    interval_ms = _bar_interval_ms(bar)

    end_ms = _utc_ms(end, "end") if end else int(datetime.now(timezone.utc).timestamp() * 1000)
    start_ms = _utc_ms(start, "start") if start else end_ms - days * 86_400_000
    if start_ms >= end_ms:
        raise ValueError("start must be before end")

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = output_dir / f"metadata_{bar}.json"
    previous_artifacts = set()
    if metadata_path.exists():
        try:
            old_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            previous_artifacts = {
                item["file"] for item in old_metadata.get("artifacts", [])
                if isinstance(item, dict) and isinstance(item.get("file"), str)
            }
        except (OSError, ValueError, TypeError):
            previous_artifacts = set()
    client = client or OkxMarketDataClient()
    candles = {}
    stats = {}
    expected_first, expected_last = _expected_candle_bounds(
        start_ms, end_ms, interval_ms, int(datetime.now(timezone.utc).timestamp() * 1000),
    )
    if expected_first > expected_last:
        raise ValueError("requested window contains no fully closed candle")
    for inst_id in instruments:
        frame = client.fetch_history_candles(
            str(inst_id), str(bar), start=start_ms, end=end_ms,
        )
        frame = clean_ohlcv_frame(
            frame, expected_interval_ms=interval_ms, require_contiguous=True,
        )
        if frame.empty:
            raise ValueError(f"no confirmed candles returned for {inst_id}")
        if int(frame["ts"].iloc[0]) != expected_first:
            raise ValueError(
                f"{inst_id} history starts at {int(frame['ts'].iloc[0])}, "
                f"expected {expected_first}; requested range may be truncated"
            )
        if int(frame["ts"].iloc[-1]) != expected_last:
            raise ValueError(
                f"{inst_id} history ends at {int(frame['ts'].iloc[-1])}, "
                f"expected last confirmed candle {expected_last}; data may be incomplete"
            )
        candles[str(inst_id)] = frame
        stats[str(inst_id)] = {
            "rows": int(len(frame)),
            "first_ts": int(frame["ts"].iloc[0]),
            "last_ts": int(frame["ts"].iloc[-1]),
        }

    panel = align_ohlcv_frames(candles, expected_interval_ms=interval_ms)
    prepared = prepare_research_panel(panel, expected_interval_ms=interval_ms)
    aligned_timestamps = sorted(int(value) for value in panel["ts"].unique())
    outputs = {}
    for inst_id, frame in candles.items():
        outputs[f"{inst_id}_{bar}.csv"] = frame
        outputs[f"prepared_{inst_id}_{bar}.csv"] = prepared.loc[
            prepared["instId"] == inst_id
        ].drop(columns=["instId"]).reset_index(drop=True)
    outputs[f"aligned_{bar}.csv"] = panel
    outputs[f"prepared_{bar}.csv"] = prepared

    funding_stats = {}
    if include_funding:
        funding_start_ms = max(start_ms, end_ms - funding_days * 86_400_000)
        for inst_id in instruments:
            funding = client.fetch_funding_rate_history(
                str(inst_id), start=funding_start_ms, end=end_ms,
            )
            outputs[f"funding_{inst_id}.csv"] = funding
            funding_stats[str(inst_id)] = {
                "rows": int(len(funding)),
                "first_funding_time": (int(funding["fundingTime"].iloc[0])
                                        if len(funding) else None),
                "last_funding_time": (int(funding["fundingTime"].iloc[-1])
                                       if len(funding) else None),
                "coverage_note": "raw settlement records only; do not treat absent coverage as zero",
            }

    metadata = {
        "source": "OKX V5 public API",
        "candles_endpoint": "/api/v5/market/history-candles",
        "funding_endpoint": ("/api/v5/public/funding-rate-history" if include_funding else None),
        "bar": str(bar),
        "interval_ms": interval_ms,
        "window_start_inclusive_utc": _iso_ms(start_ms),
        "window_end_exclusive_utc": _iso_ms(end_ms),
        "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
        "candle_timestamp_semantics": "UTC millisecond candle open time",
        "candle_volume_semantics": "OKX vol field; contracts for derivatives",
        "funding_stats": funding_stats,
        "instruments": stats,
        "aligned_timestamps": len(aligned_timestamps),
        "aligned_panel_schema": ["ts", "instId", "open", "high", "low", "close", "volume"],
        "prepared_panel_schema": ["ts", "instId", "open", "high", "low", "close",
                                  "volume", *PREPARED_FEATURES],
        "prepared_timestamps": int(prepared["ts"].nunique()),
        "prepared_warmup_timestamps_removed": len(aligned_timestamps) - int(prepared["ts"].nunique()),
        "normalization_policy": "per-instrument previous close ratios and log1p(volume) difference; no future fit or fill",
        "aligned_start_utc": _iso_ms(aligned_timestamps[0]),
        "aligned_end_utc": _iso_ms(aligned_timestamps[-1] + interval_ms),
        "aligned_last_bar_open_utc": _iso_ms(aligned_timestamps[-1]),
        "alignment_policy": "strict continuous series; exact common timestamp intersection; no fill",
    }
    staged = []
    artifacts = []
    try:
        for name, frame in outputs.items():
            validator = None
            if name == f"prepared_{bar}.csv":
                def validator(data):
                    if not data[["ts", "instId"]].equals(prepared[["ts", "instId"]]):
                        raise ValueError("prepared panel keys changed during CSV round-trip")
                    values = data[PREPARED_FEATURES].to_numpy(dtype=float)
                    expected = prepared[PREPARED_FEATURES].to_numpy(dtype=float)
                    if not pd.notna(values).all() or not (abs(values - expected) < 1e-10).all():
                        raise ValueError("prepared panel features changed during CSV round-trip")
            elif name.startswith("prepared_"):
                def validator(data):
                    clean_ohlcv_frame(data, expected_interval_ms=interval_ms,
                                      require_contiguous=True)
                    values = data[PREPARED_FEATURES].to_numpy(dtype=float)
                    expected = frame[PREPARED_FEATURES].to_numpy(dtype=float)
                    if not pd.notna(values).all() or not (abs(values - expected) < 1e-10).all():
                        raise ValueError("prepared instrument features changed during CSV round-trip")
            elif name == f"aligned_{bar}.csv":
                def validator(data):
                    return align_ohlcv_frames(
                        {inst: group.drop(columns=["instId"]) for inst, group in data.groupby("instId")},
                        expected_interval_ms=interval_ms,
                    )
            elif not name.startswith("funding_"):
                def validator(data):
                    return clean_ohlcv_frame(
                        data, expected_interval_ms=interval_ms, require_contiguous=True,
                    )
            temp_path, artifact = _stage_artifact(frame, output_dir / name, validator)
            staged.append((temp_path, output_dir / name))
            artifacts.append(artifact)
        metadata["artifacts"] = artifacts
        _commit_staged_files(staged, metadata_path, metadata)
    finally:
        for temp_path, _ in staged:
            temp_path.unlink(missing_ok=True)

    current_artifacts = {item["file"] for item in artifacts}
    for stale_name in previous_artifacts - current_artifacts:
        stale_path = output_dir / stale_name
        if stale_path.parent == output_dir and stale_path.is_file():
            stale_path.unlink()
    return metadata


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/settings.yaml")
    parser.add_argument("--out-dir", help="output folder; default data/YYYY-MM-DD/<config>_<bar>")
    parser.add_argument("--start", help="ISO-8601 UTC date/time; inclusive")
    parser.add_argument("--end", help="ISO-8601 UTC date/time; exclusive")
    parser.add_argument("--days", type=int, default=730,
                        help="lookback days when --start is omitted")
    parser.add_argument("--include-funding", action="store_true",
                        help="save separate raw settlement records (coverage may be shorter than candles)")
    parser.add_argument("--funding-days", type=int, default=90)
    args = parser.parse_args(argv)
    if args.out_dir is None:
        configured = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
        out_dir = snapshot_dir(args.config, str(configured.get("universe", {}).get("bar", "1H")))
    else:
        out_dir = args.out_dir
    metadata = fetch_and_align(
        args.config, out_dir, start=args.start, end=args.end,
        days=args.days, include_funding=args.include_funding,
        funding_days=args.funding_days,
    )
    print(json.dumps(metadata, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
