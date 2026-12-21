"""复核已完成的一轮运行。只读回放清单指定的固定文件，核对完整性和跨文件业务关联。"""

from __future__ import annotations

import re
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

from ._evidence import (
    HEXADECIMAL,
    MonitorError,
    amount,
    canonical,
    decode,
    digest,
    identity,
    parse_time,
    path_guard,
    read_bytes,
    require,
    run_path,
)

BASE = frozenset(
    """
audit.json backtest.json costs.json economic.json equity.json events.jsonl external.json
fills.json ledger.json manifest.json market.sqlite3 rounds.json state.json summary.json
trading.sqlite3 venue.json
""".split()
)
PAUSED = {"pause.json", "venue-checkpoint.json", "resume.json"}
ARCHIVED = {"archive.sqlite3", "archive-source.json", "archive-signals.json"}
KINDS = {
    "M01": {"source"},
    "M02": {"market", "revision"},
    "M03": {"signal", "history"},
    "M04": {"plan", "blocked"},
    "M05": {"review"},
    "M06": {"submission", "query", "cancel", "report", "protection_fill"},
    "M07": {"accounting", "reconciliation"},
    "M08": {
        "start",
        "finish",
        "pause",
        "restart",
        "skipped_action",
        "heartbeat",
        "market_event",
    },
}


def _same(left, right, where):
    # 逐字比较类型，True 不能冒充整数 1。
    require(canonical(left) == canonical(right), where)


def _rows(directory: Path) -> dict:
    directory = run_path(directory)
    first = read_bytes(directory / "integrity.json")
    checks = decode(first)
    require(checks.get("status") == "completed", "integrity.incomplete")
    files = checks["files"]
    expected = (
        BASE
        | (PAUSED if PAUSED.intersection(files) else set())
        | (ARCHIVED if ARCHIVED.intersection(files) else set())
    )
    require(isinstance(files, dict) and set(files) == expected, "integrity.file_set")
    result = {"integrity": checks}
    for name, fingerprint in files.items():
        path = directory / name
        require(
            isinstance(fingerprint, str) and HEXADECIMAL.fullmatch(fingerprint),
            "integrity.digest",
        )
        if name.endswith(".sqlite3"):
            path_guard(path)
            require(
                path.is_file() and path.stat().st_nlink == 1,
                "database.missing_or_linked",
            )
            hashed = sha256()
            with path.open("rb") as file:
                for chunk in iter(lambda: file.read(1024 * 1024), b""):
                    hashed.update(chunk)
            actual = hashed.hexdigest()
        else:
            raw = read_bytes(path)
            actual = sha256(raw).hexdigest()
        require(actual == fingerprint, "integrity.changed")
        if name == "events.jsonl":
            result["events"] = [decode(line) for line in raw.splitlines()]
        elif name.endswith(".json"):
            result[path.stem] = decode(raw)
    require(first == read_bytes(directory / "integrity.json"), "integrity.changed")
    return result


