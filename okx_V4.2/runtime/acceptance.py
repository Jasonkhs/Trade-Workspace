"""草案 §8 离线验收。每次使用独立新目录，任何缺失证据均按失败处理。"""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from traceback import extract_tb
from xml.etree import ElementTree

from . import engine, isolation, journal, reconcile, supervisor

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT.parent / "okx_V4.2_evidence"
TITLES = (
    "连续断网与恢复",
    "三处强杀与查单",
    "保护成交与残仓",
    "保护参数差异",
    "资金费与余额",
    "双进程争锁",
    "基线与回放",
    "端口耗尽",
    "时钟与休眠",
    "存储故障",
    "升级回滚",
    "秘密脱敏",
    "外部干预",
    "通知补发",
    "小时幂等与过期",
)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, data):
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )


def regression(folder):
    reports = {}
    cases = {}
    results = {}
    for version, suites in {
        "v4": ("main", "factor", "equivalence"),
        "v41": ("main", "equivalence", "accepted", "rejected"),
        "v42": ("main", "factor", "pme", "equivalence", "accepted", "rejected"),
    }.items():
        for suite in suites:
            name = f"{version}-{suite}"
            latest = max(
                (BASE / "checks").glob(name + "-*/report.json"),
                key=lambda p: p.stat().st_mtime_ns,
            )
            report = read(latest)
            assert report["exit"] == 0 and report["manifest"] == digest(
                BASE / "source_manifest.json"
            ), name
            for file, expected in report["hashes"].items():
                assert digest(latest.parent / file) == expected, name
            if name == "v42-main":
                sources = read(latest.parent / "sources.json")
                assert sources and all(
                    digest(ROOT / file) == value for file, value in sources.items()
                )
            reports[name] = {
                "report": str(latest),
                "sha256": digest(latest),
                "count": report.get("count"),
            }
            if "count" in report:
                tree = ElementTree.parse(latest.parent / "tests.xml")
                assert not any(
                    tree.findall(".//" + tag) for tag in ("failure", "error", "skipped")
                ), name
                cases[name] = set(
                    (latest.parent / "cases.txt")
                    .read_text(encoding="utf-8")
                    .splitlines()
                )
                assert len(cases[name]) == report["count"] > 0, name
            else:
                results[name] = latest.parent / "result.json"
    for suite in ("main", "factor"):
        assert cases["v4-" + suite] <= cases["v42-" + suite], suite
    for version in ("v4", "v41"):
        assert (
            read(results[version + "-equivalence"])["results"]
            == read(results["v42-equivalence"])["results"]
        )
    hashes = {}
    for fixture in ("accepted", "rejected"):
        path = folder / (fixture + ".json")
        subprocess.run(
            [
                sys.executable,
                "-B",
                "run.py",
                "replay-v41",
                "--fixture",
                fixture,
                "--check-expected",
                "--output",
                str(path),
            ],
            cwd=ROOT,
            capture_output=True,
            check=True,
            timeout=90,
        )
        hashes[fixture] = digest(path)
        assert (
            digest(results["v41-" + fixture])
            == digest(results["v42-" + fixture])
            == hashes[fixture]
        )
    return {"passed": True, "reports": reports, "replays": hashes}


def verify_backup():
    hashes = read(BASE / "sealed.json")["sha256"]
    assert hashes and all(
        digest(BASE / "sealed" / file) == value for file, value in hashes.items()
    )
    return hashes["orders.sqlite3"]


def migrate_copy(path):
    """从空内存库抽取实际建表语句，避免组件构造函数在迁移事务内提前提交。"""
    with closing(sqlite3.connect(":memory:")) as template:
        engine.OfflineEngine(template, test_mode=False)
        journal.Journal(template)
        ddl = template.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name GLOB 'v42_*' "
            "AND tbl_name <> 'v42_meta' AND sql IS NOT NULL ORDER BY rowid"
        ).fetchall()

    def initialize(db):
        for (sql,) in ddl:
            db.execute(sql)

    result = isolation.migrate(path, initialize)
    assert result["ok"] and result["old_reads_match"] and result["legacy_frozen"]
    with closing(sqlite3.connect(path)) as db:
        runtime = engine.OfflineEngine(db, test_mode=False)
        journal.Journal(db)
        status = runtime.supervisor.status()
        assert status["blocked"] and not runtime.supervisor.can_open()
        assert status["freeze"]["inherited_active"] >= 1
        result["retained"] = [
            row[0]
            for row in db.execute("SELECT reason FROM safety_latches WHERE active=1")
        ]
        assert "demo_loop_repeated_errors" in result["retained"]
        assert db.execute("select count(*) from v42_intent").fetchone()[0] == 0
    return result


def scenario(folder, number):
    if number == 7:
        return regression(folder)
    path = folder / "case.sqlite3"
    if number in (6, 10, 11):
        expected = verify_backup()
        shutil.copyfile(BASE / "sealed" / "orders.sqlite3", path)
        assert digest(path) == expected
        data = isolation.exercise(path, number)
        if number == 11:
            data["runtime_migration"] = migrate_copy(path)
        assert verify_backup() == expected
        return data
    module = (
        journal
        if number in (2, 15)
        else reconcile
        if number in (3, 4, 5, 13)
        else supervisor
    )
    with closing(sqlite3.connect(path)) as db:
        data = module.exercise(db, number)
        db.commit()
        assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
        return data


def failure(exc):
    return {
        "passed": False,
        "error": type(exc).__name__,
        "locations": [
            f"{Path(f.filename).name}:{f.lineno}" for f in extract_tb(exc.__traceback__)
        ],
    }


def run(output: Path) -> dict:
    if not __debug__:
        raise RuntimeError("请启用 Python 断言")
    output = output.resolve()
    if "sealed" in (part.lower() for part in output.parts):
        raise ValueError("只读备份不可作为输出")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("验收目录必须为空")
    with isolation.writer_lock(ROOT / "storage" / "v42-offline.lock"):
        return collect(output)


def collect(output):
    rows = []
    for number, title in enumerate(TITLES, 1):
        folder = output / f"{number:02d}"
        folder.mkdir()
        try:
            data = scenario(folder, number)
            save(folder / "result.json", data)
        except Exception as exc:
            data = failure(exc)
            save(folder / "result.json", data)
        rows.append(
            {
                "id": number,
                "title": title,
                "passed": data.get("passed", data.get("ok")) is True,
            }
        )
    temp = output / "cycle.sqlite3"
    try:
        with closing(sqlite3.connect(temp)) as db:
            cycle = engine.exercise_cycle(db)
            payload = engine.read_monitor(db)
            payload["scenario_results"] = rows
            payload["blocked"] = True
            payload["reasons"].append("离线演练结束，禁止连接交易所和发送订单")
            if not cycle["passed"] or not all(row["passed"] for row in rows):
                payload["alerts"].append("离线验收未通过")
            db.execute(
                "update v42_monitor set payload=? where id=1",
                (json.dumps(payload, ensure_ascii=False),),
            )
            db.commit()
            assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
        save(output / "cycle.json", cycle)
        temp.rename(output / "monitor.sqlite3")
    except Exception as exc:
        cycle = failure(exc)
        save(output / "cycle.json", cycle)
    summary = {
        "mode": "offline",
        "passed": cycle["passed"] is True and all(row["passed"] for row in rows),
        "cycle": cycle["passed"],
        "scenarios": rows,
    }
    save(output / "summary.json", summary)
    save(
        output / "sha256.json",
        {
            path.relative_to(output).as_posix(): digest(path)
            for path in sorted(output.rglob("*"))
            if path.is_file()
        },
    )
    return summary
