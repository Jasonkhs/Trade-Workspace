"""只读核对研究的本地冻结产物、中央登记副本和独立工程对照。"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from v5.data import SPOT
from v5.data.contracts import digest, instant
from v5.strategy.registry import ResearchRegistry
from v5.strategy.spot import native_request

FILES = {
    "F01.json",
    "F02.json",
    "trials.json",
    "signals.json",
    "report.json",
    "replay.csv",
}
FIELDS = {
    "ts",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "signal",
    "position",
    "execution_cost",
    "equity_curve",
}
SHA = re.compile("[0-9a-f]{64}")


def _require(ok, field):
    if not ok:
        raise ValueError(f"研究证据核验未通过（{field}）")


def _unique(pairs):
    value = dict(pairs)
    _require(len(value) == len(pairs), "重复 JSON 字段")
    return value


def _invalid_constant(_):
    raise ValueError("研究证据包含非有限数值")


def _load(directory, name, versions=None):
    path = directory / name
    _require(
        not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1, name
    )
    raw = path.read_bytes()
    if versions is not None:
        _require(hashlib.sha256(raw).hexdigest() == versions["files"][name], name)
    if name == "replay.csv":
        return raw.decode("utf-8")
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_constant)


def _freeze(directory, registry):
    frozen = _load(directory, "frozen.json")
    _require(
        isinstance(frozen, dict)
        and re.fullmatch("development-[a-f0-9]{32}", frozen["run_id"]),
        "研究身份",
    )
    central = registry.export_frozen_signals(
        frozen["run_id"], ids=[SPOT], expected_hash=frozen["fingerprint"]
    )
    expected = {
        "run_id": central["run_id"],
        "fingerprint": central["fingerprint"],
        "versions": central["versions"],
        "instrument_ids": [SPOT],
        "phase": "development",
        "trading_enabled": False,
    }
    _require(digest(frozen) == digest(expected), "冻结清单")
    versions = central["versions"]
    _require(
        set(versions["files"]) == FILES and versions["package"] == "v5.0",
        "冻结文件集合",
    )
    _require(
        all(SHA.fullmatch(value) for value in versions["files"].values()), "文件指纹"
    )
    signals = _load(directory, "signals.json", versions)
    _require(
        isinstance(signals, list)
        and signals
        and digest(signals) == digest(central["sequence"]),
        "已冻结信号",
    )
    return frozen, signals


def _trace(directory, versions, protocol, signals, summary):
    raw = _load(directory, "replay.csv", versions)
    reader = csv.DictReader(io.StringIO(raw, newline=""))
    _require(
        len(reader.fieldnames or []) == len(FIELDS)
        and set(reader.fieldnames) == FIELDS,
        "回放列",
    )
    start = instant(protocol["start"])
    end = instant(protocol["end"])
    _require(
        len(signals) == summary["bars"] == (end - start) / timedelta(hours=1),
        "样本覆盖",
    )
    trace = []
    peak = 1.0
    first = None
    position = 0.0
    trades = []
    for i, row in enumerate(reader):
        _require(i < len(signals) and set(row) == FIELDS, "回放长度或字段")
        row["ts"] = int(row["ts"])
        row["signal"] = int(row["signal"])
        for key in ("equity_curve", "position", "execution_cost"):
            row[key] = float(row[key])
            _require(math.isfinite(row[key]), "回放数值")
        when = datetime.fromtimestamp(row["ts"] / 1000, UTC)
        _require(
            when == start + timedelta(hours=i) and row["signal"] in (0, 1), "回放时刻"
        )
        _require(row["position"] in (0, 1) and row["execution_cost"] >= 0, "仓位和成本")
        _require(
            signals[i]["instrument_ids"] == [SPOT]
            and instant(signals[i]["available_at"]) >= when + timedelta(hours=1),
            "信号可得时点",
        )
        value = row["equity_curve"]
        opening = float(row["open"])
        _require(value > 0 and math.isfinite(opening) and opening > 0, "开盘价和净值")
        first = first or opening
        peak = max(value, peak)
        row.update(benchmark=opening / first, drawdown=value / peak - 1)
        trace.append(row)
        if position != row["position"]:
            trades.append(
                {
                    "ts": row["ts"],
                    "side": "buy" if row["position"] else "sell",
                    "price": row["open"],
                    "cost": row["execution_cost"],
                    "equity": value,
                }
            )
            position = row["position"]
    _require(
        len(trace) == len(signals)
        and len(trades) == summary["trades"] * 2
        and position == 0,
        "回放规模或末尾仓位",
    )
    _require(
        abs(trace[-1]["equity_curve"] - 1 - summary["net_return"]) < 1e-12
        and abs(trace[-1]["benchmark"] - 1 - summary["benchmark_return"]) < 1e-12
        and abs(min(r["drawdown"] for r in trace) + summary["max_drawdown"]) < 1e-12,
        "净值与报告指标",
    )
    return trace, trades


def _trials(directory, frozen, protocol):
    rows = _load(directory, "trials.json", frozen["versions"])
    _require(isinstance(rows, list) and len(rows) == protocol["budget"], "试验数")
    result = []
    for i, trial in enumerate(rows, 1):
        _require(
            trial["attempt"] == i
            and trial["study_id"] == frozen["run_id"]
            and trial["protocol_hash"] == digest(protocol)
            and trial["simulation"] is True,
            "试验立项",
        )
        result.append(
            {
                key: trial[key]
                for key in ("attempt", "candidate", "verdict", "hard_drop")
            }
        )
    return result


def _comparison(directory, registry, frozen, report, trace):
    run_id, expected = frozen["run_id"], frozen["fingerprint"]
    current = registry.export_comparison(run_id, expected_hash=expected)
    file = directory / "comparison.json"
    _require(not file.is_symlink(), "对照文件")
    saved = _load(directory, "comparison.json") if file.exists() else None
    result = {"verdict": "not_run"}
    if current is not None:
        _require(saved is not None and digest(saved) == digest(current), "独立对照内容")
        _require(
            current["run_id"] == run_id and current["frozen_hash"] == expected,
            "独立对照身份",
        )
        versions = frozen["versions"]
        _require(
            current["adapter_sha256"] == versions["code"]["ft_native.py"],
            "对照代码版本",
        )
        if "native_input_hash" in versions:
            _require(
                current["native_config_hash"] == versions["native_config_hash"]
                and current["frozen_input_hash"] == versions["native_input_hash"]
                and current["frozen_input_hash"]
                == digest(native_request(trace, versions["fee_rate"])),
                "对照输入与配置",
            )
        else:
            # 旧报告的冻结请求按字符串序列保存。这个分支只核对受登记保护的历史产物。
            legacy = {
                "pair": "BTC/USDT",
                "timeframe": "1h",
                "fee_rate": versions["fee_rate"],
                "rows": [
                    {
                        k: r[k]
                        for k in (
                            "ts",
                            "open",
                            "high",
                            "low",
                            "close",
                            "volume",
                            "signal",
                        )
                    }
                    for r in trace
                ],
            }
            _require(current["frozen_input_hash"] == digest(legacy), "旧对照输入")
        _require(current["verdict"] in ("matched", "mismatch", "no_trades"), "对照结论")
        _require(
            current["reference_trades"] == report["summary"]["trades"]
            and current["reference_return"] == report["summary"]["net_return"],
            "对照基线",
        )
        _require(
            (current["verdict"] == "mismatch") == bool(current["first_difference"]),
            "对照首处差异",
        )
        result = current
    elif saved is not None:
        # 兼容只留下文件、未保存独立登记副本的早期演练，绝不展示其数值或结论。
        _require(
            isinstance(saved, dict)
            and "run_id" not in saved
            and "frozen_hash" not in saved,
            "未登记的对照",
        )
        result = {"verdict": "unregistered"}
    later = False
    if (directory / "F03.json").exists():
        form = _load(directory, "F03.json")
        _require(
            form["frozen_hash"] == expected
            and form["strategy"] == report["strategy"]
            and form["strategy_eligibility"] == "development_only"
            and form["account_authorized"] is False
            and digest(form.get("availability")) == digest(report.get("availability"))
            and form["bars"] == len(trace)
            and form["trades"] == report["summary"]["trades"],
            "F03 研究摘要",
        )
        if form["engineering"] == "not_run":
            later = saved is not None
            _require(form["comparison"] == {"verdict": "not_run"}, "F03 未测状态")
        else:
            _require(
                saved is not None and form["engineering"] == saved["verdict"],
                "F03 对照状态",
            )
            _require(
                digest(form["comparison"])
                == digest({k: v for k, v in saved.items() if k != "fills"}),
                "F03 对照摘要",
            )
    else:
        _require((directory / "comparison_error.json").is_file(), "F03 研究摘要")
        later = saved is not None
    if current is None and (directory / "comparison_error.json").exists():
        error = _load(directory, "comparison_error.json")
        if "frozen_file_hash" in error:
            _require(
                error["status"] == "blocked"
                and error["frozen_file_hash"]
                == hashlib.sha256((directory / "frozen.json").read_bytes()).hexdigest(),
                "对照失败记录",
            )
        else:
            _require(error["frozen_hash"] == expected, "对照失败记录")
        result = {"verdict": "failed"}
        later = (directory / "F03.json").exists()
    return result, later


def read_study(directory: str | Path) -> dict:
    directory = Path(directory)
    _require(
        not directory.drive.startswith("\\\\")
        and not directory.is_symlink()
        and directory.is_dir(),
        "本地研究目录",
    )
    directory = directory.resolve(strict=True)
    _require(not directory.drive.startswith("\\\\"), "本地研究目录")
    registry = ResearchRegistry(read_only=True)
    frozen, signals = _freeze(directory, registry)
    versions = frozen["versions"]
    protocol = _load(directory, "F01.json", versions)
    _require(
        protocol["run_id"] == frozen["run_id"]
        and protocol["phase"] == "development"
        and protocol["final_allowed"] is False
        and protocol["frequency"] == "1h",
        "F01 立项",
    )
    source = _load(directory, "F02.json", versions)
    _require(
        source["slice_hash"] == versions["input"]
        and source["products"] == [SPOT]
        and source["timezone"] == "UTC"
        and source["delay_seconds"] == protocol["release_delay_seconds"],
        "F02 切片",
    )
    source.pop("coverage", None)
    trials = _trials(directory, frozen, protocol)
    report = _load(directory, "report.json", versions)
    _require(
        report["run_id"] == frozen["run_id"]
        and report["phase"] == "development"
        and report["strategy"] == versions["strategy"]
        and report["strategy_eligibility"] == "development_only"
        and digest(report.get("availability")) == digest(source.get("availability"))
        and report["account_authorized"] is False,
        "研究报告",
    )
    if "availability" in source:
        evidence = source["availability"]
        _require(
            evidence["total"] == source["records"]
            and evidence["decision_delay_seconds"] == source["delay_seconds"]
            and sum(item["total"] for item in evidence["sources"]) == evidence["total"],
            "可得时点和样本规模",
        )
        fields = ("observed", "estimated", "unknown")
        for item in (evidence, *evidence["sources"]):
            _require(
                item["total"] > 0
                and sum(item["counts"][key] for key in fields) == item["total"]
                and all(
                    0 <= item["ratios"][key] <= 1
                    and abs(item["ratios"][key] - item["counts"][key] / item["total"])
                    < 1e-10
                    for key in fields
                ),
                "可得时点占比",
            )
    for fold in report["folds"]:
        fold["included"] = len(fold.pop("included_labels"))
        fold["excluded"] = len(fold.pop("exclusions"))
    for cut in report["causality"]["checks"]:
        _require(
            cut["first_difference"] is None
            and 0 < cut["prefix"] < len(signals)
            and cut["fingerprint"] == digest(signals[: cut["prefix"]]),
            "截断重算",
        )
    trace, trades = _trace(directory, versions, protocol, signals, report["summary"])
    comparison, later = _comparison(directory, registry, frozen, report, trace)
    return {
        "directory": directory,
        "protocol": protocol,
        "source": source,
        "frozen": frozen,
        "trials": trials,
        "report": report,
        "trace": trace,
        "trades": trades,
        "comparison": comparison,
        "later": later,
    }
