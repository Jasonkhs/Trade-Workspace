"""M09 历史运行观察模型。校验完成后才导出白名单内的业务事实。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from ._evidence import (
    MODULES,
    MonitorError,
    amount,
    digest,
    identity,
    parse_time,
    public,
    require,
)
from ._integrity import verified_run
from .governance import Observer, SimulatedInbox, stage_gates

__all__ = ["load_monitor", "MonitorError"]

BUSINESS = (
    "summary",
    "rounds",
    "fills",
    "ledger",
    "equity",
    "costs",
    "state",
    "manifest",
    "backtest",
    "events",
)


def _heartbeat(body: dict, at: str, limits: dict) -> list[str]:
    failures = []
    if body.get("heartbeat_ok") is not True:
        failures.append("heartbeat_lost")
    for flag in ("writer_ok", "audit_ok", "protection_ok"):
        if body.get(flag) is not True:
            failures.append(flag.removesuffix("_ok") + "_unverified")
    for name, reason in (
        ("frozen", "persistent_freeze"),
        ("account_changed", "account_changed"),
    ):
        if body.get(name) is not False:
            failures.append(reason)
    skew = body.get("clock_skew_ms")
    allowed = limits.get("max_clock_skew_ms")
    if type(skew) is not int or type(allowed) is not int or allowed < 0:
        failures.append("clock_unverified")
    elif abs(skew) > allowed:
        failures.append("clock_drift")
    ttl = limits.get("max_heartbeat_age_seconds")
    try:
        age = (parse_time(at) - parse_time(body.get("heartbeat_at"))).total_seconds()
        if type(ttl) is not int or ttl <= 0 or not 0 <= age < ttl:
            failures.append("heartbeat_expired")
    except MonitorError:
        failures.append("heartbeat_unverified")
    return failures


def _sources(events: list, scope: dict, limits: dict, connected: bool):
    observer = Observer(scope)
    sources = {
        module: {
            "status": "disconnected",
            "last_success_at": None,
            "event_count": 0,
            "fingerprint": None,
        }
        for module in MODULES
    }
    for row in events:
        record = observer.observe(row)
        require(record["status"] == "accepted", "event.quarantine")
        item = sources[row["source"]]
        item["event_count"] += 1
        body = row["body"]
        kind = row["kind"]
        if (
            kind == "reconciliation"
            and body.get("status") != "matched"
            or kind == "heartbeat"
            and _heartbeat(body, row["at"], limits)
            or kind in ("blocked", "skipped_action")
        ):
            continue
        item.update(
            status="historical" if connected else "disconnected",
            last_success_at=row["at"],
            fingerprint=row["fingerprint"],
        )
    return sources


def _protection_issues(state: dict) -> list[str]:
    problems = []
    for product, field in (("BTC-USDT", "btc"), ("BTC-USDT-SWAP", "contracts")):
        quantity = amount(state[field])
        selected = [
            row for row in state["protection"] if row["instrument_id"] == product
        ]
        if not quantity and not selected:
            continue
        if (
            not quantity
            or len(selected) != 1
            or selected[0].get("active") is not True
            or selected[0].get("reduce_only") is not True
            or selected[0].get("trigger_source") != "mark_price"
            or selected[0].get("side") != ("sell" if quantity > 0 else "buy")
            or amount(selected[0].get("quantity")) != abs(quantity)
            or amount(selected[0].get("trigger_price")) <= 0
        ):
            problems.append("protection_gap")
    return problems


def _metrics(records: dict, clock: str, last_heartbeat: str | None):
    summary = records["summary"]
    limits = records["manifest"]["limits"]
    events = records["events"]
    hb = [e for e in events if e["kind"] == "heartbeat"]
    counts = Counter(e["kind"] for e in events)
    snapshots = [
        r["inputs"]["market"] for r in records["rounds"] if r["inputs"].get("market")
    ]
    delays = [
        int(
            (parse_time(r["available_at"]) - parse_time(r["as_of"])).total_seconds()
            * 1000
        )
        for r in snapshots
    ]
    roundtrips = [
        int(
            (parse_time(e["at"]) - parse_time(e["body"]["send_at"])).total_seconds()
            * 1000
        )
        for e in events
        if e["kind"] == "submission"
        and e["body"]["sent"]
        and all(
            i.get("status") not in ("unknown", "quarantined")
            for i in e["body"]["results"]
        )
    ]
    rejected = [
        e
        for e in events
        if (e["kind"] == "review" and e["body"]["action"] in ("reject", "halt"))
        or (e["kind"] == "report" and e["body"]["update"]["status"] == "rejected")
    ]
    age = (
        (parse_time(clock) - parse_time(last_heartbeat)).total_seconds()
        if last_heartbeat
        else None
    )
    current = records["state"]["last_account"] or {}
    skew = hb[-1]["body"].get("clock_skew_ms") if hb else None
    unknown = sum(row["status"] == "unknown" for row in summary["open_orders"])
    metrics = {}

    def add(
        name,
        value,
        unit,
        source,
        *,
        window="本次回放",
        threshold=None,
        bad=None,
        trigger="缺少 F05 阈值，待核验",
    ):
        status = (
            "not_assessed"
            if value is None or threshold is None or bad is None
            else "blocked"
            if bad
            else "historical"
        )
        metrics[name] = {
            "value": value,
            "unit": unit,
            "source": source,
            "window": window,
            "threshold": threshold,
            "status": status,
            "trigger": trigger,
            "reset": "恢复且重验通过后重新评估，保留原事故",
            "owner": "待指定值守人",
        }

    add("行情最大可见延迟", max(delays, default=None), "毫秒", "M02")
    add("订单最大往返耗时", max(roundtrips, default=None), "毫秒", "M06")
    add(
        "投递与查询请求",
        sum(summary[k + "_calls"] for k in ("send", "query", "cancel")),
        "次",
        "M06 / M08",
    )
    add("订单回报", counts["report"], "条", "M06")
    add("拒绝或停止", len(rejected), "次", "M05 / M06")
    add("未处理事件积压", None, "条", "M08")
    add("磁盘可用空间", None, "字节", "M09")
    for name, value, source in (
        ("保护缺口", len(_protection_issues(records["state"])), "M07"),
        ("未知订单", unknown, "M06"),
        ("对账差异", len(summary["differences"]), "M07"),
        ("冻结", len(summary["locks"]), "M05 / M07"),
    ):
        add(
            name,
            value,
            "项",
            source,
            window="运行终点",
            threshold=0,
            bad=value > 0,
            trigger="存在未解决事项，禁止新增",
        )
    buffer = limits.get("margin_buffer")
    available = current.get("available_balance")
    add(
        "可用保证金",
        available,
        "USDT",
        "M07",
        window="运行终点",
        threshold=buffer,
        bad=amount(available) < amount(buffer)
        if available is not None and buffer is not None
        else None,
        trigger="低于工程缓冲时核实仓位及抵押品",
    )
    ttl = limits.get("max_heartbeat_age_seconds")
    add(
        "上次成功心跳距观察时刻",
        age,
        "秒",
        "M08",
        window="观察时刻",
        threshold=ttl,
        bad=not 0 <= age < ttl if age is not None and type(ttl) is int else None,
        trigger="达到或超过上限发起备用通道提议",
    )
    allowed = limits.get("max_clock_skew_ms")
    add(
        "时钟偏差",
        skew,
        "毫秒",
        "M08",
        window="最后一次采样",
        threshold=allowed,
        bad=abs(skew) > allowed if type(skew) is int and type(allowed) is int else None,
        trigger="偏差绝对值超过上限，限制新增",
    )
    return metrics


def _observe(records, clock, connected):
    summary = records["summary"]
    scope = identity(summary)
    events = records["events"]
    limits = records["manifest"]["limits"]
    sources = _sources(events, scope, limits, connected)
    inbox = SimulatedInbox()
    last_heartbeat = None
    last_account = None

    def note(reason, at, source="M09", severity="critical", incident=None):
        inbox.notify(
            scope,
            reason,
            at,
            severity=severity,
            source=source,
            incident_id=incident,
            sent=connected,
        )

    for event in events:
        body = event["body"]
        kind, at, source = event["kind"], event["at"], event["source"]
        if kind == "heartbeat":
            problems = _heartbeat(body, at, limits)
            if not any(r.startswith(("heartbeat", "clock")) for r in problems):
                last_heartbeat = body["heartbeat_at"]
            for reason in problems:
                note(reason, at, source)
        elif kind == "reconciliation":
            if body["status"] == "matched":
                last_account = at
            else:
                note("reconciliation_" + body["status"], at, source)
        elif kind == "submission":
            if any(item.get("status") == "unknown" for item in body["results"]):
                note("unknown_order", at, source)
            if not body["sent"]:
                note("preflight_blocked", at, source)
        elif (
            kind == "review"
            and body.get("action") in ("reject", "halt")
            and summary["mode"] != "shadow"
        ):
            note("risk_" + body["action"], at, source)
        elif kind == "report" and body["update"]["status"] == "rejected":
            note("venue_rejected", at, source, "warning")
        elif kind == "blocked" or kind == "plan" and body.get("status") == "BLOCKED":
            note("plan_blocked", at, source)
        elif kind == "signal" and body.get("status") == "NO_NEW_DECISION":
            note("missing_view", at, source, "warning")
        elif kind == "accounting" and _protection_issues(body):
            note("protection_gap", at, source)
        elif kind == "market_event" and body.get("kind") == "protection_pending":
            note("protection_pending", at, source)
    for lock in summary["locks"]:
        note(
            "persistent_freeze",
            lock.get("at") or summary["at"],
            "M07",
            incident=lock["incident_id"],
        )
    if not connected:
        note("disconnected", clock)
    metrics = _metrics(records, clock, last_heartbeat)
    if last_heartbeat is None:
        note("heartbeat_unverified", clock)
    elif metrics["上次成功心跳距观察时刻"]["status"] == "blocked":
        note("heartbeat_expired", clock)
    if metrics["可用保证金"]["status"] == "blocked" and amount(summary["contracts"]):
        note("insufficient_margin", clock)
    if metrics["可用保证金"]["status"] == "not_assessed" and amount(
        summary["contracts"]
    ):
        note("margin_unverified", clock)
    for alert in inbox.alerts:
        if alert["sent_at"] is not None:
            inbox.deliver(alert["notification_id"], alert["sent_at"])
    alerts = inbox.alerts
    reasons = sorted({row["reason"] for row in alerts})
    failed = any(a["severity"] == "critical" for a in alerts)
    backup = inbox.channel_failed or any(
        "heartbeat" in x or "clock" in x for x in reasons
    )
    health = {
        "status": "blocked" if failed else "attention" if alerts else "historical",
        "as_of": clock,
        "last_success_at": last_account,
        "last_heartbeat_at": last_heartbeat,
        "connected": connected,
        "historical": True,
        "reasons": reasons,
        "execution_authorized": False,
        "metrics": metrics,
        "backup_proposal": "request_approved_backup" if backup else None,
        "incident_actions": ["restrict_new_risk", "manual_review"] if failed else [],
        "inbox": {
            "kind": "simulated",
            "events": inbox.records,
            "external_notifications": 0,
        },
    }
    return {"health": health, "sources": sources, "alerts": alerts}


def load_monitor(
    directory: Path, *, as_of: str | None = None, connected: bool = True
) -> dict:
    """加载单轮可信历史数据。观察时点只能在该轮完成之后，断线时不更新任何来源成功时间。"""
    from .forms import build_forms

    require(type(connected) is bool, "connection.invalid")
    try:
        records = verified_run(directory)
        end = records["summary"]["at"]
        clock = end if as_of is None else as_of
        require(parse_time(clock) >= parse_time(end), "observation.before_end")
        model = {key: public(records[key]) for key in BUSINESS}
        model.update(_observe(records, end, True))
        model["gates"] = stage_gates()
        model["evidence"] = {
            "integrity_fingerprint": digest(records["integrity"]),
            "economic_fingerprint": digest(records["economic"]),
            "audit_fingerprint": records["audit"][-1]["fingerprint"],
        }
        model["forms"] = build_forms(records, model)
        if not connected or clock != end:
            model.update(_observe(records, clock, connected))
        return model
    except MonitorError:
        raise
    except (
        TypeError,
        KeyError,
        ValueError,
        IndexError,
        OverflowError,
        AttributeError,
        RecursionError,
    ):
        raise MonitorError("model.invalid") from None
