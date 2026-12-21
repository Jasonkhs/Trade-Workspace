"""M06 模拟投递。登记先于临发复核；先提交“可能已发”，后调用唯一的离线模拟端。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack

from .common import (
    SPOT,
    ZERO,
    Rejection,
    Wire,
    check_scope,
    digest,
    encode,
    fields,
    label,
    number,
    ordered_copy,
    require,
    time,
    validate_header,
)
from .reports import Reports
from .guard import dispatch_guard
from .policy import check_health
from .risk import RiskController
from .validation import validate_intent


class OrderManager:
    def __init__(self, risk: RiskController):
        self.risk = risk
        self.store = risk.store
        self.db = risk.db
        self.reports = Reports(risk.ledger)

    def _endpoint(self, venue: object, operation: str) -> None:
        require(self.store.mode in ("replay", "paper"), "shadow.no_send")
        require(getattr(venue, "offline", None) is True, "endpoint.offline")
        for key, value in self.store.scope.items():
            expected = getattr(venue, key, None)
            require(expected == value, f"endpoint.{key}")
        require(callable(getattr(venue, operation, None)), "endpoint.method")

    def _registration(self, plan: Wire, decision: Wire) -> tuple[bool, list[Wire]]:
        fields(plan, ("intents",), "plan")
        require(
            isinstance(plan["intents"], list) and bool(plan["intents"]), "batch.empty"
        )
        existing = []
        for item in plan["intents"]:
            fields(item, ("client_order_id",), "intent")
            client = label(item["client_order_id"], "client_order_id")
            prior = self.db.execute(
                "SELECT * FROM dispatch WHERE client_id=?", (client,)
            ).fetchone()
            if prior:
                if prior["intent"] != encode(item):
                    self.store.record(
                        "client_conflict",
                        None,
                        {
                            "client_order_id": client,
                            "original": json.loads(prior["intent"]),
                            "incoming_hash": digest(item),
                        },
                    )
                    self.store.freeze("client_id.conflict", None, client)
                    return False, [{"client_order_id": client, "phase": "conflict"}]
                existing.append(
                    {
                        "client_order_id": client,
                        "phase": prior["phase"],
                        "order_id": prior["order_id"],
                        "duplicate": True,
                    }
                )
        if existing:
            return False, existing
        self.risk.binding(plan, decision)
        self.risk._load(plan)
        # 新实例不可抢占旧审批的登记号，重启只能使用本次恢复证据。
        require(
            not self.store.restart
            or (
                decision["risk_state"] == "RECOVERY"
                and decision["risk_decision_id"] in self.risk.recovery_approvals
            ),
            "restart.recovery_required",
        )
        at = decision["generated_at"]
        for item in plan["intents"]:
            client = item["client_order_id"]
            self.db.execute(
                "INSERT INTO dispatch(client_id,approval_id,intent,phase,registered_at) VALUES (?,?,?,?,?)",
                (client, decision["risk_decision_id"], encode(item), "registered", at),
            )
            self.store.record(
                "registered",
                at,
                {
                    "client_order_id": client,
                    "intent": item,
                    "approval": decision["risk_decision_id"],
                },
            )
        return True, []

    def _prepare(
        self, intent: Wire, plan: Wire, decision: Wire, context: Wire, venue: object
    ) -> Wire:
        fields(context, ("now",), "context")
        now = context["now"]
        client = intent["client_order_id"]
        with self.store.transaction():
            self._endpoint(venue, "send_order")
            result = self.risk.check_before_send(plan, decision, context)
            check_scope(context, self.store.scope)
            stored = self.risk._load(plan)
            instrument = intent["instrument_id"]
            validate_header(intent, "OrderIntent", cutoff=now, now=now, dynamic=True)
            validate_intent(intent, instrument, stored, now)
            require(not self.store.locks(), "persistent_freeze")
            row = self.db.execute(
                "UPDATE dispatch SET phase='possible',send_at=? WHERE client_id=? AND phase='registered'",
                (now, client),
            )
            require(row.rowcount == 1, "dispatch.duplicate")
            trade = dict(stored["signals"][instrument]["trade_plan"][instrument])
            if intent["reduce_only"]:
                # 退出时信号没有入场价。模拟的执行偏离使用本次订单限价作独立参考。
                trade["entry_price"] = intent["price_limit"]
                trade["stop_price"] = None
            request = {
                **self.store.scope,
                "client_order_id": client,
                "instrument_id": instrument,
                "send_at": now,
                "intent": intent,
                "trade_plan": trade,
            }
            self.store.record("preflight", now, {"client_order_id": client, **result})
            self.store.record(
                "possibly_sent",
                now,
                {"client_order_id": client, "request_hash": digest(request)},
            )
            return request

    def _blocked(
        self, decision: Wire, reason: str, now: str | None, *, registered: bool
    ) -> None:
        approval = (
            decision.get("risk_decision_id") if isinstance(decision, dict) else None
        )
        if not isinstance(approval, str):
            approval = None
        with self.store.transaction():
            if registered:
                self.db.execute(
                    "UPDATE dispatch SET phase='blocked' WHERE approval_id=? AND phase='registered'",
                    (approval,),
                )
                self.db.execute(
                    "UPDATE approvals SET revoked=1 WHERE approval_id=?", (approval,)
                )
            self.store.record(
                "preflight_reject" if registered else "dispatch_reject",
                now,
                {"approval": approval, "reason": reason},
            )

    def _unknown(self, client: str, at: str, reason: str) -> Wire:
        with self.store.transaction():
            row = self.db.execute(
                "SELECT * FROM dispatch WHERE client_id=?", (client,)
            ).fetchone()
            if reason == "cancel_unknown":
                self.db.execute(
                    "UPDATE dispatch SET cancel_phase='unknown' WHERE client_id=?",
                    (client,),
                )
            elif row["latest"] is None:
                self.db.execute(
                    "UPDATE dispatch SET phase='unknown' WHERE client_id=?", (client,)
                )
            self.store.freeze(reason, at, client)
            self.store.invalidate_account()
            data = self.reports._inputs(json.loads(row["intent"])["decision_id"])
            occupation = self.reports.occupation(data, at)
            self.store.record(
                reason, at, {"client_order_id": client, "risk_occupation": occupation}
            )
        return {
            "client_order_id": client,
            "phase": "unknown",
            "status": "unknown",
            "reasons": [reason],
        }

    def submit(
        self, plan: Wire, decision: Wire, venue: object, get_context: Callable[[], Wire]
    ) -> Wire:
        """同批复用只读原进度。可能已发时即使单次补查为空也不重发。"""
        with ExitStack() as guards:
            return self._dispatch(plan, decision, venue, get_context, guards)

    def _dispatch(
        self,
        plan: Wire,
        decision: Wire,
        venue: object,
        get_context: Callable[[], Wire],
        guards: ExitStack,
    ) -> Wire:
        sent = 0
        results = []
        reasons = []
        registered = False
        now = None
        try:
            plan = ordered_copy(plan)
            decision = ordered_copy(decision)
            self._endpoint(venue, "send_order")
            require(callable(get_context), "context.callback")
            with self.store.transaction():
                prepared, results = self._registration(plan, decision)
                if prepared:
                    require(
                        guards.enter_context(dispatch_guard(self.store.path)),
                        "dispatch.busy",
                    )
            registered = prepared
            if not registered:
                if any(item["phase"] == "conflict" for item in results):
                    reasons.append("client_id.conflict")
                return {"sent": 0, "results": results, "reasons": reasons}
            for intent in plan["intents"]:
                try:
                    live = get_context()
                except Exception:
                    # 采集器异常可能含敏感参数，审计仅记录固定故障代码。
                    raise Rejection("context.read_failed") from None
                context = ordered_copy(live)
                fields(context, ("now",), "context")
                time(context["now"])
                now = context["now"]
                request = self._prepare(intent, plan, decision, context, venue)
                client = request["client_order_id"]
                sent += 1
                try:
                    report = venue.send_order(request)
                except (TimeoutError, ConnectionError, OSError, ValueError):
                    report = None
                if report is None:
                    item = self._unknown(client, now, "unknown_order")
                else:
                    item = self.reports.on_report(report, expected_client=client)
                    item["client_order_id"] = client
                    if item["status"] == "quarantined":
                        self._unknown(client, now, "unknown_order")
                results.append(item)
                if item["status"] in ("unknown", "quarantined", "rejected") or item.get(
                    "reasons"
                ):
                    reasons.extend(item.get("reasons") or [item["status"]])
                    self._blocked(decision, reasons[0], now, registered=True)
                    break
        except Rejection as exc:
            reasons.append(str(exc))
            self._blocked(decision, str(exc), now, registered=registered)
        except sqlite3.Error as exc:
            # 不能落盘时不继续调用。可能已发的原记录保持可查询，由上层监控处理存储告警。
            reasons.append("storage." + type(exc).__name__)
            if registered:
                try:
                    self._blocked(decision, reasons[-1], now, registered=True)
                except sqlite3.Error:
                    reasons.append("storage.recovery_required")
        return {"sent": sent, "results": results, "reasons": reasons}

    def _reference(self, client: str, now: str) -> tuple[Wire, Wire]:
        label(client, "client_order_id")
        row = self.db.execute(
            "SELECT * FROM dispatch WHERE client_id=?", (client,)
        ).fetchone()
        require(row, "order.not_registered")
        require(
            time(now) >= time(row["send_at"] or row["registered_at"]), "reference.clock"
        )
        intent = json.loads(row["intent"])
        return {
            **self.store.scope,
            "client_order_id": client,
            "order_id": row["order_id"],
            "instrument_id": intent["instrument_id"],
            "send_at": now,
        }, dict(row)

    def _flat_cancel(self, row: Wire, intent: Wire, now: str, context: Wire) -> None:
        """保护已平仓后，只有完整对账和重新采集的授权能撤销剩余普通只减仓单。"""
        fields(context, ("now", "mode", "account"), "cancel.context")
        check_scope(context, self.store.scope)
        require(
            time(context["now"]) == time(now) and context["mode"] == self.store.mode,
            "cancel.scope",
        )
        data = self.reports._inputs(intent["decision_id"])
        check_health(context, data["limits"])
        account = context["account"]
        validate_header(account, "AccountSnapshot", cutoff=now, now=now, dynamic=True)
        require(
            not self.store.locks()
            and self.store.session_reconciled
            and account == self.store.get("account")
            and account["reconciliation_status"] == "matched",
            "cancel.unverified",
        )
        product = intent["instrument_id"]
        ledger = self.risk.ledger
        require(
            number(ledger.balances["btc" if product == SPOT else "contracts"]) == ZERO
            and all(p["instrument_id"] != product for p in account["positions"]),
            "cancel.not_flat",
        )
        require(
            all(
                p["instrument_id"] != product and p["order_id"] != row["order_id"]
                for p in self.store.get("protection", [])
            ),
            "cancel.protective",
        )
        orders = ledger.open_orders()
        require(
            orders == account["open_orders"]
            and all(
                o["reduce_only"] is True
                for o in orders
                if o["instrument_id"] == product
            )
            and any(
                o["order_id"] == row["order_id"]
                and o["client_order_id"] == row["client_id"]
                and o["status"] in ("new", "partially_filled")
                for o in orders
            ),
            "cancel.orders_changed",
        )
        self.store.record(
            "flat_reduce_cancel_verified",
            now,
            {
                "client_order_id": row["client_id"],
                "order_id": row["order_id"],
                "account_fingerprint": digest(account),
                "context_fingerprint": digest(context),
            },
        )

    def cancel(
        self,
        client_order_id: str,
        venue: object,
        now: str,
        *,
        get_context: Callable[[], Wire] | None = None,
    ) -> Wire:
        """撤普通开仓单，或核实全平后撤普通只减仓单。保护委托始终不在此入口。"""
        self._endpoint(venue, "cancel_order")
        context = None
        if get_context is not None:
            require(callable(get_context), "cancel.context")
            try:
                live = get_context()
            except Exception:
                raise Rejection("cancel.context_unavailable") from None
            context = ordered_copy(live)
        with self.store.transaction():
            self._endpoint(venue, "cancel_order")
            ref, row = self._reference(client_order_id, now)
            if row["cancel_phase"]:
                return {"status": row["cancel_phase"], "duplicate": True}
            require(row["latest"] is not None and row["order_id"], "cancel.unknown")
            update, intent = json.loads(row["latest"]), json.loads(row["intent"])
            require(
                update["status"] in ("new", "partially_filled"),
                "cancel.not_opening",
            )
            if intent["reduce_only"]:
                require(context is not None, "cancel.flat_authorization_required")
                self._flat_cancel(row, intent, now, context)
            require(time(now) >= time(update["received_at"]), "cancel.before_report")
            self.db.execute(
                "UPDATE dispatch SET cancel_phase='possible' WHERE client_id=?",
                (client_order_id,),
            )
            self.store.record("cancel_possible", now, ref)
        try:
            reply = venue.cancel_order(ref)
        except (TimeoutError, ConnectionError, OSError, ValueError):
            reply = None
        if reply is None:
            return self._unknown(client_order_id, now, "cancel_unknown")
        if isinstance(reply, dict) and "accepted" in reply:
            accepted = reply["accepted"] is True
            status = "pending" if accepted else "rejected"
            with self.store.transaction():
                self.db.execute(
                    "UPDATE dispatch SET cancel_phase=? WHERE client_id=?",
                    (status, client_order_id),
                )
                if not accepted:
                    self.store.freeze("cancel_rejected", now, client_order_id)
                self.store.record("cancel_" + status, now, ref)
            return {"status": status, "client_order_id": client_order_id}
        return self.reports.on_report(reply, expected_client=client_order_id)

    def query(self, client_order_id: str, venue: object, now: str) -> Wire:
        self._endpoint(venue, "query_order")
        with self.store.transaction():
            ref, row = self._reference(client_order_id, now)
            require(row["send_at"] is not None, "query.never_sent")
            if row["phase"] == "possible":
                self.store.freeze("unknown_order", now, client_order_id)
            self.store.record("query", now, ref)
        try:
            response = venue.query_order(ref)
        except (TimeoutError, ConnectionError, OSError, ValueError):
            response = None
        if not response:
            return self._unknown(client_order_id, now, "query_unconfirmed")
        reports = response if isinstance(response, list) else [response]
        if any(
            not isinstance(item, dict)
            or not isinstance(item.get("update"), dict)
            or item["update"].get("client_order_id") != client_order_id
            for item in reports
        ):
            return self._unknown(client_order_id, now, "query_identity_conflict")
        results = [self.reports.on_report(report) for report in reports]
        return {"status": results[-1]["status"], "results": results}
