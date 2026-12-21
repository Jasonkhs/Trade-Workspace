"""在历史时钟上交接 M01–M08 的真实离线模块，故障注入只改变指定边界。"""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from pathlib import Path

from v5.data import DataEngine
from v5.strategy import scenario_round
from v5.trading import TradingEngine, synthetic_context

from .archive import load_history
from .common import ACTIVE, PERP, ZERO, fingerprint, instant, number, stamp, wire
from .evidence import Trace, accounting, add_equity, export
from .venue import SimulatedVenue


def schedule(scenario: dict) -> list[tuple]:
    # 市场先更新；策略只看已发布的数据。相同市场时刻的内部先后由 M08 单独校验。
    program = [
        (stamp(at), 0, "market", None)
        for at in {event["at"] for event in scenario["events"]}
    ]
    for index, item in enumerate(scenario["rounds"]):
        for seconds, operation in (
            (8, "publish"),
            (9, "reconcile"),
            (11, "plan"),
            (12, "review"),
            (13, "submit"),
        ):
            program.append(
                (
                    stamp(item["close_time"], milliseconds=seconds * 1000),
                    2,
                    operation,
                    index,
                )
            )
        if item.get("revision_price") is not None:
            program.append(
                (stamp(item["close_time"], milliseconds=30000), 2, "revision", index)
            )
    for index, item in enumerate(scenario["actions"]):
        program.append((stamp(item["at"]), 1, "action", index))
    return sorted(program, key=lambda row: (instant(row[0]), row[1]))


def _substance(snapshot: dict) -> str:
    return fingerprint(
        {key: value for key, value in snapshot.items() if key != "as_of"}
    )


def _loss(points: list, at: str, *, day: bool):
    valid = [
        x
        for x in points
        if x["equity"] is not None
        and (
            x["at"][:10] == at[:10]
            if day
            else instant(x["at"]) >= instant(at) - timedelta(hours=24)
        )
    ]
    if not valid:
        return "0"
    return wire(max(ZERO, number(valid[0]["equity"]) - number(valid[-1]["equity"])))


