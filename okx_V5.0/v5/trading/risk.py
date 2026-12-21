"""M05 持久化全批审批与临发复查。审批正文及账本身份均需命中独立存储。"""

from __future__ import annotations

import json
from decimal import Decimal

from .common import (
    PERP,
    STATES,
    ZERO,
    Rejection,
    Wire,
    check_scope,
    digest,
    encode,
    fields,
    header,
    label,
    later,
    number,
    ordered_copy,
    require,
    side_sign,
    time,
    validate_header,
    wire,
)
from .economics import protection_problems
from .ledger import Ledger
from .policy import check_health, evaluate_state
from .scenarios import stress_batch
from .sizing import held, price
from .validation import validate_inputs, validate_intent

RISK_VERSION = "risk-5.0"


def _context_hash(context: Wire) -> str:
    return digest(
        {k: v for k, v in context.items() if k not in ("now", "heartbeat_at")}
    )


def _batch_identity(plan: Wire) -> tuple[str, list[str]]:
    fields(plan, ("snapshot", "intents", "target"), "batch")
    fields(plan["snapshot"], ("decision_id",), "snapshot")
    decision_id = label(plan["snapshot"]["decision_id"], "decision_id")
    require(isinstance(plan["intents"], list), "intents.list")
    ids = []
    for item in plan["intents"]:
        fields(item, ("order_intent_id",), "OrderIntent")
        ids.append(label(item["order_intent_id"], "order_intent_id"))
    return decision_id, ids


def _check_quantities(plan: Wire, data: Wire, now: str) -> None:
    """从实际仓位和原意图重新计算最终数量。不信任目标腿的标志或风控数字。"""
    target = plan["target"]
    require(target["decision_id"] == plan["snapshot"]["decision_id"], "batch.target")
    validate_header(target, "TargetPortfolio", cutoff=now, now=now, dynamic=True)
    account = data["account"]
    quantities = {
        instrument: held(account, instrument) for instrument in data["instruments"]
    }
    for item in account["open_orders"]:
        quantities[item["instrument_id"]] += side_sign(item["side"]) * number(
            item["quantity"]
        )
    seen = set()
    for item in plan["intents"]:
        instrument = item["instrument_id"]
        require(
            instrument not in seen and instrument in quantities,
            "batch.instrument_duplicate",
        )
        seen.add(instrument)
        require(item["decision_id"] == target["decision_id"], "batch.decision")
        validate_intent(item, instrument, data, now)
        current = quantities[instrument]
        signed = side_sign(item["side"]) * number(item["quantity"])
        require((current * signed < ZERO) == item["reduce_only"], "batch.reduce_only")
        quantities[instrument] += signed
    require(
        [row["instrument_id"] for row in target["targets"]] == data["instruments"],
        "batch.target_order",
    )
    for leg in target["targets"]:
        instrument = leg["instrument_id"]
        multiplier = number(data["specs"][instrument]["contract_multiplier"])
        notional = quantities[instrument] * multiplier * price(data, instrument)
        require(
            quantities[instrument] == number(leg["target_quantity"])
            and notional == number(leg["target_notional"]),
            "batch.target_quantity",
        )


