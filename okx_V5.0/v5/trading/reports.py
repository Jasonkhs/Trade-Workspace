"""M06 接收模拟事实。订单累计进度与逐笔库存分开，保护与风险占用随事件留痕。"""

from __future__ import annotations

import json

from .common import (
    ORDER_STATES,
    TERMINAL,
    ZERO,
    Rejection,
    Wire,
    check_scope,
    digest,
    encode,
    fields,
    integer,
    label,
    number,
    ordered_copy,
    require,
    side_sign,
    time,
)
from .economics import (
    UPDATE_FIELDS,
    check_fill,
    fact_fields,
    protection_problems,
    semantic,
)
from .ledger import Ledger


def _check_update(update: Wire, intent: Wire, sent_at: str) -> None:
    fact_fields(update, UPDATE_FIELDS, "OrderUpdate")
    label(update["order_id"], "order_id")
    require(
        update["order_intent_id"] == intent["order_intent_id"],
        "order_intent_id.mismatch",
    )
    require(
        update["client_order_id"] == intent["client_order_id"],
        "client_order_id.mismatch",
    )
    require(
        time(sent_at)
        <= time(update["event_time"])
        <= time(update["received_at"])
        <= time(update["available_at"]),
        "update.clock",
    )
    integer(update["exchange_sequence"], "OrderUpdate.exchange_sequence")
    status = update["status"]
    require(status in ORDER_STATES, "order.status")
    filled = number(update["filled_quantity"], "filled_quantity", nonnegative=True)
    total = number(intent["quantity"])
    require(filled <= total, "order.overfill")
    if status == "filled":
        require(filled == total, "order.filled_quantity")
    elif status == "partially_filled":
        require(ZERO < filled < total, "order.partial_quantity")
    elif status in ("rejected", "new"):
        require(filled == ZERO, "order.unfilled")
    if filled > ZERO:
        number(update["avg_fill_price"], "order.average", positive=True)
    elif update["avg_fill_price"] is not None:
        require(number(update["avg_fill_price"]) == ZERO, "order.average_empty")


def _match_fill(fill: Wire, update: Wire, intent: Wire, sent_at: str) -> None:
    check_fill(fill)
    require(fill["order_id"] == update["order_id"], "fill.order")
    require(
        fill["instrument_id"] == intent["instrument_id"]
        and fill["side"] == intent["side"],
        "fill.instrument_or_side",
    )
    require(time(fill["fill_time"]) >= time(sent_at), "fill.before_send")
    require(time(fill["fill_time"]) <= time(update["received_at"]), "fill.future")


