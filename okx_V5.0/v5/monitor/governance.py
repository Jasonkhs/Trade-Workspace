"""M09 纯观察与治理提议。全部输入为隔离演练样本，不提供解除锁、交易、联网或通知出口。"""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from ._integrity import _nested_scope

from ._evidence import (
    MODULES,
    MonitorError,
    amount,
    digest,
    identifier,
    identity,
    parse_time,
    public,
    require,
)


class Observer:
    """保留每次到达的索引，同一身份内只采纳一个版本。冲突只保留摘要。"""

    def __init__(self, scope: dict):
        self.scope = identity(scope)
        self.records = []
        self._seen = {}

    def observe(self, event: dict) -> dict:
        try:
            require(identity(event) == self.scope, "scope.conflict")
            require(
                event.get("source") in MODULES
                and identifier(event.get("event_id"))
                and identifier(event.get("kind")),
                "source.invalid",
            )
            parse_time(event.get("at"))
            require(isinstance(event.get("body"), dict), "body.invalid")
            _nested_scope(event["body"], self.scope)
            fingerprint = digest({k: v for k, v in event.items() if k != "fingerprint"})
            if "fingerprint" in event:
                require(event["fingerprint"] == fingerprint, "event.fingerprint")
            key = (event["source"], event["event_id"])
            previous = self._seen.get(key)
            status = (
                "accepted"
                if previous is None
                else "duplicate"
                if previous == fingerprint
                else "quarantined"
            )
            self._seen.setdefault(key, fingerprint)
            record = {
                **self.scope,
                "status": status,
                "source": event["source"],
                "event_id": event["event_id"],
                "at": event["at"],
                "kind": event["kind"],
                "fingerprint": fingerprint,
            }
            if status == "quarantined":
                record.update(reason="event.conflict", previous_fingerprint=previous)
            if status == "accepted":
                record["body"] = public(event["body"])
        except (MonitorError, AttributeError, TypeError, KeyError, ValueError):
            record = {"status": "quarantined", "reason": "source_or_identity_invalid"}
        self.records.append(record)
        return deepcopy(record)


def observe(event: dict, *, observer: Observer | None = None) -> dict:
    """单条核验或在指定的独立运行索引上核验并去重。"""
    try:
        return (observer if observer is not None else Observer(event)).observe(event)
    except (MonitorError, TypeError):
        return {"status": "quarantined", "reason": "source_or_identity_invalid"}


class SimulatedInbox:
    """不同账户、事故或升级独立通知。模拟收发回执只说明送达过程。"""

    def __init__(self):
        self.records = []
        self._items = {}
        self._failed = False

    @property
    def alerts(self):
        return deepcopy(list(self._items.values()))

    @property
    def channel_failed(self):
        return self._failed

    def notify(
        self,
        scope: dict,
        reason: str,
        at: str,
        *,
        severity="critical",
        source="M09",
        incident_id=None,
        sent=True,
    ) -> dict:
        scope = identity(scope)
        parse_time(at)
        require(
            source in (*MODULES, "M09") and severity in ("warning", "critical"),
            "alert.source",
        )
        require(identifier(reason) and type(sent) is bool, "alert.invalid")
        require(incident_id is None or identifier(incident_id), "alert.incident")
        incident = incident_id or "INC-" + digest([scope, source, reason])[:20]
        key = digest([scope, source, reason, incident, severity])
        row = self._items.get(key)
        if row is None:
            row = {
                **scope,
                "incident_id": incident,
                "notification_id": "N-" + key[:22],
                "source": source,
                "severity": severity,
                "reason": reason,
                "at": at,
                "count": 0,
                "sent_at": None,
                "delivered_at": None,
                "acknowledged_at": None,
                "resolved_at": None,
            }
            self._items[key] = row
        duplicate = row["count"] > 0
        row["count"] += 1
        if not duplicate:
            if sent:
                row["sent_at"] = at
            else:
                self._failed = True
                row["proposal"] = "request_approved_backup"
        self.records.append(
            {
                "notification_id": row["notification_id"],
                "at": at,
                "event": "grouped" if duplicate else "sent" if sent else "send_failed",
            }
        )
        return deepcopy(row)

    def _transition(
        self, notification_id: str, at: str, prior: str, target: str
    ) -> dict:
        row = next(
            (
                v
                for v in self._items.values()
                if v["notification_id"] == notification_id
            ),
            None,
        )
        require(row is not None and row[prior] is not None, "inbox.missing_prior")
        require(parse_time(at) >= parse_time(row[prior]), "inbox.clock")
        if row[target] is None:
            row[target] = at
            self.records.append(
                {"notification_id": notification_id, "at": at, "event": target}
            )
        else:
            require(row[target] == at, "inbox.conflict")
        return deepcopy(row)

    def deliver(self, notification_id: str, at: str) -> dict:
        return self._transition(notification_id, at, "sent_at", "delivered_at")

    def acknowledge(self, notification_id: str, at: str) -> dict:
        return self._transition(notification_id, at, "delivered_at", "acknowledged_at")