class ReplaySession:
    def __init__(
        self,
        directory: Path,
        manifest: dict,
        venue: SimulatedVenue,
        *,
        restored: dict | None = None,
    ):
        self.directory = directory
        self.venue = venue
        self.manifest = manifest
        self.scenario = manifest["scenario"]
        self.limits = manifest["limits"]
        self.mode = manifest["mode"]
        self.fault = manifest["fault"]
        self.program = schedule(self.scenario)
        self.history = (
            load_history(directory, manifest) if "archive" in self.scenario else []
        )
        self.rounds = restored["rounds"] if restored else []
        self.points = restored["points"] if restored else []
        self.next_step = restored["next_step"] if restored else 0
        self.heartbeat_at = restored["heartbeat_at"] if restored else None
        self.heartbeat_lost = restored["heartbeat_lost"] if restored else False
        self.check = None
        self.external = None
        self.trace = Trace(directory, manifest, resume=restored is not None)
        try:
            self.engine = TradingEngine(
                directory / "trading.sqlite3", **venue.scope, mode=self.mode
            )
            if restored is not None and self.mode == "replay":
                # 先由交易模块复核同一检查点，之后仍须再次独立核账。
                self.engine.resume_checkpoint()
        except BaseException:
            if hasattr(self, "engine"):
                self.engine.close()
            self.trace.close()
            raise

    def close(self):
        try:
            self.engine.close()
        finally:
            self.trace.close()

    def _heartbeat(self, at, decision_id, phase, *, changed=False):
        # 活动监督与是否产出委托分开。中断后只报告最后真实成功的合成采样时刻。
        if self.fault == "heartbeat-loss" and phase == "preflight":
            self.heartbeat_lost = True
        if not self.heartbeat_lost:
            self.heartbeat_at = at
        health = {
            "heartbeat_ok": not self.heartbeat_lost,
            "heartbeat_at": self.heartbeat_at,
            "clock_skew_ms": (self.limits["max_clock_skew_ms"] + 1)
            if self.fault == "clock-drift"
            else 0,
            "writer_ok": True,
            "audit_ok": True,
            "frozen": bool(self.engine.state()["locks"]),
            "protection_ok": not bool(self.venue.protection_waiting),
        }
        self.trace.record(
            "M08",
            "heartbeat",
            at,
            {**health, "phase": phase, "account_changed": changed},
            decision_id,
        )
        return health

    def _reconcile(
        self, at: str, decision_id: str | None = None, *, include_point=True
    ) -> dict:
        snapshot = self.venue.read_account(at)
        if self.fault == "missing-fill" and len(snapshot["fills"]) > 1:
            snapshot["fills"].pop(1)
        check = self.engine.reconcile(at, snapshot)
        self.trace.record("M07", "reconciliation", at, check, decision_id)
        self._heartbeat(at, decision_id, "reconciliation")
        if include_point:
            add_equity(self.points, at, check)
        self.external = snapshot
        self.check = check
        return check

    def _start(self):
        if self.next_step:
            at = self.venue.now
            self.trace.record(
                "M08",
                "restart",
                at,
                {
                    "next_step": self.next_step,
                    "venue_cursor": self.venue.cursor,
                    "state": "RECOVERY",
                },
            )
            self._reconcile(at, include_point=False)
            return
        initial = self.scenario["initial"]
        self.engine.initialize(
            **{
                key: initial[key]
                for key in (
                    "cash",
                    "collateral",
                    "multiplier",
                    "leverage",
                    "maintenance_rate",
                )
            }
        )
        first = min(
            self.program[0][0], self.scenario["rounds"][0]["close_time"], key=instant
        )
        self.trace.record(
            "M08",
            "start",
            first,
            {
                "initial": initial,
                "mode": self.mode,
                "fault": self.fault,
                "config_hash": self.manifest["config_hash"],
                "venue_manifest_id": self.venue.manifest_id,
            },
        )

    def _publish(self, at, index):
        item = self.scenario["rounds"][index].copy()
        decision_id = f"D{index + 1}"
        if self.history:
            row = self.history[index]
            if row["close_time"] != item["close_time"] or instant(
                row["available_at"]
            ) > instant(at):
                raise ValueError("均线窗口时刻不符或尚不可得")
            item.update(history=row["history"], direction=row["direction"])
            if row["direction"] is None:
                item["mode"] = "missing"
            if row["direction"] != 1:
                item["demand"] = "0"
                item["stop_price"] = None
        data = scenario_round(
            self.directory / "market.sqlite3",
            **{k: v for k, v in item.items() if k != "demand"},
            fee_rate=self.scenario["initial"]["fee_rate"],
        )
        source = data["manifest"]
        self.trace.record(
            "M01",
            "source",
            at,
            {k: source[k] for k in ("raw_ids", "basis", "instrument_id")},
            decision_id,
        )
        self.trace.record(
            "M02",
            "market",
            at,
            {
                k: data[k]
                for k in (
                    "market",
                    "features",
                    "spec",
                    "fee",
                    "risk",
                    "manifest",
                )
            },
            decision_id,
        )
        if self.history:
            self.trace.record("M03", "history", at, self.history[index], decision_id)
        self.trace.record(
            "M03",
            "signal",
            at,
            {
                k: data[k]
                for k in (
                    "signal",
                    "forecast",
                    "status",
                    "reasons",
                )
            },
            decision_id,
        )
        self.rounds.append(
            {
                "decision_id": decision_id,
                "close_time": item["close_time"],
                "inputs": data,
                "demand": item["demand"],
                **({"history": item["history"]} if self.history else {}),
                "account": None,
                "plan": None,
                "review": None,
                "submission": None,
                "reasons": [],
                "outcome": "NO_NEW_DECISION",
            }
        )

    def _revision(self, at, index):
        item = self.scenario["rounds"][index]
        row = self.rounds[index]
        end = instant(item["close_time"])
        engine = DataEngine(self.directory / "market.sqlite3")

        def visible(cutoff):
            bars = engine.get_bars(
                [item["instrument_id"]], "1h", end - timedelta(hours=1), end, cutoff
            )
            return [
                {
                    key: bar[key]
                    for key in ("revision_seq", "version_id", "available_at", "close")
                }
                for bar in bars
            ]

        revision = {
            "cutoff": row["inputs"]["cutoff"],
            "as_known": visible(row["inputs"]["cutoff"]),
            "as_revised": visible(at),
            "original_fingerprint": row["inputs"]["manifest"]["fingerprint"],
        }
        row["revision"] = revision
        self.trace.record("M02", "revision", at, revision, row["decision_id"])

    def _plan(self, at, index):
        row = self.rounds[index]
        if row["account"] is None:
            row["reasons"] = ["account.unverified"]
            self.trace.record(
                "M04", "blocked", at, {"reasons": row["reasons"]}, row["decision_id"]
            )
            return
        plan = self.engine.plan_round(
            row["decision_id"],
            at,
            row["inputs"],
            row["account"],
            demand=row["demand"],
            limits=self.limits,
        )
        row["plan"] = plan
        row["outcome"] = plan["status"]
        row["reasons"].extend(plan["reasons"])
        self.trace.record("M04", "plan", at, plan, row["decision_id"])

    def _context(self, at: str, row: dict, *, preflight: bool):
        data = row["inputs"]
        product = data["market"]["instrument_id"]
        latest = self.venue.read_account(at)
        changed = row["external_fingerprint"] != _substance(latest)
        account = deepcopy(row["account"])
        if changed:
            # 与核准截面相比有新事实。必须再次完整对账，不能复用原审批。
            account["reconciliation_status"] = "pending"
        if preflight and self.fault == "changed-account":
            account["open_orders"].append({"order_id": "unreviewed-order"})
        health = self._heartbeat(
            at,
            row["decision_id"],
            "preflight" if preflight else "review",
            changed=changed or (preflight and self.fault == "changed-account"),
        )
        return synthetic_context(
            at,
            account=account,
            run_id=self.manifest["run_id"],
            mode=self.mode,
            markets={product: data["market"]},
            specs={product: data["spec"]},
            fees={product: data["fee"]},
            margin_ok=self.fault != "reject",
            **health,
            risk_state=self.limits["risk_state"],
            daily_loss=_loss(self.points, at, day=True),
            rolling_loss=_loss(self.points, at, day=False),
        )

    def _review(self, at, index):
        row = self.rounds[index]
        if not row["plan"] or row["plan"]["status"] != "PLANNED":
            return
        review = self.engine.review_batch(
            row["plan"], self._context(at, row, preflight=False)
        )
        self.trace.record("M05", "review", at, review, row["decision_id"])
        row["review"] = review
        row["reasons"].extend(review["reasons"])
        row["outcome"] = "SHADOW" if self.mode == "shadow" else review["action"].upper()

    def _accounting(self, at: str, decision_id: str | None, result: dict):
        self.trace.record(
            "M07",
            "accounting",
            at,
            accounting(self.engine.state(), result),
            decision_id,
        )

    def _submit(self, at, index):
        row = self.rounds[index]
        if (
            self.mode == "shadow"
            or not row["review"]
            or row["review"]["action"] not in ("allow", "reduce_only")
        ):
            return
        decision_id = row["decision_id"]
        response = self.engine.submit(
            row["plan"],
            row["review"],
            self.venue,
            lambda: self._context(at, row, preflight=True),
        )
        row["submission"] = response
        row["reasons"].extend(response["reasons"])
        row["outcome"] = "SENT" if response["sent"] else "BLOCKED"
        received = self.venue.now or at
        self.trace.record(
            "M06", "submission", received, {"send_at": at, **response}, decision_id
        )
        for item in response["results"]:
            client = item.get("client_order_id")
            if item.get("status") == "unknown":
                row["outcome"] = "UNKNOWN"
                self._accounting(received, decision_id, item)
                # 回执丢失分支仅补查原单。单次查询不到仍保留冻结。
                if self.fault == "timeout":
                    for _ in range(2):
                        found = self.engine.query(client, self.venue, received)
                        self.trace.record(
                            "M06",
                            "query",
                            received,
                            {"client_order_id": client, "result": found},
                            decision_id,
                        )
                        if found["status"] != "unknown":
                            break
            elif item.get("update"):
                if item["status"] == "rejected":
                    row["outcome"] = "REJECTED"
                self.trace.record(
                    "M06",
                    "report",
                    received,
                    {
                        "update": item["update"],
                        "fills": [],
                        "protection": self.engine.state()["protection"],
                        "duplicate": False,
                    },
                    decision_id,
                )
                self._accounting(received, decision_id, item)

    def _action(self, at, index):
        action = self.scenario["actions"][index]
        ordinal = action["order"]
        if ordinal > len(self.venue.clients):
            self.trace.record(
                "M08",
                "skipped_action",
                at,
                {"action": action, "reason": "no_submitted_order"},
            )
            return
        client = self.venue.clients[ordinal - 1]
        order = self.venue.orders[client]
        decision_id = order["intent"]["decision_id"]
        if action["kind"] == "query":
            response = self.engine.query(client, self.venue, at)
        elif order["status"] in ACTIVE and not order["intent"]["reduce_only"]:
            response = self.engine.cancel(client, self.venue, at)
        else:
            self.trace.record(
                "M08",
                "skipped_action",
                at,
                {"action": action, "reason": "no_active_opener"},
                decision_id,
            )
            return
        self.trace.record(
            "M06",
            action["kind"],
            at,
            {"client_order_id": client, "result": response},
            decision_id,
        )

    def _report(self, at, report, *, duplicate=False):
        client = report["update"]["client_order_id"]
        order = self.venue.orders[client]
        decision_id = order["intent"]["decision_id"]
        response = self.engine.on_report(report)
        self.trace.record(
            "M06", "report", at, {"duplicate": duplicate, **report}, decision_id
        )
        self._accounting(at, decision_id, response)
        if (
            self.fault == "duplicate"
            and report["update"]["status"] == "canceled"
            and not duplicate
        ):
            prior = next((r for r in reversed(order["reports"]) if r["fills"]), None)
            if prior:
                self._report(at, prior, duplicate=True)

    def _market(self, at):
        for event in self.venue.advance_until(at):
            self.trace.record("M08", "market_event", at, event)
            if event["kind"] == "order":
                for report in event["reports"]:
                    self._report(at, report)
            elif event["kind"] == "funding" and event["bill"] is not None:
                bill = deepcopy(event["bill"])
                if self.fault == "funding-sign":
                    bill["amount"] = wire(-number(bill["amount"]))
                # 一笔结算未必只属于一条策略决策，原始账单编号始终保留。
                related = {
                    order["intent"]["decision_id"]
                    for order in self.venue.orders.values()
                    if order["intent"]["instrument_id"] == PERP
                    and number(order["filled"])
                }
                decision_id = next(iter(related)) if len(related) == 1 else None
                result = self.engine.settle(
                    event["funding_event"],
                    bill,
                    source="scenario",
                    decision_id=decision_id,
                )
                self._accounting(at, decision_id, result)
            elif event["kind"] == "protection_fill":
                result = self.engine.apply_protection(
                    event["fill"], protection=event["protection"]
                )
                self.trace.record("M06", "protection_fill", at, event)
                self._accounting(at, None, result)
            elif event["kind"] == "protection_pending":
                self.engine.freeze("protection.trigger_pending", at, event["event_id"])
                self._accounting(at, None, event)

    def _execute(self, at, operation, index):
        if operation == "market":
            self._market(at)
            return
        self.venue.advance_until(at)
        if operation == "reconcile":
            row = self.rounds[index]
            check = self._reconcile(at, row["decision_id"])
            row["account"] = check["account"]
            row["reconciliation_status"] = check["status"]
            row["external_fingerprint"] = _substance(self.external)
            row["reconciliation_id"] = check["reconciliation_id"]
        else:
            operations = {
                "publish": self._publish,
                "action": self._action,
                "plan": self._plan,
                "review": self._review,
                "submit": self._submit,
                "revision": self._revision,
            }
            operations[operation](at, index)

    def run(self, *, stop_after_first_fill: bool = False) -> dict | None:
        self._start()
        while self.next_step < len(self.program):
            at, _, operation, index = self.program[self.next_step]
            self._execute(at, operation, index)
            self.next_step += 1
            if stop_after_first_fill and self.venue.wallet["fills"]:
                # 检查点同时保存经核对的账户、业务游标和剩余市场事件。
                self._reconcile(self.venue.now, include_point=False)
                self.trace.record(
                    "M08",
                    "pause",
                    self.venue.now,
                    {"next_step": self.next_step, "venue_cursor": self.venue.cursor},
                )
                return None
        final_at = stamp(self.venue.now, milliseconds=1000)
        self._reconcile(final_at)
        state = self.engine.state()
        self.trace.record(
            "M08",
            "finish",
            final_at,
            {
                "calls": self.venue.calls,
                "locks": state["locks"],
                "reconciliation_status": self.check["status"],
                "cursor": state["cursor"],
            },
        )
        return export(
            self.directory,
            self.manifest,
            venue=self.venue,
            rounds=self.rounds,
            points=self.points,
            state=state,
            audit=self.engine.audit(),
            external=self.external,
            check=self.check,
            trace=self.trace,
        )
