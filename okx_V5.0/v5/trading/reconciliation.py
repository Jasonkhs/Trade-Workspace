"""M07 双边对账。传入完整的独立截止截面，不以本地投影构造期待值。"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from .common import (
    ONE,
    PERP,
    SPOT,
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
    time,
    wire,
)
from .economics import (
    BILL_FIELDS,
    UPDATE_FIELDS,
    check_fill,
    check_transfer,
    fact_fields,
    protection_problems,
    semantic,
)
from .ledger import Ledger
from .continuation import confirm_checkpoint

BALANCE_FIELDS = ("cash", "collateral", "btc", "contracts", "spot_entry", "perp_entry")
MARGIN_FIELDS = ("available_balance", "used_margin", "maintenance_margin")
EXTERNAL_FIELDS = (
    "environment",
    "account_id",
    "run_id",
    "as_of",
    "version",
    "complete",
    "cursor",
    "watermark_before",
    "watermark_after",
    "marks",
    "orders",
    "fills",
    "funding",
    "protection",
    "transfers",
    *BALANCE_FIELDS,
    *MARGIN_FIELDS,
)
ACCOUNT_VALID_SECONDS = 60


def _compare_amount(problems: list[Wire], name: str, local: str, external: str) -> None:
    left = number(local, "local." + name)
    right = number(external, "external." + name)
    if left != right:
        problems.append(
            {
                "field": name,
                "local": local,
                "external": external,
                "delta": wire(left - right),
            }
        )


def _compare_rows(
    problems: list[Wire],
    section: str,
    left: list[Wire],
    right: list[Wire],
    keys: tuple[str, ...],
) -> None:
    def index(items):
        result = {}
        for item in items:
            fields(item, keys, section)
            identity = tuple(label(item[key], key) for key in keys)
            value = semantic(item)
            if identity in result and value != result[identity]:
                problems.append(
                    {
                        "field": section,
                        "identity": list(identity),
                        "reason": "duplicate_conflict",
                    }
                )
            result[identity] = value
        return result

    local, external = index(left), index(right)
    for key in sorted(set(local) | set(external)):
        if local.get(key) != external.get(key):
            problems.append(
                {
                    "field": section,
                    "identity": list(key),
                    "local": local.get(key),
                    "external": external.get(key),
                }
            )


def _valuation(
    state: Wire, initial: Wire, marks: Wire, previous_peak: str | None
) -> Wire:
    """等值 USDT。逐仓抵押品不与现金混用，占用保证金不会重复扣除。"""
    positions = []
    used = maintenance = perpetual_pnl = unrealized = inventory = ZERO
    for product, unit, basis in (
        (SPOT, "btc", "spot_entry"),
        (PERP, "contracts", "perp_entry"),
    ):
        quantity = number(state[unit])
        if not quantity:
            continue
        fields(marks, (product,), "marks")
        mark = number(marks[product], "mark", positive=True)
        average = number(state[basis], basis, positive=True)
        multiplier = number(initial["multiplier"]) if product == PERP else ONE
        notional = quantity * multiplier * mark
        pnl = quantity * multiplier * (mark - average)
        unrealized += pnl
        if product == PERP:
            perpetual_pnl = pnl
            used = abs(notional) / initial["leverage"]
            maintenance = abs(notional) * number(initial["maintenance_rate"])
        else:
            inventory = notional
        positions.append(
            {
                "instrument_id": product,
                "quantity": wire(quantity),
                "mark_price": wire(mark),
                "entry_price": wire(average),
                "notional": wire(notional),
                "unrealized_pnl": wire(pnl),
                "margin_used": wire(used if product == PERP else ZERO),
            }
        )
    equity = (
        number(state["cash"]) + number(state["collateral"]) + inventory + perpetual_pnl
    )
    adjusted = equity - number(state["external_flow"])
    peak = max(
        number(previous_peak) if previous_peak is not None else adjusted, adjusted
    )
    require(peak > ZERO, "valuation.non_positive_peak")
    return {
        "equity": wire(equity),
        "available_balance": wire(number(state["collateral"]) + perpetual_pnl - used),
        "used_margin": wire(used),
        "maintenance_margin": wire(maintenance),
        "positions": positions,
        "unrealized_pnl": wire(unrealized),
        "realized_pnl": state["realized_pnl"],
        "peak_equity": wire(peak),
        "drawdown": wire(ONE - adjusted / peak),
    }


def _check_external(external: Wire, at: str, scope: Wire) -> None:
    fields(external, EXTERNAL_FIELDS, "external")
    check_scope(external, scope)
    require(time(external["as_of"]) == time(at), "cutoff.mismatch")
    label(external["version"], "external.version")
    require(
        external["complete"] is True and external["cursor"] is None, "incomplete_pages"
    )
    before, after = external["watermark_before"], external["watermark_after"]
    require(
        type(before) in (str, int) and str(before).strip() and before == after,
        "watermark.changed",
    )
    for key in ("orders", "fills", "funding", "protection", "transfers"):
        require(isinstance(external[key], list), "external." + key)
    for fill in external["fills"]:
        check_fill(fill)
        require(time(fill["available_at"]) <= time(at), "external.future_fill")
    for item in external["orders"]:
        if "status" in item:
            fact_fields(item, UPDATE_FIELDS, "OrderUpdate")
            require(
                time(item["event_time"])
                <= time(item["received_at"])
                <= time(item["available_at"])
                <= time(at),
                "external.future_order",
            )
    for bill in external["funding"]:
        fields(bill, BILL_FIELDS, "bill")
        require(time(bill["funding_time"]) <= time(at), "external.future_bill")
    for transfer in external["transfers"]:
        check_transfer(transfer)
        require(time(transfer["event_time"]) <= time(at), "external.future_transfer")


def _operational_checks(
    state: Wire, initial: Wire, external: Wire, at: str
) -> list[Wire]:
    problems = list(state["funding_differences"])
    for key in BALANCE_FIELDS:
        _compare_amount(problems, key, state[key], external[key])
    if any(number(state[k]) < ZERO for k in ("cash", "btc", "collateral")):
        problems.append({"field": "balances", "reason": "negative_balance"})
    for key, rows, identity in (
        ("orders", state["orders"] + initial["pending"], ("order_id",)),
        ("fills", state["fills"], ("instrument_id", "order_id", "fill_id")),
        ("funding", state["funding_bills"], ("instrument_id", "bill_id")),
        ("transfers", state["transfers"], ("transfer_id",)),
        ("protection", state["protection"], ("order_id",)),
    ):
        _compare_rows(problems, key, rows, external[key], identity)
    for reason in protection_problems(state["protection"], state):
        problems.append({"field": "protection", "reason": reason})
    fill_totals: dict[str, Decimal] = defaultdict(Decimal)
    for item in state["fills"]:
        require(time(item["available_at"]) <= time(at), "local.future_fill")
        fill_totals[item["order_id"]] += number(item["quantity"])
    for item in state["orders"]:
        require(time(item["available_at"]) <= time(at), "local.future_order")
        _compare_amount(
            problems,
            "cumulative." + item["order_id"],
            wire(fill_totals[item["order_id"]]),
            item["filled_quantity"],
        )
    for item in state["open_orders"]:
        require(item.get("status") != "unknown", "unknown_order")
    return problems


class Reconciler:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self.store = ledger.store
        self.db = ledger.db

    def _losses(self, at: str, account: Wire) -> None:
        """只采纳已核对权益，扣除外部资金后记录日内及近 24 小时已观察到的最大回落。"""
        now = time(at)
        adjusted = number(account["equity"]) - number(
            self.ledger.balances["external_flow"]
        )
        window = self.store.get("equity_window", [])
        point = [at, wire(adjusted)]
        if not window or window[-1] != point:
            window.append(point)

        def loss_from(start):
            start_index = next(
                (i for i, row in enumerate(window) if time(row[0]) >= start),
                len(window) - 1,
            )
            # 跨日/跨窗时保留前一笔合格观测，让时段交界处的损失留在预算内。
            return wire(
                max(number(row[1]) for row in window[max(0, start_index - 1) :])
                - adjusted
            )

        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = now - timedelta(hours=24)
        while len(window) > 1 and time(window[1][0]) < start:
            window.pop(0)
        losses = {"daily_loss": loss_from(day), "rolling_loss": loss_from(start)}
        self.store.set("equity_window", window)
        self.store.set("losses", losses)
        self.store.record(
            "observed_losses", at, {"net_equity": wire(adjusted), **losses}
        )

    def _verify(self, at: str, external: Wire) -> tuple[Wire, list[Wire]]:
        _check_external(external, at, self.store.scope)
        require(not self.store.get("ambiguous"), "funding.ambiguous_order")
        state = self.ledger.snapshot()
        initial = self.ledger.initial
        last = self.store.get("last_fact")
        if last:
            require(time(last["event_at"]) <= time(at), "local.future_fact")
        prior = self.db.execute(
            "SELECT at FROM reconciliations ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if prior:
            require(time(prior["at"]) <= time(at), "reconciliation.out_of_order")
        for fact in self.ledger.fact_rows("funding"):
            require(
                time(fact["content"]["event"]["available_at"]) <= time(at),
                "local.future_funding",
            )
        problems = _operational_checks(state, initial, external, at)
        valuation = _valuation(
            state, initial, external["marks"], self.store.get("peak")
        )
        for key in MARGIN_FIELDS:
            _compare_amount(problems, key, valuation[key], external[key])
        # 对账也要验证物化投影与不可变逐笔来源，避免余额碰巧相同掩盖漏记。
        rebuilt, entries = self.ledger._rebuild()
        if rebuilt != self.ledger.balances:
            problems.append({"field": "balances", "reason": "projection_mismatch"})
        rebuilt_rows = [row for _, group in entries for row in group]
        if rebuilt_rows != state["entries"]:
            problems.append({"field": "entries", "reason": "projection_mismatch"})
        account = {
            **header(at, "ledger-5.0", valid_until=later(at, ACCOUNT_VALID_SECONDS)),
            **valuation,
            "account_id": self.store.scope["account_id"],
            "open_orders": state["open_orders"],
            "reconciled_at": at,
            "reconciliation_status": "mismatch" if problems else "matched",
        }
        account["source_versions"].update(
            {
                "external": external["version"],
                "evidence": digest(external),
                "ledger": digest(state["entries"]),
                "protection": digest(state["protection"]),
            }
        )
        return account, problems

    def reconcile(self, as_of: str, external_snapshot: Wire) -> Wire:
        time(as_of)
        external = {}
        with self.store.transaction():
            try:
                external = ordered_copy(external_snapshot)
                account, problems = self._verify(as_of, external)
                status = account["reconciliation_status"]
            except Rejection as error:
                account = None
                status = (
                    "mismatch"
                    if str(error)
                    in (
                        "account_id.mismatch",
                        "environment.mismatch",
                        "run_id.mismatch",
                    )
                    else "pending"
                )
                problems = [{"field": str(error)}]
            result = {
                "account": account,
                "status": status,
                "differences": problems,
                "reconciliation_id": "R-" + digest([external, problems, as_of])[:24],
            }
            self.db.execute(
                "INSERT INTO reconciliations(at,external,result) VALUES (?,?,?)",
                (as_of, encode(external), encode(result)),
            )
            self.store.record("reconciliation", as_of, result)
            if status == "matched":
                self._losses(as_of, account)
                self.store.set("peak", account["peak_equity"])
                self.store.set("account", account)
            else:
                self.store.invalidate_account()
                if status == "mismatch":
                    self.store.freeze(
                        "reconciliation.mismatch", as_of, result["reconciliation_id"]
                    )
            resumed = confirm_checkpoint(self.ledger, result, as_of)
        self.store.pending_checkpoint = None
        if resumed:
            self.store.restart = False
        self.store.session_reconciled = status == "matched"
        return result
