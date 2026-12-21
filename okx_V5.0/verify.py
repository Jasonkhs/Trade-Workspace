"""离线验收汇总。只读取规范、测试结果和源文件，绝不参与下单、撮合或账本计算。"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
ID_PATTERN = re.compile(r"(?<![A-Z0-9])(T\d{2}|M\d{2}[-_]A\d)(?![A-Z0-9])", re.I)
OUTCOMES = {
    "failed": "失败",
    "skipped": "跳过",
    "incomplete": "未完成",
    "passed": "断言通过",
    "unmapped": "未关联",
}


def criterion_ids(label: str) -> list[str]:
    """只取显式标注的编号，不从范围推断中间项均有覆盖。"""
    return sorted(
        {code.upper().replace("_", "-") for code in ID_PATTERN.findall(label)}
    )


def status(phases: dict[str, str]) -> str:
    if "failed" in phases.values():
        return "failed"
    if "skipped" in phases.values():
        return "skipped"
    if any(phases.get(x) != "passed" for x in ("setup", "call", "teardown")):
        return "incomplete"
    return "passed"


class Evidence:
    """按子用例保存准备、运行和清理结果，包括异常结束和未运行项。"""

    def __init__(self):
        self.cases = {}
        self.collection_issues = []

    def pytest_collectreport(self, report):
        if not report.passed:
            self.collection_issues.append((report.nodeid, report.outcome))

    def pytest_collection_finish(self, session):
        for item in session.items:
            source, line, _name = item.location
            description = inspect.getdoc(getattr(item, "obj", None)) or ""
            name = getattr(item, "originalname", None) or item.name.partition("[")[0]
            self.cases[item.nodeid] = {
                "source": f"{source}:{line + 1}" if line is not None else source,
                "labels": criterion_ids(name + "\n" + description),
                "description": description,
                "phases": {},
                "duration": 0.0,
            }

    def pytest_runtest_logreport(self, report):
        case = self.cases[report.nodeid]
        case["duration"] = round(case["duration"] + report.duration, 6)
        outcome = report.outcome
        if hasattr(report, "wasxfail") and outcome != "failed":
            outcome = "skipped"
        case["phases"][report.when] = outcome
        if outcome != "passed":
            case["first_issue"] = case.get(
                "first_issue", str(report.longrepr or outcome)[:1500]
            )


def group_result(cases: dict, criterion: str) -> dict:
    linked = [name for name, case in cases.items() if criterion in case["labels"]]
    statuses = {cases[name]["outcome"] for name in linked}
    verdict = next((s for s in OUTCOMES if s in statuses), "unmapped")
    return {"id": criterion, "outcome": verdict, "evidence": linked}


def source_files() -> dict[str, str]:
    paths = [*ROOT.glob("*.py"), ROOT / "pytest.ini", ROOT / "OKX-V5.cmd"]
    for folder in ("v5", "tests", "examples", "acceptance"):
        paths.extend(
            path
            for path in (ROOT / folder).rglob("*")
            if path.is_file()
            and path.suffix.lower()
            in {".py", ".json", ".csv", ".jsonl", ".css", ".js", ".html", ".toml"}
        )
    return {
        path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(paths)
    }


def run_checks(directory: Path, evidence: Evidence) -> dict:
    ruff = shutil.which("ruff")
    checks = {}
    for name, args in (("lint", ["check"]), ("format", ["format", "--check"])):
        path = directory / f"{name}.txt"
        if not ruff:
            path.write_text("找不到 Ruff，检查未运行。", encoding="utf-8")
            checks[name] = {"exit_code": None, "file": path.name}
            continue
        command = [ruff, *args, "--no-cache", "."]
        with path.open("wb") as log:
            result = subprocess.run(
                command, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT, check=False
            )
        checks[name] = {
            "exit_code": result.returncode,
            "command": command,
            "file": path.name,
        }
    # 不接受外部传入的 -k 等过滤条件，以免误将子集当作全量验收。
    os.environ.pop("PYTEST_ADDOPTS", None)
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    args = ["-vv", "--tb=short", "-ra", "--color=no", "tests"]
    with (directory / "pytest.txt").open("w", encoding="utf-8") as log:
        with redirect_stdout(log), redirect_stderr(log):
            code = pytest.main(args, plugins=[evidence])
    checks["pytest"] = {
        "exit_code": int(code),
        "command": ["python", "-B", "-m", "pytest", *args],
        "file": "pytest.txt",
    }
    return checks


def write_matrix(directory: Path, criteria: dict, result: dict) -> None:
    lines = [
        "# F07 · v5.0 离线验收",
        "",
        f"运行于 {result['started_at']}。工程检查{'完成且通过' if result['ok'] else '未全部通过'}。",
        f"共 {len(result['cases'])} 个实际收集的测试项。代码与输入清单见 [result.json](result.json)。",
        "每行汇总显式关联测试的断言结果。覆盖是否充分另由复核者判断。编号有交叉，不能相加。未签发策略资格、交易权限或解锁许可。",
        "",
        "[测试原始记录](pytest.txt) · [代码检查](lint.txt) · [格式检查](format.txt)",
        "",
    ]
    for group, title in (("system", "系统场景"), ("modules", "模块用例")):
        rows = result[group]
        lines.extend([f"## {title}", ""])
        counts = Counter(row["outcome"] for row in rows)
        lines.extend(["，".join(f"{OUTCOMES[k]} {v}" for k, v in counts.items()), ""])
        for definition, row in zip(criteria[group], rows, strict=True):
            lines.extend(
                [
                    f"### {row['id']} · {OUTCOMES[row['outcome']]}",
                    "",
                    definition["stimulus"],
                    "",
                    definition["expected"],
                    "",
                ]
            )
            for name in row["evidence"]:
                case = result["cases"][name]
                lines.append(
                    f"- {OUTCOMES[case['outcome']]} {case['source']}  `{name}`"
                )
            if not row["evidence"]:
                lines.append("没有找到相应测试标记，需补证。")
            lines.append("")
    (directory / "F07.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    os.chdir(ROOT)
    started = datetime.now(UTC)
    directory = ROOT / "runs" / started.strftime("verify-%Y%m%dT%H%M%S%fZ")
    directory.mkdir(parents=True, exist_ok=False)
    print(f"验收目录 {directory}", flush=True)
    criteria = json.loads(
        (ROOT / "acceptance/criteria.json").read_text(encoding="utf-8")
    )
    files = source_files()
    evidence = Evidence()
    checks = run_checks(directory, evidence)
    for case in evidence.cases.values():
        case["outcome"] = status(case["phases"])
    groups = {
        key: [group_result(evidence.cases, item["id"]) for item in criteria[key]]
        for key in ("system", "modules")
    }
    known_ids = {row["id"] for rows in groups.values() for row in rows}
    complete_registry = [row["id"] for row in groups["system"]] == [
        f"T{i:02}" for i in range(1, 39)
    ] and [row["id"] for row in groups["modules"]] == [
        f"M{m:02}-A{a}" for m in range(1, 10) for a in range(1, 6)
    ]
    found_ids = {label for case in evidence.cases.values() for label in case["labels"]}
    unknown_ids = sorted(found_ids - known_ids)
    stable = files == source_files()
    ok = (
        stable
        and all(check["exit_code"] == 0 for check in checks.values())
        and not evidence.collection_issues
        and not unknown_ids
        and all(c["outcome"] == "passed" for c in evidence.cases.values())
        and all(row["outcome"] == "passed" for rows in groups.values() for row in rows)
        and complete_registry
    )
    result = {
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "python": sys.version,
        "pytest": pytest.__version__,
        "checks": checks,
        "files": files,
        "unchanged": stable,
        "unknown_ids": unknown_ids,
        "complete_registry": complete_registry,
        "cases": evidence.cases,
        "collection_issues": evidence.collection_issues,
        **groups,
        "ok": ok,
    }
    (directory / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    write_matrix(directory, criteria, result)
    print("工程检查", {name: check["exit_code"] for name, check in checks.items()})
    print(
        "实际测试", dict(Counter(case["outcome"] for case in evidence.cases.values()))
    )
    for key, group in groups.items():
        print(key, dict(Counter(row["outcome"] for row in group)))
        for outcome in ("failed", "incomplete", "skipped", "unmapped"):
            affected = [r["id"] for r in group if r["outcome"] == outcome]
            if affected:
                print(OUTCOMES[outcome], " ".join(affected))
    if not stable:
        print("运行期间源码或输入发生变化，须重验。")
    if not complete_registry:
        print("验收清单的编号或顺序与 R3 不符，须核对。")
    if unknown_ids or evidence.collection_issues:
        print("未知编号或收集异常", unknown_ids, evidence.collection_issues)
    print("验收汇总", directory / "F07.md")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
