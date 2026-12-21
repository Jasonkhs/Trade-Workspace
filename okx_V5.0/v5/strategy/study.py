"""离线 BTC 现货开发、时点回放和独立成交对照。绝不启动真实终审。"""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import subprocess
from uuid import uuid4

from v5.data import DataEngine, SPOT
from v5.data.adapters import read_archive, read_published, source_manifest
from v5.data.contracts import HOUR, digest, hour, instant, money, positive, stamp
from .forecast import block_estimate, training_manifest
from .registry import ResearchRegistry
from .scenario import scenario_events
from .signals import history_view
from .spot import (
    consumed_hash,
    native_config_hash,
    prepare_rows,
    reconcile,
    replay,
    run_native,
    validate_native,
)

GRID = ((12, 48), (6, 36), (18, 48))
MINIMUM_BARS = 120
STRATEGY = "BTC-USDT/EMA12-48/1h/v5.0"


def _registry():
    return ResearchRegistry()


def _write(path, payload):
    with path.open("x", encoding="utf8") as file:
        json.dump(
            payload, file, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
        )


def _sha(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _synthetic(start, count):
    """周期性合成路径使开仓和平仓分支均可验证，不是收益证据。"""

    def level(index):
        return Decimal(str(round(50000 + 1200 * math.sin(index * math.tau / 54), 1)))

    for i in range(count):
        opening, closing = level(i), level(i + 1)
        row = scenario_events(
            start + (i + 1) * HOUR, instrument_id=SPOT, price=str(closing)
        )[2]
        yield {
            **row,
            "open": str(opening),
            "low": str(min(opening, closing)),
            "high": str(max(opening, closing)),
            "volume_base": "3",
            "data_version": "development-wave-v1",
        }


def _availability(records, source, delay_seconds):
    """统计本次开发切片中每一条原记录，含来源修订。决策延迟和可得延迟分别披露。"""

    def distribution(rows):
        counts = {
            basis: sum(row["availability_basis"] == basis for row in rows)
            for basis in ("observed", "estimated", "unknown")
        }
        total = len(rows)
        return {
            "total": total,
            "counts": counts,
            "ratios": {k: v / total for k, v in counts.items()},
        }

    groups = {}
    for row in records:
        groups.setdefault(row["source_id"], []).append(row)
    sources = []
    for key, rows in sorted(groups.items()):
        delays = [
            (instant(row["available_at"]) - instant(row["close_time"])).total_seconds()
            for row in rows
            if row["available_at"] is not None
        ]
        sources.append(
            {
                "source_id": key,
                **distribution(rows),
                "min_delay_seconds": min(delays, default=None),
                "max_delay_seconds": max(delays, default=None),
                "models": sorted(
                    {
                        r["availability_model_version"]
                        for r in rows
                        if r.get("availability_model_version")
                    }
                ),
            }
        )
    if source is None:
        model = "合成时钟。每根收盘后 4 秒完成接收、入库、校验及发布，实录标识仅代表模拟事件。"
    elif source.suffix.lower() == ".csv":
        model = f"CSV 归档。假设每根终值在收盘后 {delay_seconds} 秒可得，缺 confirm 的行只作开发期终值假设。"
    else:
        model = "已发布 SQLite 使用来源逐条记录的 available_at 和时点依据，不将决策等待秒数覆盖为来源延迟。"
    return {
        **distribution(records),
        "sources": sources,
        "allow_estimated": True,
        "decision_delay_seconds": delay_seconds,
        "model": model,
        "limitation": "仅统计本次开发切片的导入记录，含修订。估计时点不证明历史实收，未知时点不进入决策。未证明真实成交、终审资格或账户权限。",
    }


def _load(engine, source, start, end, delay_seconds):
    delay = timedelta(seconds=delay_seconds)
    csv_path = None
    if source is None:
        records = list(_synthetic(start, int((end - start) / HOUR)))
    elif source.suffix.lower() == ".csv":
        csv_path = source
        before = _sha(source)
        records = list(
            read_archive(
                source,
                instrument_id=SPOT,
                start=start,
                end=end,
                delay_seconds=delay_seconds,
                confirmed_only=True,
            )
        )
    else:
        records = list(
            read_published(
                source,
                ids=[SPOT],
                start=start,
                end=end,
                as_of=end + delay,
                allow_estimated=True,
            )
        )
    manifest = source_manifest(records, archive_path=csv_path)
    manifest["availability"] = _availability(records, source, delay_seconds)
    if csv_path is not None and manifest["file_hashes"] != [before]:
        raise ValueError("导入期间归档改变，拒绝冻结")
    receipt = engine.ingest(records)
    if receipt["counts"].get("quarantined"):
        raise ValueError("数据隔离清单非空，检查 m01_issues")
    manifest["batch_id"] = receipt["batch_id"]
    manifest["counts"] = receipt["counts"]
    return manifest


def _views(engine, start, end, delay_seconds, *, fast, slow):
    """先推进可得时钟，晚到修订只影响随后窗口。"""
    lag = timedelta(seconds=delay_seconds)
    events = iter(
        engine.iter_market_events(start, end + lag + timedelta(microseconds=1))
    )
    current = next(events, None)
    known = {}
    bars = []
    sequence = []
    for idx in range(int((end - start) / HOUR)):
        opening = start + idx * HOUR
        cutoff = opening + HOUR + lag
        while (
            current is not None and instant(current["event"]["available_at"]) <= cutoff
        ):
            row = current["event"]
            if (
                row["kind"] == "bar"
                and row["price_type"] == "trade"
                and row["instrument_id"] == SPOT
            ):
                key = instant(row["open_time"])
                prior = known.get(key)
                if prior is not None and (prior["source_id"], prior["lifecycle"]) != (
                    row["source_id"],
                    row["lifecycle"],
                ):
                    raise ValueError("同一时点的行情来源未消歧")
                if prior is None or prior["revision_seq"] < row["revision_seq"]:
                    known[key] = row
            current = next(events, None)
        if opening not in known:
            raise ValueError(f"NO_NEW_DECISION {stamp(opening)} 收盘线缺失或未发布")
        if known[opening]["quality_status"] != "valid":
            raise ValueError(f"NO_NEW_DECISION {stamp(opening)} 收盘线已作废")
        bars.append(known[opening])
        window = [
            known[opening - j * HOUR]
            for j in range(slow - 1, -1, -1)
            if opening - j * HOUR in known
        ]
        view = history_view(window, cutoff, fast=fast, slow=slow)
        if "HISTORY_REVOKED" in view["reasons"]:
            raise ValueError(f"NO_NEW_DECISION {stamp(opening)} 历史窗口包含作废修订")
        sequence.append(
            {
                "instrument_ids": [SPOT],
                "available_at": stamp(cutoff),
                "input_hash": view["content_hash"],
                "direction": view["direction"],
                "status": view["status"],
                "reasons": view["reasons"],
                "bar_version": known[opening]["version_id"],
            }
        )
    return bars, sequence


def _causality(engine, start, end, delay, sequence):
    """完整输入与多处截断独立选版，记录最早变化时刻。"""
    cuts = sorted({1, 47, 48, len(sequence) // 2, len(sequence) - 1})
    checks = []
    for cut in cuts:
        _, prefix = _views(engine, start, start + cut * HOUR, delay, fast=12, slow=48)
        difference = next(
            (
                i
                for i, (left, right) in enumerate(
                    zip(prefix, sequence[:cut], strict=True)
                )
                if left != right
            ),
            None,
        )
        checks.append(
            {
                "prefix": cut,
                "fingerprint": digest(prefix),
                "first_difference": difference,
            }
        )
        if difference is not None:
            raise ValueError(f"前视校验失败，首处差异 {difference}")
    return {
        "checks": checks,
        "status": "matched",
        "unobserved": [
            x for x in (0, 1, None) if x not in {r["direction"] for r in sequence}
        ],
        "end": stamp(end),
    }


def _labels(bars, sequence, lag_hours):
    """标签从实际允许成交的第一个开盘价开始，再到下一小时开盘。"""
    result = []
    for i, row in enumerate(sequence):
        entry = i + 1 + lag_hours
        if row["direction"] is None or entry + 1 >= len(bars):
            continue
        left, right = bars[entry : entry + 2]
        result.append(
            {
                "sample_id": row["input_hash"],
                "instrument_id": SPOT,
                "direction": row["direction"],
                "feature_cutoff": row["available_at"],
                "entry_time": left["open_time"],
                "label_end": right["open_time"],
                "available_at": right["available_at"],
                "horizon": "1h",
                "return_definition": "simple_gross_decimal_1h",
                "return": float(Decimal(right["open"]) / Decimal(left["open"]) - 1),
            }
        )
    return result


def _folds(bars, sequence, fee, lag_hours):
    """三个前移验证段。参数事先固定，每次估计均只使用当时可见的训练标签。"""
    width = len(bars) // 6
    labels = _labels(bars, sequence, lag_hours)
    result = []
    for step in range(3):
        split = len(bars) - (3 - step) * width
        cutoff = bars[split]["open_time"]
        training = training_manifest(labels, cutoff, instrument_id=SPOT, direction=1)
        fit = block_estimate(training["included"], block_length=4, seed=8128)
        if not training["included"] or len(training["included"]) < 24:
            fit = {"status": "INSUFFICIENT_SAMPLES"}
        validation_end = bars[split + width - 1]["close_time"]
        test_labels = [
            r
            for r in labels
            if r["direction"] == 1
            and r["entry_time"] >= cutoff
            and r["available_at"] <= validation_end
        ]
        fit_summary = {
            k: v for k, v in fit.items() if k not in ("replicate_means", "block_ids")
        }
        if test_labels and fit["status"] == "READY":
            fit_summary.update(
                {
                    "test_samples": len(test_labels),
                    "mean_squared_error": math.fsum(
                        (x["return"] - fit["mean"]) ** 2 for x in test_labels
                    )
                    / len(test_labels),
                    "zero_baseline_error": math.fsum(
                        x["return"] ** 2 for x in test_labels
                    )
                    / len(test_labels),
                }
            )
        fold = {
            "train_end": cutoff,
            "validation_end": validation_end,
            "included_labels": [x["sample_id"] for x in training["included"]],
            "exclusions": training["excluded"],
            "training_estimate": fit_summary,
        }
        for name, part in (
            ("train", slice(0, split)),
            ("validation", slice(split, split + width)),
        ):
            values = [x["direction"] or 0 for x in sequence[part]]
            fold[name] = replay(
                prepare_rows(bars[part], values, delay_hours=lag_hours), fee
            )["summary"]
        result.append(fold)
    return result


def _protocol(source, fee, delay_seconds):
    return {
        "hypothesis": "BTC 小时快线高于慢线后，开发样本中持有收益可能高于空仓。",
        "failure_condition": "扣费后收益未超过基准，或压力样本、独立对照证据不足。",
        "frequency": "1h",
        "costs": f"单边 {fee}，对照费率加倍，另测延后 1h、薄成交",
        "benchmark": "空仓零收益，同时报告买入持有差额",
        "source_scope": source,
        "stop_rule": "仅 3 个预设 EMA 参数，首组 12/48 固定为工程基线，禁止据此调参或终审。",
        "budget": len(GRID),
        "version": "v5.0-develop",
        "grid": GRID,
        "signal_validity": "收盘后首个可交易开盘，预热期从空仓开始，样本末尾计划退出",
        "release_delay_seconds": delay_seconds,
        "phase": "development",
        "final_allowed": False,
    }


def _run_trials(engine, registry, run_id, start, end, fee, delay_seconds):
    lag = math.ceil(delay_seconds / 3600)
    primary = None
    for fast, slow in GRID:
        bars, sequence = _views(engine, start, end, delay_seconds, fast=fast, slow=slow)
        folds = _folds(bars, sequence, fee, lag)
        # 不看验证排名，固定方案与邻域结果分开保存。
        metrics = {
            "folds": folds,
            "validation_net": [row["validation"]["net_return"] for row in folds],
        }
        registry.record_trial(
            run_id,
            candidate=f"ema-{fast}-{slow}",
            version=f"window-{fast}-{slow}-v1",
            formula=f"EMA(close,{fast}) > EMA(close,{slow})",
            direction=1,
            reviews={},
            evidence=metrics,
            simulation=True,
            hard_drop=any(x <= 0 for x in metrics["validation_net"]),
        )
        if (fast, slow) == GRID[0]:
            primary = (bars, sequence, folds)
    return primary


def _stress(bars, sequence, fee, lag):
    # 无新观点的预热区间从空仓开始，不能把持仓中的缺证自动解释成目标零。
    if any(r["direction"] is None for r in sequence[47:]):
        raise ValueError("预热后发生缺证，禁止把无意见转为平仓")
    signals = [row["direction"] or 0 for row in sequence]
    rows = prepare_rows(bars, signals, delay_hours=lag)
    reference = replay(rows, fee)
    comparison = {
        "fee_x2": replay(rows, str(Decimal(fee) * 2))["summary"],
        "delay_plus_one_hour": replay(
            prepare_rows(bars, signals, delay_hours=lag + 1), fee
        )["summary"],
        "thin_book": replay(rows, fee, capacity=0.25)["summary"],
        "funding": "不适用，现金现货无永续资金费",
        "model_limits": "按开盘价成交，薄成交为每小时最多换手 25% 的合成假设。未验证盘口、队列、冲击、真实滑点。",
    }
    return reference, comparison


def _code_versions():
    root = Path(__file__).parent
    return {
        key: {f.name: _sha(f) for f in folder.glob("*.py")}
        for key, folder in (("code", root), ("data_code", root.parent / "data"))
    }


def _verify_code(versions):
    if versions.get("package") != "v5.0" or versions.get("strategy") != STRATEGY:
        raise ValueError("冻结策略或软件版本不符")
    for key, files in _code_versions().items():
        original = versions.get(key) or {}
        if original != files:
            first = next(
                k
                for k in sorted(set(files) | set(original))
                if files.get(k) != original.get(k)
            )
            raise ValueError(f"冻结代码已改变 {key}/{first}，不得沿用旧对照资格")


def _freeze(
    output, registry, run_id, sequence, trace, fee, metadata, *, initial_code=None
):
    with (output / "replay.csv").open("x", encoding="utf8", newline="") as dest:
        writer = csv.DictWriter(dest, fieldnames=list(trace[0]))
        writer.writeheader()
        writer.writerows(trace)
    _write(output / "signals.json", sequence)
    files = {
        name: _sha(output / name)
        for name in (
            "F01.json",
            "F02.json",
            "report.json",
            "trials.json",
            "signals.json",
            "replay.csv",
        )
    }
    versions = {
        "strategy": STRATEGY,
        "input": metadata["slice_hash"],
        "files": files,
        "fee_rate": fee,
        "package": "v5.0",
        "native_input_hash": consumed_hash(trace, fee),
        "native_config_hash": native_config_hash(fee),
        **(initial_code or _code_versions()),
    }
    _verify_code(versions)
    frozen_hash = registry.freeze_signals(run_id, [SPOT], sequence, versions)
    frozen = {
        "run_id": run_id,
        "fingerprint": frozen_hash,
        "versions": versions,
        "instrument_ids": [SPOT],
        "phase": "development",
        "trading_enabled": False,
    }
    _write(output / "frozen.json", frozen)
    return frozen_hash


def _read_trace(output, registry, *, include_identity=False):
    frozen = json.loads((output / "frozen.json").read_bytes())
    confirmed = registry.export_frozen_signals(
        frozen["run_id"], ids=[SPOT], expected_hash=frozen["fingerprint"]
    )
    expected = {
        "run_id": confirmed["run_id"],
        "fingerprint": confirmed["fingerprint"],
        "versions": confirmed["versions"],
        "instrument_ids": [SPOT],
        "phase": "development",
        "trading_enabled": False,
    }
    if frozen != expected:
        raise ValueError("冻结清单已改动")
    versions = confirmed["versions"]
    _verify_code(versions)
    if versions.get("native_config_hash") != native_config_hash(versions["fee_rate"]):
        raise ValueError("冻结对照配置不符")
    for name, evidence in confirmed["versions"]["files"].items():
        if _sha(output / name) != evidence:
            raise ValueError(f"冻结产物已改动 {name}")
    with (output / "replay.csv").open("r", encoding="utf8", newline="") as file:
        trace = list(csv.DictReader(file))
    for row in trace:
        for key in ("ts", "signal"):
            row[key] = int(row[key])
        for key in ("position", "execution_cost", "equity_curve"):
            row[key] = float(row[key])
    if versions.get("native_input_hash") != consumed_hash(trace, versions["fee_rate"]):
        raise ValueError("冻结对照输入与当前明细不符")
    if include_identity:
        return (
            trace,
            confirmed["versions"]["fee_rate"],
            confirmed["run_id"],
            confirmed["fingerprint"],
            versions,
        )
    return trace, confirmed["versions"]["fee_rate"]


def compare_study(output, *, ft_python):
    """对冻结输入重试独立对照，不访问原始样本或重跑选参。"""
    output = Path(output).resolve(strict=True)
    if (output / "comparison.json").exists():
        raise FileExistsError("已有独立结果，禁止覆盖")
    try:
        return _compare(output, ft_python)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        # 保留当次尝试的独立失败记录，不改变冻结或覆盖先前错误。
        if (output / "frozen.json").is_file():
            path = output / "comparison_error.json"
            if path.exists():
                path = output / ("comparison_error-" + uuid4().hex + ".json")
            _write(
                path,
                {
                    "reason": str(error),
                    "status": "blocked",
                    "frozen_file_hash": _sha(output / "frozen.json"),
                    "current_code": _code_versions(),
                },
            )
        raise


def _compare(output, ft_python):
    registry = _registry()
    trace, fee, run_id, frozen_hash, versions = _read_trace(
        output, registry, include_identity=True
    )
    previous = registry.export_comparison(run_id, expected_hash=frozen_hash)
    if previous is not None:
        # 若中央登记成功、本地写入中断，恢复同一份登记，禁止重算覆盖。
        _write(output / "comparison.json", previous)
        return previous
    native = run_native(trace, fee, ft_python)
    _verify_code(versions)
    validate_native(
        native,
        input_hash=versions["native_input_hash"],
        config_hash=versions["native_config_hash"],
        adapter_hash=versions["code"]["ft_native.py"],
    )
    comparison = reconcile(trace, native, fee)
    comparison.update(
        run_id=run_id,
        frozen_hash=frozen_hash,
        adapter_sha256=native["adapter_sha256"],
        frozen_input_hash=native["input_hash"],
        native_config_hash=native["native_config_hash"],
        native_balance_usdt=native["balance_usdt"],
    )
    registry.record_comparison(comparison)
    _write(output / "comparison.json", comparison)
    return comparison


def run_study(
    output,
    *,
    source=None,
    start=None,
    end=None,
    fee_rate="0.001",
    delay_seconds=60,
    ft_python=None,
):
    """仅用于已见开发数据。没有指定对照 Python 时明确标记未运行。"""
    output = Path(output).resolve()
    if source is not None:
        source = Path(source).resolve(strict=True)
        if (
            source.suffix.lower() not in (".csv", ".sqlite", ".sqlite3", ".db")
            or start is None
            or end is None
        ):
            raise ValueError("开发数据须为 CSV 或 SQLite 并显式指定 UTC 起止")
    positive(delay_seconds, "delay_seconds")
    if delay_seconds >= 3600 or (source is None and delay_seconds < 4):
        raise ValueError("演练截止延迟须短于一小时，合成样例至少需要四秒")
    if money(fee_rate, "fee_rate", nonnegative=True) >= Decimal("0.25"):
        raise ValueError("费率过大，无法执行双倍费率压力")
    start = hour(start) if start is not None else datetime(2026, 1, 1, tzinfo=UTC)
    end = hour(end) if end is not None else start + timedelta(days=30)
    if (end - start) / HOUR < MINIMUM_BARS:
        raise ValueError(f"开发回放至少需要 {MINIMUM_BARS} 根小时线")
    output.mkdir(parents=True, exist_ok=False)
    initial_code = _code_versions()
    registry = _registry()
    run_id = "development-" + uuid4().hex
    dataset = "synthetic:wave" if source is None else "archive:BTC-USDT"
    protocol = _protocol(dataset, fee_rate, delay_seconds)
    protocol.update({"start": stamp(start), "end": stamp(end), "run_id": run_id})
    registry.register_protocol(run_id, protocol)
    _write(output / "F01.json", protocol)
    registry.reserve_sample(
        run_id, dataset=dataset, product=SPOT, start=start, end=end, phase="development"
    )
    engine = DataEngine(output / "market.sqlite3", allow_estimated=True)
    try:
        manifest = _load(engine, source, start, end, delay_seconds)
        manifest.update(
            coverage=engine.audit_bars(
                [SPOT], start, end, end + timedelta(seconds=delay_seconds)
            ),
            delay_seconds=delay_seconds,
            application="仅限开发演练",
            source_kind="synthetic"
            if source is None
            else source.suffix.lower().lstrip("."),
        )
        _write(output / "F02.json", manifest)
        bars, sequence, folds = _run_trials(
            engine, registry, run_id, start, end, fee_rate, delay_seconds
        )
        _write(output / "trials.json", registry.trials(run_id))
        checks = _causality(engine, start, end, delay_seconds, sequence)
        reference, stress = _stress(
            bars, sequence, fee_rate, math.ceil(delay_seconds / 3600)
        )
        report = {
            "phase": "development",
            "run_id": run_id,
            "strategy": STRATEGY,
            "availability": manifest["availability"],
            "summary": reference["summary"],
            "stress": stress,
            "folds": folds,
            "causality": checks,
            "scope": "仅 BTC/USDT 现金现货 1h 做多或空仓。",
            "execution": "小时收盘后等待可得延迟，再到首个可行整点开盘执行。缺实录时仅为假设。",
            "strategy_eligibility": "development_only",
            "account_authorized": False,
            "limitations": [
                "未获终审授权",
                "无正式三模型审查",
                "未核实真实盘口、成本与账户",
            ],
        }
        _write(output / "report.json", report)
        frozen_hash = _freeze(
            output,
            registry,
            run_id,
            sequence,
            reference["trace"],
            fee_rate,
            manifest,
            initial_code=initial_code,
        )
    except (ValueError, KeyError, OSError, TypeError) as error:
        _write(
            output / "study_failure.json",
            {"reason": str(error), "trials": registry.trials(run_id)},
        )
        raise
    comparison = {"verdict": "not_run"}
    if ft_python is not None:
        comparison = compare_study(output, ft_python=ft_python)
    summary = {
        "output": str(output),
        "availability": manifest["availability"],
        "bars": len(bars),
        "strategy": STRATEGY,
        "engineering": comparison["verdict"],
        "strategy_eligibility": "development_only",
        "account_authorized": False,
        "comparison": {k: v for k, v in comparison.items() if k != "fills"},
        "report": str(output / "report.json"),
        "trades": reference["summary"]["trades"],
        "frozen_hash": frozen_hash,
    }
    _write(output / "F03.json", summary)
    return summary