_SCOPE = ("incident_id", "environment", "account_id", "run_id", "version")
RECOVERY_CHECKS = (
    "identity_ok",
    "data_continuous",
    "clock_ok",
    "heartbeat_ok",
    "alert_channel_ok",
    "single_writer",
    "orders_verified",
    "fills_verified",
    "protection_verified",
    "funding_verified",
    "balances_verified",
    "audit_writable",
    "cause_verified",
    "full_history",
    "cooldown_complete",
)
HUMAN_FLAGS = (
    "unknown_order",
    "external_intervention",
    "protection_gap",
    "ledger_conflict",
    "funding_difference",
    "cause_unknown",
)


def _instant(container: dict, key: str, issues: list):
    try:
        return parse_time(container.get(key))
    except MonitorError:
        issues.append(key)
        return None


def _restricted(status: str, reasons: list, **extra):
    return {
        "status": status,
        "reasons": sorted(set(reasons)),
        "execution_authorized": False,
        "unlock": False,
        "reissue_old_intents": False,
        "allow_new": False,
        **extra,
    }


def evaluate_recovery(
    incident: dict, evidence: dict, policy: dict, *, as_of: str | None = None
) -> dict:
    """检查单次事件的模拟观察资格。缺证、越期或其他版本一律不继承 V4.2 权限。"""
    if not all(isinstance(row, dict) for row in (incident, evidence, policy)):
        return _restricted("manual_review", ["input.invalid"], manual_required=True)
    reasons = []
    for key in _SCOPE:
        if not identifier(incident.get(key)) or any(
            x.get(key) != incident.get(key) for x in (evidence, policy)
        ):
            reasons.append("binding." + key)
    if incident.get("version") != "4.2" or incident.get("environment") != "offline":
        reasons.append("policy.not_applicable")
    if not identifier(policy.get("policy_version")) or evidence.get(
        "policy_version"
    ) != policy.get("policy_version"):
        reasons.append("binding.policy_version")
    if (
        incident.get("cause") != "temporary_network"
        or incident.get("new_incident") is not True
    ):
        reasons.append("manual.cause")
    if evidence.get("old_locks") != []:
        reasons.append("manual.old_locks")
    if evidence.get("other_blockers") != []:
        reasons.append("other_blockers")
    for key in HUMAN_FLAGS:
        if evidence.get(key) is not False:
            reasons.append("manual." + key)
    for key in RECOVERY_CHECKS:
        if evidence.get(key) is not True:
            reasons.append("evidence." + key)
    if (
        evidence.get("reconciliation_status") != "matched"
        or not identifier(evidence.get("reconciliation_id"))
        or evidence.get("differences") != []
    ):
        reasons.append("manual.reconciliation")
    for key in ("reduction_approved", "observation_approved"):
        if policy.get(key) is not True:
            reasons.append("policy." + key)
    if (
        not identifier(policy.get("approval_id"))
        or evidence.get("approval_id") != policy.get("approval_id")
        or not identifier(policy.get("approved_by"))
        or policy.get("revoked") is not False
    ):
        reasons.append("policy.approval")
    try:
        require(0 < amount(policy.get("fraction")) < 1, "policy.fraction")
    except MonitorError:
        reasons.append("policy.fraction")
    for key in ("max_age_seconds", "observation_seconds", "cooldown_seconds"):
        if type(policy.get(key)) is not int or policy[key] <= 0:
            reasons.append("policy." + key)
    raw_asof = as_of if as_of is not None else evidence.get("evaluated_at")
    now = _instant({"evaluated_at": raw_asof}, "evaluated_at", reasons)
    at = _instant(incident, "occurred_at", reasons)
    checked = _instant(evidence, "checked_at", reasons)
    matched = _instant(evidence, "matched_at", reasons)
    start = _instant(policy, "valid_from", reasons)
    end = _instant(policy, "valid_until", reasons)
    signed = _instant(policy, "approved_at", reasons)
    if all(x is not None for x in (at, now, checked, matched, start, end, signed)):
        if not at <= signed <= checked:
            reasons.append("time.old_approval")
        if not at <= matched <= checked <= now or not start <= now < end:
            reasons.append("time.outside_window")
        ttl = policy.get("max_age_seconds")
        if type(ttl) is int and (now - matched).total_seconds() >= ttl:
            reasons.append("time.evidence_expired")
        cooling = policy.get("cooldown_seconds")
        if type(cooling) is int and (checked - at).total_seconds() < cooling:
            reasons.append("time.cooldown")
        duration = policy.get("observation_seconds")
        if type(duration) is int and duration > (end - now).total_seconds():
            reasons.append("time.observation_expiry")
    try:
        signature = digest([incident, evidence, policy, raw_asof])
    except MonitorError:
        signature = None
        reasons.append("evidence.invalid")
    allowed = not reasons
    proposal = None
    if allowed:
        proposal = {
            **{k: incident[k] for k in _SCOPE},
            "policy_version": policy["policy_version"],
            "approval_id": policy["approval_id"],
            "fraction": policy["fraction"],
            "start": raw_asof,
            "end": (now + timedelta(seconds=policy["observation_seconds"])).isoformat(),
            "continuous_checks": True,
            "new_fills": "not_observed",
            "protection_changes": "not_observed",
        }
    return _restricted(
        "restricted_observation_proposal" if allowed else "manual_review",
        reasons,
        evaluation_id=signature,
        manual_required=not allowed,
        proposal=proposal,
    )