class RiskController:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self.store = ledger.store
        self.db = ledger.db
        self.recovery_approvals = set()

    def _load(self, plan: Wire) -> Wire:
        decision_id, ids = _batch_identity(plan)
        row = self.db.execute(
            "SELECT * FROM decisions WHERE decision_id=?", (decision_id,)
        ).fetchone()
        require(
            row and row["result"] and digest(plan) == digest(json.loads(row["result"])),
            "batch.replaced",
        )
        require(
            plan["status"] == "PLANNED" and ids and len(set(ids)) == len(ids),
            "batch.empty_or_duplicate",
        )
        data = json.loads(row["inputs"])
        require(
            digest(data) == row["fingerprint"]
            and digest(data["limits"]) == plan["snapshot"]["config_hash"],
            "batch.inputs_changed",
        )
        for intent in plan["intents"]:
            stored = self.db.execute(
                "SELECT * FROM clients WHERE intent_id=?", (intent["order_intent_id"],)
            ).fetchone()
            body = {
                key: value for key, value in intent.items() if key != "client_order_id"
            }
            require(
                stored
                and stored["client_id"] == intent["client_order_id"]
                and stored["fingerprint"] == digest(body),
                "batch.client_binding",
            )
        return data

    def _frequency(self, data: Wire, plan: Wire, now: str) -> None:
        limits = data["limits"]
        seen = {}
        for row in self.db.execute(
            "SELECT client_id,intent,send_at FROM dispatch WHERE send_at IS NOT NULL"
        ):
            elapsed = (time(now) - time(row["send_at"])).total_seconds()
            require(elapsed >= 0, "dispatch.clock")
            if elapsed < limits["frequency_seconds"]:
                intent = json.loads(row["intent"])
                instrument = intent["instrument_id"]
                require(instrument in data["specs"], "frequency.previous_product")
                seen[row["client_id"]] = intent
        for intent in plan["intents"]:
            seen[intent["client_order_id"]] = intent
        require(len(seen) <= limits["max_orders"], "frequency.count")
        total = ZERO
        for intent in seen.values():
            multiplier = number(
                data["specs"][intent["instrument_id"]]["contract_multiplier"]
            )
            total += (
                number(intent["quantity"]) * number(intent["price_limit"]) * multiplier
            )
        require(total <= number(limits["max_window_notional"]), "frequency.notional")

    def _assess(
        self, plan: Wire, context: Wire, data: Wire
    ) -> tuple[str, list[str], Wire]:
        check_scope(context, self.store.scope)
        now = context["now"]
        limits = data["limits"]
        require(context.get("mode") == self.store.mode, "context.mode")
        require(self.store.mode in ("paper", "replay"), "shadow.no_send")
        check_health(context, limits)
        for key in ("account", "markets", "specs", "fees"):
            require(context.get(key) == data[key], "context." + key + ".changed")
        require(self.store.get("account") == data["account"], "context.account_stale")
        require(self.store.session_reconciled, "reconciliation.session_required")
        resumed = self.store.get("replay_resume_after")
        if resumed is not None:
            require(
                time(plan["snapshot"]["decision_at"]).replace(
                    minute=0, second=0, microsecond=0
                )
                > time(resumed),
                "checkpoint.old_decision",
            )
        # 已登记的本批兄弟单已在整批路径内。其余活动单有任何变化须重新核账。
        siblings = {item["client_order_id"] for item in plan["intents"]}
        current_orders = [
            item
            for item in self.ledger.open_orders()
            if item.get("client_order_id") not in siblings
        ]
        require(
            current_orders == data["account"]["open_orders"],
            "account.open_orders_changed",
        )
        state = context.get("risk_state")
        require(state in STATES and state == limits["risk_state"], "state.changed")
        locks = self.store.locks()
        require(not locks, "persistent_freeze")
        if self.store.restart or state == "RECOVERY":
            require(
                state == "RECOVERY"
                and context.get("recovery_event") == self.store.scope["run_id"],
                "restart.recovery_required",
            )
            require(
                limits.get("recovery_fraction") is not None
                and context.get("recovery_fraction") == limits["recovery_fraction"],
                "recovery.fraction",
            )
        halt_authorized = (
            state == "HALT"
            and context.get("halt_reduce_for") == plan["snapshot"]["decision_id"]
        )
        if state == "HALT":
            require(
                halt_authorized
                and all(item["reduce_only"] is True for item in plan["intents"]),
                "halt.reduction_not_approved",
            )
        restrictions = evaluate_state(
            state,
            reconciled=data["account"]["reconciliation_status"] == "matched",
            locks=locks,
            reduced_fraction=(
                context.get("recovery_fraction")
                if state == "RECOVERY"
                else limits["caution_fraction"]
            ),
            approved=halt_authorized
            if state == "HALT"
            else context.get("recovery_approved") is True,
            conditions_met=context.get("cooldown_complete") is True,
        )
        reducing = all(intent["reduce_only"] for intent in plan["intents"])
        require(
            restrictions["allow_reduce" if reducing else "allow_new"],
            "state.restricted",
        )
        protections = self.store.get("protection", [])
        require(
            not protection_problems(protections, self.ledger.balances),
            "protection.invalid",
        )
        degraded = validate_inputs(
            data, now, self.ledger.initial, allow_expired=reducing
        )
        _check_quantities(plan, data, now)
        self._frequency(data, plan, now)
        losses = self.store.get("losses")
        fields(losses, ("daily_loss", "rolling_loss"), "observed_losses")
        observed = {
            key: wire(
                max(
                    number(context.get(key), key, nonnegative=True), number(losses[key])
                )
            )
            for key in ("daily_loss", "rolling_loss")
        }
        evidence, reasons = stress_batch(
            data,
            plan["intents"],
            protections,
            balances=self.ledger.balances,
            fraction=Decimal(restrictions["fraction"]),
            context={**context, **observed},
        )
        evidence["losses"] = observed
        evidence["permissions"] = restrictions
        if reasons:
            return "reject", reasons, evidence
        if degraded:
            reasons.append("expired_risk_reduce_only")
        return "reduce_only" if reducing else "allow", reasons, evidence

    @staticmethod
    def _risk_snapshot(data: Wire, evidence: Wire) -> Wire:
        limits = data.get("limits") or {}
        return {
            "leverage_setting": limits.get("leverage_setting"),
            "margin_tiers": (data.get("specs") or {})
            .get(PERP, {})
            .get("margin_tiers", []),
            "gross_limit": limits.get("gross_limit"),
            "net_limit": limits.get("net_limit"),
            "config_version": limits.get("config_version"),
            "computed": evidence,
        }

    def review_batch(self, plan: Wire, context: Wire) -> Wire:
        plan, context = ordered_copy(plan), ordered_copy(context)
        decision_id, ids = _batch_identity(plan)
        now = context.get("now")
        time(now)
        state = context.get("risk_state", "HALT")
        data, evidence = {}, {}
        with self.store.transaction():
            try:
                data = self._load(plan)
                action, reasons, evidence = self._assess(plan, context, data)
            except Rejection as error:
                action = (
                    "halt"
                    if str(error)
                    in (
                        "persistent_freeze",
                        "context.frozen",
                        "restart.recovery_required",
                    )
                    else "reject"
                )
                reasons = [str(error)]
            expiry = later(now, 1)
            if action in ("allow", "reduce_only"):
                expiry = min(
                    plan["target"]["valid_until"],
                    later(now, data["limits"]["review_ttl_seconds"]),
                    key=time,
                )
            approval_id = (
                "A-" + digest([self.store.scope, plan, context, action, reasons])[:24]
            )
            result = {
                **header(now, RISK_VERSION, valid_until=expiry),
                "risk_decision_id": approval_id,
                "decision_id": decision_id,
                "order_intent_ids": ids,
                "action": action,
                "risk_state": state if state in STATES else "HALT",
                "limits_snapshot": self._risk_snapshot(data, evidence),
                "reasons": reasons,
                "risk_version": RISK_VERSION,
            }
            if self.db.execute(
                "SELECT 1 FROM decisions WHERE decision_id=?", (decision_id,)
            ).fetchone():
                # 同决策重新评估后，任何旧批准都不能再签发，已经发生的投递另行追踪。
                self.db.execute(
                    "UPDATE approvals SET revoked=1 WHERE decision_id=? AND approval_id<>?",
                    (decision_id, approval_id),
                )
                self.db.execute(
                    "INSERT OR IGNORE INTO approvals(approval_id,decision_id,plan_hash,context_hash,body)"
                    " VALUES (?,?,?,?,?)",
                    (
                        approval_id,
                        decision_id,
                        digest(plan),
                        _context_hash(context),
                        encode(result),
                    ),
                )
            self.store.record(
                "risk_decision",
                now,
                {
                    "decision": result,
                    "plan_hash": digest(plan),
                    "context_hash": _context_hash(context),
                },
            )
        if state == "RECOVERY" and action in ("allow", "reduce_only"):
            self.recovery_approvals.add(approval_id)
        return result

    def binding(self, plan: Wire, decision: Wire) -> Wire:
        fields(
            decision,
            ("risk_decision_id", "decision_id", "order_intent_ids", "action"),
            "RiskDecision",
        )
        identity = label(decision["risk_decision_id"], "risk_decision_id")
        row = self.db.execute(
            "SELECT * FROM approvals WHERE approval_id=?", (identity,)
        ).fetchone()
        require(
            row and not row["revoked"] and row["body"] == encode(decision),
            "approval.invalid",
        )
        require(row["plan_hash"] == digest(plan), "approval.batch_changed")
        decision_id, ids = _batch_identity(plan)
        require(
            decision["decision_id"] == decision_id
            and decision["order_intent_ids"] == ids,
            "approval.intent_ids",
        )
        action = decision["action"]
        require(action in ("allow", "reduce_only"), "approval.denied")
        if action == "reduce_only":
            require(
                all(intent["reduce_only"] is True for intent in plan["intents"]),
                "approval.reduce_only",
            )
        return dict(row)

    def check_before_send(self, plan: Wire, decision: Wire, context: Wire) -> Wire:
        """调用者必须已持有独占写事务，本次复核与“可能已发”标志一并提交。"""
        row = self.binding(plan, decision)
        now = context["now"]
        validate_header(decision, "RiskDecision", cutoff=now, now=now, dynamic=True)
        data = self._load(plan)
        action, reasons, evidence = self._assess(plan, context, data)
        require(
            row["context_hash"] == _context_hash(context), "approval.context_changed"
        )
        require(
            action == decision["action"] and action in ("allow", "reduce_only"),
            "approval.preflight_rejected",
        )
        return {"action": action, "reasons": reasons, "evidence": evidence}
