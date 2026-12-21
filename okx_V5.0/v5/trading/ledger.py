"""M07 幂等交易账本。原始事实、余额、分录和游标在单个事务中提交。"""

from __future__ import annotations

import json

from .common import (
    PERP,
    SPOT,
    TERMINAL,
    ZERO,
    Rejection,
    Wire,
    digest,
    encode,
    fields,
    integer,
    iso,
    label,
    number,
    ordered_copy,
    require,
    side_sign,
    time,
    wire,
)
from .economics import (
    check_fill,
    check_funding,
    check_transfer,
    new_balances,
    project,
    protection_problems,
    semantic,
)
from .storage import Store


def select_funding(
    *, database: list[Wire], scenario: list[Wire]
) -> tuple[str, list[Wire]]:
    """整轮只许一种已确定的结算来源。必须在入账前选定。"""
    require(not (database and scenario), "funding.source_conflict")
    return ("database", database) if database else ("scenario", scenario)


class Ledger:
    def __init__(self, store: Store):
        self.store = store
        self.db = store.db

    def initialize(
        self,
        *,
        cash: str,
        collateral: str,
        multiplier: str,
        leverage: int,
        maintenance_rate: str,
        btc: str = "0",
        contracts: str = "0",
        spot_entry: str = "0",
        perp_entry: str = "0",
        protection: list[Wire] | None = None,
        pending: list[Wire] | None = None,
        peak_equity: str | None = None,
    ) -> None:
        """声明唯一一次期初状态。没有期初峰值时从首次完整、匹配的估值开始。"""
        number(cash, "cash", nonnegative=True)
        number(collateral, "collateral", nonnegative=True)
        number(multiplier, "multiplier", positive=True)
        require(integer(leverage, "leverage", 1) <= 30, "leverage.range")
        require(
            number(maintenance_rate, "maintenance_rate", nonnegative=True) < 1,
            "maintenance_rate.range",
        )
        for key, quantity, basis in (
            ("btc", btc, spot_entry),
            ("contracts", contracts, perp_entry),
        ):
            amount = number(quantity, key, nonnegative=key == "btc")
            price = number(basis, key + ".entry", nonnegative=True)
            require(bool(amount) == bool(price), key + ".entry")
        if peak_equity is not None:
            number(peak_equity, "peak_equity", positive=True)
        initial = ordered_copy(
            {
                "cash": cash,
                "collateral": collateral,
                "multiplier": multiplier,
                "leverage": leverage,
                "maintenance_rate": maintenance_rate,
                "btc": btc,
                "contracts": contracts,
                "spot_entry": spot_entry,
                "perp_entry": perp_entry,
                "protection": protection or [],
                "pending": pending or [],
                "peak_equity": peak_equity,
            }
        )
        for item in initial["pending"]:
            fields(
                item,
                (
                    "order_id",
                    "instrument_id",
                    "quantity",
                    "side",
                    "reduce_only",
                    "price_limit",
                    "stop_price",
                ),
                "pending",
            )
            require(item["instrument_id"] in (SPOT, PERP), "pending.instrument_id")
            label(item["order_id"], "pending.order_id")
            side_sign(item["side"])
            require(type(item["reduce_only"]) is bool, "pending.reduce_only")
            for key in ("quantity", "price_limit", "stop_price"):
                number(item[key], key, positive=True)
        problems = protection_problems(initial["protection"], initial)
        with self.store.transaction():
            previous = self.store.get("initial")
            if previous:
                require(previous == initial, "initial.conflict")
                return
            require(
                not self.db.execute("SELECT 1 FROM facts LIMIT 1").fetchone(),
                "initial.orphan_facts",
            )
            self.store.set("initial", initial)
            self.store.set("balances", new_balances(initial))
            self.store.set("peak", peak_equity)
            self.store.set("protection", initial["protection"])
            self.store.record("initial", None, initial)
            for problem in problems:
                self.store.freeze(problem, None, "initial")

    @property
    def initial(self) -> Wire:
        initial = self.store.get("initial")
        require(initial, "initial.missing")
        return initial

    @property
    def balances(self) -> Wire:
        state = self.store.get("balances")
        require(state, "initial.missing")
        return state

    def fact_rows(self, kind: str | None = None) -> list[Wire]:
        query = "SELECT * FROM facts"
        params = ()
        if kind:
            query += " WHERE kind=?"
            params = (kind,)
        rows = []
        for row in self.db.execute(query + " ORDER BY seq", params):
            rows.append({**dict(row), "content": json.loads(row["content"])})
        return rows

    def _rebuild(self) -> tuple[Wire, list[Wire]]:
        """晚到成交改变经济次序时只重算投影，原事实和审计记录保留原样。"""
        initial = self.initial
        balances = new_balances(initial)
        pending = []
        facts = sorted(self.fact_rows(), key=self._sort_key)
        for fact in facts:
            entries = self._project(balances, fact, initial)
            pending.append((fact["fact_key"], entries))
        return balances, pending

    def _sort_key(self, fact: Wire):
        sequence = fact["exchange_seq"]
        return (
            time(fact["event_at"]),
            sequence if sequence is not None else -1,
            fact["seq"],
        )

    def _project(self, state: Wire, fact: Wire, initial: Wire) -> list[Wire]:
        return project(
            state,
            fact,
            account_id=self.store.scope["account_id"],
            multiplier=number(initial["multiplier"]),
        )

    def _write_entries(self, key: str, entries: list[Wire]) -> None:
        # 原始事实和每次生成的分录都在 journal 可查。entries 只是当前物化视图。
        self.db.execute("DELETE FROM entries WHERE fact_key=?", (key,))
        for entry in entries:
            self.db.execute(
                "INSERT INTO entries VALUES (?,?,?)",
                (entry["idempotency_key"], key, encode(entry)),
            )

    def _add(
        self,
        kind: str,
        content: Wire,
        key: str,
        event_at: str,
        seq: int | None,
        decision_id: str | None,
    ) -> Wire:
        existing = self.db.execute(
            "SELECT content,seq FROM facts WHERE fact_key=?", (key,)
        ).fetchone()
        if existing:
            original = json.loads(existing["content"])
            if kind == "funding":
                same = original["source"] == content["source"] and (
                    semantic(original["bill"]) == semantic(content["bill"])
                    and semantic(original["event"]) == semantic(content["event"])
                )
            else:
                same = semantic(original) == semantic(content)
            if not same:
                self.store.record(
                    "fact_conflict",
                    event_at,
                    {
                        "fact_key": key,
                        "original": original,
                        "incoming": content,
                    },
                )
                self.store.freeze(kind + ".conflict", event_at, key)
                return {
                    "status": "conflict",
                    "entries": [],
                    "cursor": self.balances["cursor"],
                }
            return {"status": "duplicate", "entries": [], "cursor": existing["seq"]}

        at = iso(time(event_at))
        if kind in ("fill", "funding") and (
            kind == "funding" or content["instrument_id"] == PERP
        ):
            other = "fill" if kind == "funding" else "funding"
            for row in self.db.execute(
                "SELECT * FROM facts WHERE event_at=? AND kind=?", (at, other)
            ):
                if (
                    other == "fill"
                    and json.loads(row["content"])["instrument_id"] != PERP
                ):
                    continue
                if (
                    seq is None
                    or row["exchange_seq"] is None
                    or seq == row["exchange_seq"]
                ):
                    ambiguity = {
                        "reference": key,
                        "kind": kind,
                        "other_key": row["fact_key"],
                    }
                    self.store.record("ambiguous_order", at, ambiguity)
                    self.store.set("ambiguous", ambiguity)
                    self.store.freeze("funding.ambiguous_order", at, key)
                    if kind == "funding":
                        # 不能用不确定的结算仓位核定收支，但必须保留原始账单。
                        self.store.record("pending_bill", at, content)
                        return {
                            "status": "pending",
                            "entries": [],
                            "cursor": self.balances["cursor"],
                        }
        row = self.db.execute(
            "INSERT INTO facts(fact_key,kind,event_at,exchange_seq,content,decision_id) VALUES (?,?,?,?,?,?)",
            (key, kind, at, seq, encode(content), decision_id),
        )
        fact = {
            "seq": row.lastrowid,
            "fact_key": key,
            "kind": kind,
            "event_at": at,
            "exchange_seq": seq,
            "content": content,
            "decision_id": decision_id,
        }
        high = self.store.get("last_fact")
        late = high and self._sort_key(fact) < self._sort_key(high)
        if late:
            balances, groups = self._rebuild()
            for fact_key, entries in groups:
                self._write_entries(fact_key, entries)
            changes = next(items for fact_key, items in groups if fact_key == key)
            self.store.record(
                "chronology_rebuilt", at, {"fact_key": key, "groups": groups}
            )
        else:
            balances = self.balances
            changes = self._project(balances, fact, self.initial)
            self._write_entries(key, changes)
            self.store.set(
                "last_fact", {k: fact[k] for k in ("event_at", "exchange_seq", "seq")}
            )

        self.store.set("balances", balances)
        self.store.invalidate_account()
        if balances["funding_differences"]:
            self.store.freeze("funding.difference", at, key)
        if any(number(balances[k]) < ZERO for k in ("cash", "collateral", "btc")):
            self.store.freeze("balance.negative", at, key)
        self.store.record(
            "ledger", at, {"fact_key": key, "entries": changes, "balances": balances}
        )
        return {"status": "applied", "entries": changes, "cursor": balances["cursor"]}

    def book_fill(self, fill: Wire, decision_id: str | None = None) -> Wire:
        check_fill(fill)
        key = digest(["fill", fill["instrument_id"], fill["order_id"], fill["fill_id"]])
        return self._add(
            "fill", fill, key, fill["fill_time"], fill["exchange_sequence"], decision_id
        )

    def apply_event(
        self,
        event: Wire,
        *,
        kind: str = "fill",
        decision_id: str | None = None,
        unit: str | None = None,
    ) -> Wire:
        """导入已有逐笔事实或余额流水，不产生模拟请求。结算必须走 settle 双证入口。"""
        try:
            raw = ordered_copy(event)
            if decision_id is not None:
                label(decision_id, "decision_id")
            with self.store.transaction():
                if kind == "fill":
                    require(
                        unit is None
                        or unit
                        == ("BTC" if raw.get("instrument_id") == SPOT else "contract"),
                        "FillEvent.unit",
                    )
                    return self.book_fill(raw, decision_id)
                require(kind in ("transfer", "adjustment"), "event.kind")
                check_transfer(raw)
                require(unit is None or unit == raw["asset"], "transfer.unit")
                return self._add(
                    kind,
                    raw,
                    digest([kind, raw["transfer_id"]]),
                    raw["event_time"],
                    None,
                    None,
                )
        except Rejection as exc:
            self._quarantine(exc, event)
            raise

    def _quarantine(self, error: Rejection, raw: Wire) -> None:
        with self.store.transaction():
            try:
                reference = digest(raw)
            except (ValueError, TypeError):
                reference = "invalid_input"
            self.store.record(
                "quarantine", None, {"reason": str(error), "reference": reference}
            )
            self.store.freeze(str(error), None, reference)

    def settle(
        self, event: Wire, bill: Wire, *, source: str, decision_id: str | None = None
    ) -> Wire:
        """唯一版本的结算行情用于验算，账单带符号收支只计一次。"""
        try:
            event, bill = ordered_copy(event), ordered_copy(bill)
            if decision_id is not None:
                label(decision_id, "decision_id")
            check_funding(event, bill)
            require(source in ("scenario", "database"), "funding.source")
            at = iso(time(event["funding_time"]))
            key = digest(["funding", PERP, at])
            with self.store.transaction():
                prior = self.store.get("funding_source")
                require(prior is None or prior == source, "funding.source_conflict")
                self.store.set("funding_source", source)
                for fact in self.fact_rows("funding"):
                    old = fact["content"]["bill"]
                    require(
                        fact["fact_key"] == key or old["bill_id"] != bill["bill_id"],
                        "bill.id_conflict",
                    )
                content = {"event": event, "bill": bill, "source": source}
                return self._add(
                    "funding",
                    content,
                    key,
                    at,
                    bill.get("exchange_sequence"),
                    decision_id,
                )
        except Rejection as exc:
            self._quarantine(exc, {"event": event, "bill": bill})
            raise

    def occupation(self, data: Wire, at: str) -> Wire:
        """未终结的普通开仓单始终占用最坏风险，保护委托不占用新增预算。"""
        balances = self.balances
        protection = self.store.get("protection", [])
        occupied = {}
        pending_orders = self.open_orders()
        total = ZERO
        for product in data["instruments"]:
            held = abs(number(balances["btc" if product == SPOT else "contracts"]))
            basis = number(balances["spot_entry" if product == SPOT else "perp_entry"])
            plan = data["signals"][product]["trade_plan"][product]
            multiplier = number(data["specs"][product]["contract_multiplier"])
            stress = number(data["limits"]["stress_per_btc"][product])
            active = next(
                (p for p in protection if p["instrument_id"] == product), None
            )
            stop = active["trigger_price"] if active else plan.get("stop_price")
            committed = ZERO
            if held:
                if stop is None:
                    result = {
                        "status": "unverified",
                        "reason": "missing_stop",
                        "at": at,
                    }
                    self.store.set("risk_occupation", result)
                    return result
                committed = held * (abs(basis - number(stop)) + stress) * multiplier
            pending = amount = ZERO
            for order in pending_orders:
                if order["instrument_id"] != product or order["reduce_only"]:
                    continue
                quantity = number(order["quantity"])
                amount += quantity
                pending += (
                    quantity
                    * (
                        abs(number(order["price_limit"]) - number(order["stop_price"]))
                        + stress
                    )
                    * multiplier
                )
            total += committed + pending
            occupied[product] = {
                "held": wire(held),
                "pending": wire(amount),
                "position_risk": wire(committed),
                "pending_risk": wire(pending),
                "reserved": wire(committed + pending),
                "protected": active["quantity"] if active else "0",
            }
        result = {"by_instrument": occupied, "total": wire(total), "at": at}
        self.store.set("risk_occupation", result)
        return result

    def apply_protection(self, fill: Wire, *, protection: list[Wire]) -> Wire:
        """核准已生效保护与其迟到成交的对应关系，重复事实按原键处理。"""
        fill, protection = ordered_copy(fill), ordered_copy(protection)
        check_fill(fill)
        key = digest(["fill", fill["instrument_id"], fill["order_id"], fill["fill_id"]])
        with self.store.transaction():
            if self.db.execute(
                "SELECT 1 FROM facts WHERE fact_key=?", (key,)
            ).fetchone():
                return self.book_fill(fill)
            current = self.store.get("protection", [])
            matches = [item for item in current if item["order_id"] == fill["order_id"]]
            require(len(matches) == 1, "protection.unknown")
            item = matches[0]
            require(
                item["side"] == fill["side"]
                and item["instrument_id"] == fill["instrument_id"]
                and number(fill["quantity"]) <= number(item["quantity"])
                and item["active"] is True
                and item["reduce_only"] is True,
                "protection.mismatch",
            )
            decision = self.store.get("protected_decisions", {}).get(item["order_id"])
            result = self.book_fill(fill, decision)
            issues = protection_problems(protection, self.balances)
            self.store.set("protection", protection)
            self.store.set("protection_at", fill["received_at"])
            if decision is not None:
                raw = self.db.execute(
                    "SELECT inputs FROM decisions WHERE decision_id=?", (decision,)
                ).fetchone()
                require(raw, "decision.missing")
                occupation = self.occupation(
                    json.loads(raw["inputs"]), fill["received_at"]
                )
            else:
                occupation = {
                    "status": "unverified",
                    "reason": "missing_initial_limits",
                }
                self.store.set("risk_occupation", occupation)
            self.store.record(
                "protection_trigger",
                fill["received_at"],
                {"fill": fill, "protection": protection, "risk_occupation": occupation},
            )
            for error in issues:
                self.store.freeze(error, fill["received_at"], fill["order_id"])
            return result

    def latest_orders(self) -> list[Wire]:
        return [
            json.loads(r[0])
            for r in self.db.execute(
                "SELECT latest FROM dispatch WHERE latest IS NOT NULL ORDER BY rowid"
            )
        ]

    def open_orders(self) -> list[Wire]:
        active = self.initial["pending"][:]
        for row in self.db.execute("SELECT * FROM dispatch ORDER BY rowid"):
            if row["phase"] in ("rejected", "blocked"):
                continue
            intent = json.loads(row["intent"])
            last = json.loads(row["latest"]) if row["latest"] else None
            if last and last["status"] in TERMINAL:
                continue
            filled = ZERO if not last else number(last["filled_quantity"])
            decision = self.db.execute(
                "SELECT inputs FROM decisions WHERE decision_id=?",
                (intent["decision_id"],),
            ).fetchone()
            product = intent["instrument_id"]
            signal = json.loads(decision["inputs"])["signals"][product]
            active.append(
                {
                    "order_id": row["order_id"],
                    "client_order_id": row["client_id"],
                    "instrument_id": intent["instrument_id"],
                    "side": intent["side"],
                    "quantity": wire(number(intent["quantity"]) - filled),
                    "price_limit": intent["price_limit"],
                    "stop_price": signal["trade_plan"][product]["stop_price"],
                    "reduce_only": intent["reduce_only"],
                    "status": last["status"] if last else "unknown",
                    "cancel_pending": row["cancel_phase"] is not None,
                }
            )
        return active

    def snapshot(self) -> Wire:
        result = self.balances
        facts = self.fact_rows()
        result.update(
            {
                "orders": self.latest_orders(),
                "open_orders": self.open_orders(),
                "protection": self.store.get("protection", []),
                "locks": self.store.locks(),
                "fills": [f["content"] for f in facts if f["kind"] == "fill"],
                "funding_bills": [
                    f["content"]["bill"] for f in facts if f["kind"] == "funding"
                ],
                "transfers": [
                    f["content"]
                    for f in facts
                    if f["kind"] in ("transfer", "adjustment")
                ],
                "entries": [
                    json.loads(r[0])
                    for r in self.db.execute("SELECT body FROM entries ORDER BY rowid")
                ],
                "last_account": self.store.get("account"),
                "peak_equity": self.store.get("peak"),
                "losses": self.store.get("losses"),
                "risk_occupation": self.store.get("risk_occupation", {}),
            }
        )
        return result

    def state(self) -> Wire:
        with self.store.transaction(write=False):
            return self.snapshot()