def evaluate_rollback(before: dict, after: dict) -> dict:
    """在同一运行的旧截面与重建截面之间核对仍应保留的事实，列出新增迟到成交。"""
    reasons = []
    try:
        require(identity(before) == identity(after), "rollback.identity")
        require(parse_time(before["at"]) <= parse_time(after["at"]), "rollback.time")
        for key in ("locks", "fills", "entries", "funding_bills"):
            old, new = before[key], after[key]
            require(isinstance(old, list) and isinstance(new, list), "rollback.records")
            if not {digest(row) for row in old} <= {digest(row) for row in new}:
                reasons.append("rollback.lost_" + key)
        extra = [r for r in after["fills"] if r not in before["fills"]]
        if (
            before["protection"] != after["protection"]
            and after.get("protection_change_verified") is not True
        ):
            reasons.append("rollback.protection_change")
        if after["locks"]:
            reasons.append("rollback.locks")
        if (
            after.get("reconciliation_status") != "matched"
            or after.get("differences") != []
        ):
            reasons.append("rollback.reconciliation")
        for key in (
            "single_writer",
            "audit_writable",
            "orders_verified",
            "fees_verified",
            "protection_verified",
            "handover_confirmed",
        ):
            if after.get(key) is not True:
                reasons.append("rollback." + key)
    except (MonitorError, KeyError, TypeError, AttributeError):
        return _restricted("blocked", ["rollback.invalid"])
    return _restricted(
        "blocked" if reasons else "observation_proposal",
        reasons,
        late_fills=public(extra),
        preserved_locks=public(after["locks"]),
    )


def evaluate_retirement(snapshot: dict) -> dict:
    """停用只禁止新增，待交接事项逐项核清后才能提出退役建议。"""
    reasons = []
    if not isinstance(snapshot, dict):
        return _restricted("blocked", ["retirement.invalid"])
    for key in ("btc", "contracts", "unsettled_fees", "unsettled_funding"):
        try:
            require(amount(snapshot.get(key)) == 0, "nonzero")
        except MonitorError:
            reasons.append("retirement." + key)
    for key in ("locks", "open_orders", "protection", "differences"):
        if snapshot.get(key) != []:
            reasons.append("retirement." + key)
    if snapshot.get("reconciliation_status") != "matched":
        reasons.append("retirement.reconciliation")
    for key in (
        "disabled",
        "permissions_revoked",
        "settled",
        "archive_verified",
        "handover_confirmed",
    ):
        if snapshot.get(key) is not True:
            reasons.append("retirement." + key)
    for key in ("owner", "receiver", "reconciliation_id"):
        if not identifier(snapshot.get(key)):
            reasons.append("retirement." + key)
    return _restricted(
        "blocked" if reasons else "retirement_proposal",
        reasons,
        monitoring_required=bool(reasons),
    )


def stage_gates() -> dict:
    """运行证据不能代替策略研究、独立终审或授权。"""
    states = (
        ("development_only", "研究范围、假设与试验预算另见 F01"),
        ("pending_approval", "数据放行需 F02 和 T01–T05 的独立核验"),
        ("development_only", "仅供开发，策略和对照需核验 F03 与 F07"),
        ("not_tested", "未选定冻结候选和未见样本，未启动 T10"),
        ("offline_only", "仅离线软件演练，未签署候选验收"),
        ("not_authorized", "未授权 Demo 读取或写入，F05、F07 未签署"),
        ("closed", "实盘关闭，需另行独立决定"),
    )
    return {
        f"G{i}": {"status": status, "reason": reason}
        for i, (status, reason) in enumerate(states)
    }