def _manifest(records: dict):
    manifest = records["manifest"]
    scope = identity(manifest)
    require(
        scope["version"] == "5.0.0"
        and manifest["schema_version"] == "1.0"
        and manifest["timezone"] == "UTC",
        "manifest.version",
    )
    require(
        scope["environment"] == "offline"
        and scope["account_id"] == "sim-A"
        and re.fullmatch("[a-f0-9]{32}", scope["run_id"]),
        "manifest.scope",
    )
    require(manifest["mode"] in ("replay", "paper", "shadow"), "manifest.mode")
    inputs = {name: manifest[name] for name in ("scenario", "mode", "fault", "limits")}
    require(digest(inputs) == scope["input_fingerprint"], "manifest.input")
    require(
        manifest["sources"] and digest(manifest["sources"]) == manifest["code_commit"],
        "manifest.code",
    )
    require(
        all(HEXADECIMAL.fullmatch(x) for x in manifest["sources"].values()),
        "manifest.sources",
    )
    require(
        HEXADECIMAL.fullmatch(manifest["source_sha256"])
        and HEXADECIMAL.fullmatch(manifest["venue_manifest_id"]),
        "manifest.source_digest",
    )
    limits = manifest["limits"]
    require(
        limits["synthetic"] is True and limits["environment"] == "offline",
        "manifest.authorization",
    )
    scenario = manifest["scenario"]
    execution = dict(scenario["execution"])
    if manifest["fault"] == "timeout":
        execution.update(drop_ack=True, empty_queries=1)
    if manifest["fault"] == "venue-reject":
        execution["reject_order"] = True
    config = {k: manifest[k] for k in ("mode", "fault", "limits")}
    config["execution"] = execution
    variants = [digest({**config, "ema": scenario.get("ema")})]
    if "ema" not in scenario:
        # 第一批第 08 章回放生成时尚未提供 EMA 配置槽。
        variants.append(digest(config))
    require(manifest["config_hash"] in variants, "manifest.config")
    require(
        ("archive" in scenario) == ("archive-signals" in records), "manifest.archive"
    )
    for key in ("integrity", "summary"):
        _same(identity(records[key]), scope, "scope." + key)
    for row in (records["external"], records["venue"]["original_account"]):
        for key in ("environment", "account_id", "run_id"):
            require(row[key] == scope[key], "scope.account")
    backtest = records["backtest"]
    for key in ("run_id", "code_commit", "config_hash"):
        require(backtest[key] == manifest[key], "scope.backtest")
    require(
        backtest["data_version"]
        == digest(
            [item["inputs"]["manifest"]["fingerprint"] for item in records["rounds"]]
        )
        and backtest["universe_version"] == digest(manifest["universe"]),
        "backtest.inputs",
    )
    _same(backtest["cost_attribution"], records["costs"], "backtest.costs")
    if "pause" in records:
        saved = records["pause"]
        resume = records["resume"]
        _same(identity(saved), scope, "scope.pause")
        _same(identity(resume), scope, "scope.resume")
        require(
            saved["fingerprint"]
            == digest({k: v for k, v in saved.items() if k != "fingerprint"}),
            "pause.changed",
        )
        require(
            saved["status"] == "paused"
            and resume["next_step"] == saved["next_step"]
            and resume["checkpoint_sha256"]
            == records["integrity"]["files"]["pause.json"],
            "pause.identity",
        )
        for key in ("manifest.json", "venue-checkpoint.json"):
            require(
                saved["files"][key] == records["integrity"]["files"][key], "pause.files"
            )
        state = records["venue-checkpoint"]["state"]
        require(
            state["manifest_id"] == manifest["venue_manifest_id"]
            and records["venue-checkpoint"]["sha256"] == digest(state)
            and state["scope"]
            == {key: scope[key] for key in ("account_id", "run_id", "environment")},
            "pause.venue",
        )
    if "archive-signals" in records:
        frozen = records["archive-signals"]
        source = records["archive-source"]
        require(
            frozen["run_id"] == scope["run_id"]
            and frozen["instrument_ids"] == ["BTC-USDT"]
            and frozen["fingerprint"]
            == digest({k: v for k, v in frozen.items() if k != "fingerprint"})
            and source["source_sha256"] == scenario["archive"]["source_sha256"],
            "archive.binding",
        )
        _same(
            frozen["versions"],
            {
                "code": manifest["code_commit"],
                "config": manifest["config_hash"],
                "inputs": manifest["input_fingerprint"],
                "slice": source["slice_hash"],
            },
            "archive.versions",
        )
        _same(
            frozen["sequence"],
            [e["body"] for e in records["events"] if e["kind"] == "history"],
            "archive.history",
        )
    return scope


def _nested_scope(value, scope):
    if isinstance(value, list):
        for item in value:
            _nested_scope(item, scope)
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("run_id", "account_id", "environment", "input_fingerprint"):
                require(item == scope[key], "scope.nested")
            _nested_scope(item, scope)