class Reports:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self.store = ledger.store
        self.db = ledger.db

    def _inputs(self, identifier: str) -> Wire:
        row = self.db.execute(
            "SELECT inputs FROM decisions WHERE decision_id=?", (identifier,)
        ).fetchone()
        require(row, "decision.missing")
        return json.loads(row["inputs"])

    def occupation(self, data: Wire, at: str) -> Wire:
        return self.ledger.occupation(data, at)

    def _protection(self, report: Wire, intent: Wire, data: Wire, at: str) -> list[str]:
        product = intent["instrument_id"]
        protections = report.get("protection")
        previous = self.store.get("protection", [])
        previous_at = self.store.get("protection_at")
        if previous_at and time(at) < time(previous_at):
            return []
        stops = {}
        for item in previous:
            stops[item["instrument_id"]] = item["trigger_price"]
        approved = data["signals"][product]["trade_plan"][product]["stop_price"]
        if approved and not intent["reduce_only"]:
            old = stops.get(product)
            if (
                old is None
                or (number(approved) - number(old)) * side_sign(intent["side"]) > ZERO
            ):
                stops[product] = approved
        try:
            issues = protection_problems(protections, self.ledger.balances, stops=stops)
        except Rejection as exc:
            return [str(exc)]
        if not issues:
            self.store.set("protection", protections)
            self.store.set("protection_at", at)
            links = self.store.get("protected_decisions", {})
            for item in protections:
                if item["instrument_id"] == product:
                    links[item["order_id"]] = intent["decision_id"]
            self.store.set("protected_decisions", links)
        return issues

    def _fill_totals(self, order_id: str) -> tuple:
        quantity = value = ZERO
        for fact in self.ledger.fact_rows("fill"):
            item = fact["content"]
            if item["order_id"] == order_id:
                quantity += number(item["quantity"])
                value += number(item["quantity"]) * number(item["price"])
        return quantity, value

    def on_report(self, report: Wire, *, expected_client: str | None = None) -> Wire:
        try:
            data = ordered_copy(report)
            fields(data, ("update", "fills"), "report")
            check_scope(data, self.store.scope)
            require(isinstance(data["fills"], list), "report.fills")
            fields(data["update"], UPDATE_FIELDS, "OrderUpdate")
            if expected_client is not None:
                require(
                    data["update"]["client_order_id"] == expected_client,
                    "reply.client_order_id",
                )
            with self.store.transaction():
                return self._process(data)
        except Rejection as exc:
            with self.store.transaction():
                try:
                    ref = digest(report)
                except (TypeError, ValueError):
                    ref = "invalid_report"
                self.store.record(
                    "report_quarantine", None, {"reason": str(exc), "reference": ref}
                )
                self.store.freeze(str(exc), None, ref)
            return {"status": "quarantined", "reasons": [str(exc)], "entries": []}

    def _process(self, report: Wire) -> Wire:
        update = report["update"]
        client = label(update["client_order_id"], "client_order_id")
        row = self.db.execute(
            "SELECT * FROM dispatch WHERE client_id=?", (client,)
        ).fetchone()
        require(row and row["send_at"], "report.identity_missing")
        intent = json.loads(row["intent"])
        _check_update(update, intent, row["send_at"])
        order_id = update["order_id"]
        require(row["order_id"] in (None, order_id), "order_id.conflict")
        owner = self.db.execute(
            "SELECT client_id FROM dispatch WHERE order_id=?", (order_id,)
        ).fetchone()
        require(not owner or owner["client_id"] == client, "order_id.cross_client")
        at = update["received_at"]
        sequence = update["exchange_sequence"]
        prior = self.db.execute(
            "SELECT report FROM reports WHERE order_id=? AND exchange_seq=?",
            (order_id, sequence),
        ).fetchone()
        if prior:
            before = json.loads(prior["report"])
            if before == report:
                return {"status": "duplicate", "reasons": [], "entries": []}
            if semantic(before["update"]) != semantic(update):
                self.store.record(
                    "report_conflict", at, {"original": before, "incoming": report}
                )
                self.store.freeze("report.conflict", at, client)
                return {
                    "status": "quarantined",
                    "reasons": ["report.conflict"],
                    "entries": [],
                }
        else:
            self.db.execute(
                "INSERT INTO reports VALUES (?,?,?)",
                (order_id, sequence, encode(report)),
            )
        latest = json.loads(row["latest"]) if row["latest"] else None
        fresh = not latest or sequence > latest["exchange_sequence"]
        problems = []
        if latest and fresh:
            if latest["status"] in TERMINAL and latest["status"] != update["status"]:
                fresh = False
                problems.append("order.terminal_regression")
            elif number(update["filled_quantity"]) < number(latest["filled_quantity"]):
                fresh = False
                problems.append("order.cumulative_regression")
        if fresh:
            latest = update
            phase = "terminal" if update["status"] in TERMINAL else "acknowledged"
            if update["status"] == "unknown":
                problems.append("unknown_order")
                phase = "unknown"
            self.db.execute(
                "UPDATE dispatch SET phase=?,order_id=?,latest=? WHERE client_id=?",
                (phase, order_id, encode(update), client),
            )
        inputs = self._inputs(intent["decision_id"])
        entries = []
        for fill in report["fills"]:
            _match_fill(fill, update, intent, row["send_at"])
            result = self.ledger.book_fill(fill, intent["decision_id"])
            if result["status"] == "conflict":
                problems.append("fill.conflict")
            entries.extend(result["entries"])
            self._economic_checks(fill, intent, inputs, problems)

        recorded, value = self._fill_totals(order_id)
        if recorded != number(latest["filled_quantity"]):
            problems.append("order.detail_gap")
        elif recorded and value / recorded != number(latest["avg_fill_price"]):
            problems.append("order.average_mismatch")
        if fresh or entries:
            problems.extend(self._protection(report, intent, inputs, at))
        elif prior and before.get("protection") != report.get("protection"):
            problems.append("protection.report_conflict")
        for issue in set(problems):
            self.store.freeze(issue, at, client)
        occupation = self.occupation(inputs, at)
        self.store.record(
            "order_report",
            at,
            {
                "client_order_id": client,
                "order_id": order_id,
                "sequence": sequence,
                "update": update,
                "current": latest,
                "fills": report["fills"],
                "protection": report.get("protection"),
                "effective_protection": self.store.get("protection"),
                "reasons": problems,
                "risk_occupation": occupation,
                "balances": self.ledger.balances,
            },
        )
        return {
            "status": latest["status"],
            "update": latest,
            "reasons": problems,
            "entries": entries,
            "risk_occupation": occupation,
        }

    @staticmethod
    def _economic_checks(
        fill: Wire, intent: Wire, inputs: Wire, problems: list[str]
    ) -> None:
        """实际回报偏离审批仍须记账，另附阻断证据。"""
        product = intent["instrument_id"]
        spec, fee = inputs["specs"][product], inputs["fees"][product]
        amount, price = number(fill["quantity"]), number(fill["price"])
        if (price - number(intent["price_limit"])) * side_sign(intent["side"]) > ZERO:
            problems.append("fill.limit_breach")
        if amount % number(spec["lot_size"]) or price % number(spec["tick_size"]):
            problems.append("fill.step_breach")
        base = amount * number(spec["contract_multiplier"])
        value = base if fee["fee_asset"] == "BTC" else base * price
        if fill["fee_asset"] != fee["fee_asset"] or value * number(
            fee[fill["liquidity_role"] + "_rate"]
        ) != number(fill["fee_amount"]):
            problems.append("fill.fee_difference")