def _chains(records: dict, scope: dict):
    events = records["events"]
    prior = "0" * 64
    last = None
    rounds = {r["decision_id"] for r in records["rounds"]}
    grouped = defaultdict(list)
    for i, row in enumerate(events, 1):
        require(identity(row) == scope, "scope.event")
        require(row["event_id"] == f"R{i:06d}", "event.sequence")
        require(row["kind"] in KINDS.get(row["source"], set()), "event.source")
        require(
            isinstance(row["body"], dict)
            and (row["decision_id"] is None or row["decision_id"] in rounds),
            "event.link",
        )
        at = parse_time(row["at"])
        require(last is None or last <= at, "event.clock")
        require(prior == row["previous_hash"], "event.previous")
        prior = digest({k: v for k, v in row.items() if k != "fingerprint"})
        require(prior == row["fingerprint"], "event.changed")
        grouped[row["decision_id"], row["kind"]].append(row["body"])
        last = at
    require(
        events and events[0]["kind"] == "start" and events[-1]["kind"] == "finish",
        "event.incomplete",
    )
    require(
        sum(row["kind"] in ("start", "finish") for row in events) == 2,
        "event.duplicate_boundary",
    )
    require(
        prior
        == records["integrity"]["last_event_hash"]
        == records["summary"]["last_event_hash"],
        "event.end",
    )
    if "pause" in records:
        pause = records["pause"]
        pos = pause["event_count"]
        require(
            events[pos - 1]["fingerprint"] == pause["last_event_hash"]
            and events[pos - 1]["kind"] == "pause"
            and events[pos]["kind"] == "restart",
            "event.resume",
        )
    prior = ""
    for seq, row in enumerate(records["audit"], 1):
        require(
            row["run_id"] == scope["run_id"]
            and row["seq"] == seq
            and row["previous_hash"] == prior,
            "audit.sequence",
        )
        if row["at"] is not None:
            parse_time(row["at"])
        prior = digest([prior, row["run_id"], row["kind"], row["at"], row["payload"]])
        require(prior == row["fingerprint"], "audit.changed")
    require(
        records["audit"] and records["audit"][0]["kind"] == "initial",
        "audit.incomplete",
    )
    return grouped


def _rounds(records, grouped):
    manifest = records["manifest"]
    rounds = records["rounds"]
    scenario = manifest["scenario"]
    require(len(rounds) == len(scenario["rounds"]) > 0, "rounds.count")
    for i, row in enumerate(rounds):
        decision = row["decision_id"]
        require(
            decision == f"D{i + 1}"
            and scenario["rounds"][i]["close_time"] == row["close_time"],
            "rounds.identity",
        )
        published = row["inputs"]
        source = published["manifest"]
        require(
            source["fingerprint"]
            == digest({k: v for k, v in source.items() if k != "fingerprint"}),
            "rounds.input",
        )
        require(
            parse_time(row["close_time"]) <= parse_time(published["cutoff"])
            and source["cutoff"] == published["cutoff"],
            "rounds.clock",
        )
        for key in ("market", "features", "spec", "fee", "risk", "signal", "forecast"):
            obj = published.get(key)
            if obj is None:
                continue
            require(
                parse_time(obj["as_of"])
                <= parse_time(obj["available_at"])
                <= parse_time(published["cutoff"]),
                "rounds.availability",
            )
        _same(
            grouped[decision, "source"],
            [{k: source[k] for k in ("raw_ids", "basis", "instrument_id")}],
            "rounds.source",
        )
        _same(
            grouped[decision, "market"],
            [
                {
                    k: published[k]
                    for k in ("market", "features", "spec", "fee", "risk", "manifest")
                }
            ],
            "rounds.market",
        )
        _same(
            grouped[decision, "signal"],
            [{k: published[k] for k in ("signal", "forecast", "status", "reasons")}],
            "rounds.signal",
        )
        for kind in ("plan", "review", "revision"):
            actual = row.get(kind)
            _same(
                grouped[decision, kind],
                [] if actual is None else [actual],
                "rounds." + kind,
            )
        checks = grouped[decision, "reconciliation"]
        require(
            len(checks) == 1
            and checks[0]["reconciliation_id"] == row["reconciliation_id"]
            and checks[0]["status"] == row["reconciliation_status"],
            "rounds.account",
        )
        _same(checks[0]["account"], row["account"], "rounds.account")
        plan = row["plan"]
        if plan:
            require(plan["snapshot"]["decision_id"] == decision, "plan.decision")
            if plan.get("target"):
                require(plan["target"]["decision_id"] == decision, "target.decision")
            require(
                all(r["decision_id"] == decision for r in plan["intents"]),
                "intent.decision",
            )
        if row["review"]:
            require(
                plan and row["review"]["decision_id"] == decision, "review.decision"
            )
            require(
                row["review"]["order_intent_ids"]
                == [i["order_intent_id"] for i in plan["intents"]],
                "review.binding",
            )
        submissions = grouped[decision, "submission"]
        if row["submission"] is not None:
            require(
                len(submissions) == 1
                and row["review"]["action"] in ("allow", "reduce_only")
                and manifest["mode"] != "shadow",
                "submission.review",
            )
            parse_time(submissions[0]["send_at"])
            _same(
                {k: v for k, v in submissions[0].items() if k != "send_at"},
                row["submission"],
                "submission.result",
            )
        else:
            require(not submissions, "submission.link")


def _outcomes(records):
    summary = records["summary"]
    manifest = records["manifest"]
    state = records["state"]
    events = records["events"]
    first = events[0]["body"]
    last = events[-1]["body"]
    require(
        summary["status"] == "completed"
        and summary["strategy_admitted"] is False
        and summary["account_authorized"] is False,
        "summary.authority",
    )
    require(
        summary["at"] == events[-1]["at"] == records["external"]["as_of"], "summary.at"
    )
    _same(first["initial"], manifest["scenario"]["initial"], "start.initial")
    for key in ("config_hash", "venue_manifest_id", "mode", "fault"):
        require(first[key] == manifest[key], "start.identity")
    require(
        summary["mode"] == manifest["mode"] and summary["fault"] == manifest["fault"],
        "summary.mode",
    )
    for key, source in (
        ("round_count", "rounds"),
        ("event_count", "events"),
        ("fill_count", "fills"),
    ):
        _same(summary[key], len(records[source]), "summary." + key)
    for key in ("send", "cancel", "query"):
        _same(summary[key + "_calls"], records["venue"]["calls"][key], "summary.calls")
    _same(last["calls"], records["venue"]["calls"], "finish.calls")
    _same(last["cursor"], state["cursor"], "finish.cursor")
    _same(last["locks"], state["locks"], "finish.locks")
    for key in (
        "cash",
        "collateral",
        "btc",
        "contracts",
        "funding",
        "protection",
        "open_orders",
        "locks",
    ):
        _same(state[key], summary[key], "summary." + key)
    _same(summary["fees"], state["fees"]["USDT"], "summary.fees")
    for key in ("cash", "collateral", "btc", "contracts", "funding", "fees"):
        amount(summary[key])
    for name, key in (("fills", "fills"), ("ledger", "entries")):
        _same(state[key], records[name], name + ".projection")
    fills = [
        (r["instrument_id"], r["order_id"], r["fill_id"]) for r in records["fills"]
    ]
    entries = [r["idempotency_key"] for r in records["ledger"]]
    require(
        len(fills) == len(set(fills)) and len(entries) == len(set(entries)),
        "facts.duplicate",
    )
    for fact in records["fills"] + records["ledger"]:
        require(
            fact["schema_version"] == "1.0"
            and parse_time(fact["available_at"]) <= parse_time(summary["at"]),
            "facts.time",
        )
    checks = [e for e in events if e["kind"] == "reconciliation"]
    require(checks and checks[-1]["at"] == summary["at"], "reconciliation.missing")
    final = checks[-1]["body"]
    require(
        final["status"]
        == summary["reconciliation_status"]
        == last["reconciliation_status"],
        "reconciliation.status",
    )
    _same(final["differences"], summary["differences"], "reconciliation.differences")
    if final["status"] == "matched":
        require(
            not final["differences"]
            and summary["equity"] == final["account"]["equity"],
            "reconciliation.false_match",
        )
        _same(final["account"], state["last_account"], "reconciliation.account")
        for key in (
            "cash",
            "btc",
            "contracts",
            "collateral",
            "spot_entry",
            "perp_entry",
        ):
            require(
                amount(state[key]) == amount(records["external"][key]),
                "reconciliation.balance",
            )
    else:
        require(
            summary["equity"] is None and final["status"] in ("pending", "mismatch"),
            "reconciliation.false_equity",
        )
    known = {e["body"]["reconciliation_id"]: e for e in checks}
    for point in records["equity"]:
        event = known[point["reconciliation_id"]]
        account = (
            event["body"]["account"] if event["body"]["status"] == "matched" else {}
        )
        require(
            event["at"] == point["at"]
            and event["body"]["status"] == point["reconciliation_status"]
            and point["equity"] == account.get("equity")
            and point["drawdown"] == account.get("drawdown"),
            "equity.changed",
        )
    require(
        records["equity"][-1]["reconciliation_id"] == final["reconciliation_id"],
        "equity.incomplete",
    )
    last_round = records["rounds"][-1]
    for result, key in (
        ("last_decision", "decision_id"),
        ("last_outcome", "outcome"),
        ("last_reasons", "reasons"),
    ):
        _same(summary[result], last_round[key], "summary.last_round")


def _cross_check(records):
    """即使单份文件和侧边摘要一同被替换，仍要在另一模块找到同一业务事实。"""
    rows = records["audit"]
    events = records["events"]

    def log(kind):
        return [row["payload"] for row in rows if row["kind"] == kind]

    def delivered(kind):
        return [row["body"] for row in events if row["kind"] == kind]

    plans = log("plan")
    _same(plans, delivered("plan"), "audit.plans")
    _same([p["snapshot"] for p in plans], log("decision_snapshot"), "audit.snapshots")
    reviews = log("risk_decision")
    _same([r["decision"] for r in reviews], delivered("review"), "audit.approvals")
    by_decision = {p["snapshot"]["decision_id"]: p for p in plans}
    for review in reviews:
        plan = by_decision[review["decision"]["decision_id"]]
        require(review["plan_hash"] == digest(plan), "audit.approval_binding")
    _same(log("reconciliation"), delivered("reconciliation"), "audit.reconciliations")
    state = records["state"]
    last = delivered("reconciliation")[-1]
    require(
        last["reconciliation_id"]
        == "R-"
        + digest([records["external"], last["differences"], records["summary"]["at"]])[
            :24
        ],
        "audit.external_reference",
    )
    if last["account"] is not None:
        source = last["account"]["source_versions"]
        require(
            source["evidence"] == digest(records["external"])
            and source["ledger"] == digest(records["ledger"])
            and source["protection"] == digest(state["protection"]),
            "audit.reconciliation_binding",
        )
    ledger = log("ledger")
    _same(
        [entry for batch in ledger for entry in batch["entries"]],
        records["ledger"],
        "audit.entries",
    )
    if ledger:
        _same(
            ledger[-1]["balances"],
            {k: state[k] for k in ledger[-1]["balances"]},
            "audit.balances",
        )
    sent = log("possibly_sent")
    requests = [row for row in records["venue"]["requests"] if row["kind"] == "send"]
    _same(
        [(r["client_order_id"], r["request_hash"]) for r in sent],
        [(r["client_order_id"], r["fingerprint"]) for r in requests],
        "audit.submission",
    )
    _same(len(requests), records["summary"]["send_calls"], "audit.send_calls")
    registered = {row["client_order_id"]: row["intent"] for row in log("registered")}
    for req in requests:
        client = req["client_order_id"]
        _same(
            registered[client],
            records["venue"]["orders"][client]["intent"],
            "audit.intent",
        )
    for fill in records["fills"]:
        asset = "BTC" if fill["instrument_id"] == "BTC-USDT" else fill["instrument_id"]
        require(
            fill["side"] in ("buy", "sell") and amount(fill["quantity"]) > 0,
            "audit.fill_side",
        )
        quantity = amount(fill["quantity"]) * (1 if fill["side"] == "buy" else -1)
        require(
            any(
                leg["event_type"] == "fill"
                and leg["source_id"] == fill["fill_id"]
                and leg["asset"] == asset
                and amount(leg["amount"]) == quantity
                for leg in records["ledger"]
            ),
            "audit.fill_quantity",
        )
    for event in events:
        body = event["body"]
        at = parse_time(event["at"])
        if event["kind"] == "submission":
            require(parse_time(body["send_at"]) <= at, "submission.clock")
        if event["kind"] == "report":
            require(parse_time(body["update"]["available_at"]) <= at, "report.clock")
            for item in body["fills"]:
                require(parse_time(item["available_at"]) <= at, "report.fill_clock")


def verified_run(directory: Path) -> dict:
    """校验失败只报告固定位置，不回显来源路径、原始错误或日志字段。"""
    try:
        records = _rows(directory)
        scope = _manifest(records)
        for key in (
            "events",
            "rounds",
            "state",
            "ledger",
            "venue",
            "audit",
            "external",
            "fills",
            "equity",
            "economic",
            "costs",
            "backtest",
        ):
            _nested_scope(records[key], scope)
        grouped = _chains(records, scope)
        _rounds(records, grouped)
        _outcomes(records)
        _cross_check(records)
        return records
    except MonitorError:
        raise
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        OverflowError,
        RecursionError,
    ):
        raise MonitorError("evidence.invalid") from None
