"""F10。分别从生产端与消费端提取记录。没有进入下一模块时保留未观察结论。"""

from __future__ import annotations

from ._evidence import EXPORT_KEYS, amount, canonical, digest, identity, public

OBJECTS = {
    "MarketSnapshot": "market",
    "FeatureSnapshot": "features",
    "InstrumentSpec": "spec",
    "FeeSchedule": "fee",
    "RiskSnapshot": "risk",
    "StrategySignal": "signal",
    "ForecastBundle": "forecast",
    "AccountSnapshot": "account",
}


def _difference(left, right):
    if canonical(left) == canonical(right):
        return None
    if isinstance(left, dict) and isinstance(right, dict):
        keys = sorted(set(left) | set(right))
        return {
            "field": next(
                (
                    k if k in EXPORT_KEYS else "unlisted_field"
                    for k in keys
                    if k not in left
                    or k not in right
                    or canonical(left[k]) != canonical(right[k])
                ),
                None,
            )
        }
    if isinstance(left, list) and isinstance(right, list):
        index = next(
            (
                i
                for i, (x, y) in enumerate(zip(left, right))
                if canonical(x) != canonical(y)
            ),
            min(len(left), len(right)),
        )
        return {
            "index": index,
            "producer_count": len(left),
            "consumer_count": len(right),
        }
    return {"value_mismatch": True}


def handoffs(records: dict, model: dict) -> list:
    scope = identity(records["summary"])
    events = records["events"]
    trace = records["audit"]
    venue = records["venue"]
    links = []

    def link(
        source,
        target,
        name,
        left,
        right,
        producer_ref,
        consumer_ref,
        *,
        decision=None,
        cutoff=None,
        details=None,
    ):
        observed = left is not None and right is not None
        delta = _difference(left, right) if observed else None
        status = (
            ("different" if delta else "consistent") if observed else "not_observed"
        )

        def endpoint(value, ref):
            return {
                "reference": ref,
                "fingerprint": digest(value) if value is not None else None,
                "value": public(value),
            }

        links.append(
            {
                **scope,
                "producer": source,
                "consumer": target,
                "object": name,
                "schema_version": "1.0",
                "decision_id": decision,
                "cutoff": cutoff,
                "details": public(details or {}),
                "producer_record": endpoint(left, producer_ref),
                "consumer_record": endpoint(right, consumer_ref),
                "difference": delta,
                "status": status,
                "method": "offline_observation",
                "action": "限制新增并核验"
                if delta
                else "未进入该流程"
                if not observed
                else "仅记录一致性，待独立复验",
            }
        )

    for row in records["rounds"]:
        did = row["decision_id"]
        inputs = row["inputs"]
        plan = row["plan"] or {}
        snapshot = plan.get("snapshot") or {}
        review = row["review"]
        refs = {item["kind"]: item for item in snapshot.get("inputs", [])}
        context = {"decision": did, "cutoff": inputs["cutoff"]}

        def event(kind):
            return next(
                (
                    e["body"]
                    for e in events
                    if e["decision_id"] == did and e["kind"] == kind
                ),
                {},
            )

        market = event("market")
        delivered = market["manifest"]
        link(
            "M01",
            "M02",
            "raw_ids",
            event("source")["raw_ids"],
            delivered["raw_ids"],
            "events.source",
            "events.market.manifest",
            details={"instrument_id": delivered["instrument_id"]},
            **context,
        )
        for kind, key in OBJECTS.items():
            origin = (
                "M07"
                if key == "account"
                else "M03"
                if key in ("signal", "forecast")
                else "M02"
            )
            event_name = {"M02": "market", "M03": "signal", "M07": "reconciliation"}[
                origin
            ]
            actual = event(event_name).get(key)
            read = refs.get(kind)
            expected = None
            if actual is not None:
                expected = {
                    "available_at": actual["available_at"],
                    "content_hash": digest(actual),
                }
            measured = (
                {k: read[k] for k in ("available_at", "content_hash")} if read else None
            )
            details = {
                k: actual[k]
                for k in (
                    "instrument_id",
                    "instrument_ids",
                    "valid_until",
                    "direction",
                    "price_limit",
                    "horizon",
                    "holding_horizon",
                    "settlement_asset",
                    "fee_asset",
                    "contract_multiplier",
                    "tick_size",
                    "lot_size",
                    "return_definition",
                )
                if actual and k in actual
            }
            details["revision_seq"] = delivered["revision_seq"]
            link(
                origin,
                "M04",
                kind,
                expected,
                measured,
                "events." + event_name + "." + key,
                "rounds.plan.snapshot.inputs",
                details=details,
                **context,
            )
        signal = event("signal").get("signal") or {}
        manifest = event("market")["manifest"]
        features = event("market").get("features")
        # 合成观点没有模型特征消费记录时，不把同时出现的两个对象当成已消费。
        link(
            "M02",
            "M03",
            "FeatureSnapshot",
            digest(features) if features else None,
            (signal.get("source_versions") or {}).get("features"),
            "events.market.features",
            "events.signal.source_versions",
            **context,
        )
        link(
            "M03",
            "M08",
            "StrategySignal",
            digest(signal) if signal else None,
            manifest["versions"].get("signal"),
            "events.signal",
            "rounds.inputs.manifest.versions",
            **context,
        )
        decision_log = next(
            (
                a["payload"]
                for a in trace
                if a["kind"] == "risk_decision"
                and a["payload"]["decision"]["decision_id"] == did
            ),
            {},
        )
        link(
            "M04",
            "M05",
            "TargetPortfolio+OrderIntent",
            digest(plan) if plan else None,
            decision_log.get("plan_hash"),
            "events.plan",
            "audit.risk_decision.plan_hash",
            details={"intents": plan.get("intents", [])},
            **context,
        )
        for intent in plan.get("intents", []):
            client = intent["client_order_id"]
            actual = next(
                (
                    a["payload"]
                    for a in trace
                    if a["kind"] == "registered"
                    and a["payload"]["client_order_id"] == client
                ),
                {},
            )
            approved = (
                {
                    "risk_decision_id": review["risk_decision_id"],
                    "order_intent_id": intent["order_intent_id"],
                }
                if review and intent["order_intent_id"] in review["order_intent_ids"]
                else None
            )
            consumed = (
                {
                    "risk_decision_id": actual["approval"],
                    "order_intent_id": actual["intent"]["order_intent_id"],
                }
                if actual
                else None
            )
            link(
                "M05",
                "M06",
                "RiskDecision",
                approved,
                consumed,
                "events.review",
                "audit.registered",
                details=intent,
                **context,
            )
            sent = next(
                (
                    a["payload"]
                    for a in trace
                    if a["kind"] == "possibly_sent"
                    and a["payload"]["client_order_id"] == client
                ),
                {},
            )
            order = venue["orders"].get(client, {})
            link(
                "M06",
                "M08",
                "OrderIntent",
                sent.get("request_hash"),
                order.get("request_fingerprint"),
                "audit.possibly_sent",
                "venue.orders",
                details=order.get("intent"),
                **context,
            )
    state = records["state"]
    actual = records["external"]
    for fill in state["fills"]:

        def same(row):
            return all(
                row[key] == fill[key]
                for key in ("instrument_id", "order_id", "fill_id")
            )

        delivered = next(
            (
                r
                for e in events
                if e["kind"] == "report"
                for r in e["body"]["fills"]
                if same(r)
            ),
            None,
        )
        if not delivered:
            delivered = next(
                (
                    e["body"]["fill"]
                    for e in events
                    if e["kind"] == "protection_fill" and same(e["body"]["fill"])
                ),
                None,
            )
        entry = next(
            (
                r
                for r in records["ledger"]
                if r["source_id"] == fill["fill_id"] and r["event_type"] == "fill"
            ),
            {},
        )
        link(
            "M06",
            "M07",
            "FillEvent",
            delivered,
            fill,
            "events.report / protection_fill",
            "state.fills",
            decision=entry.get("decision_id"),
            details=entry,
        )
    for key, local in (
        ("orders", "orders"),
        ("fills", "fills"),
        ("funding", "funding_bills"),
        ("protection", "protection"),
        ("transfers", "transfers"),
    ):
        link(
            "M08",
            "M07",
            key,
            actual[key],
            state[local],
            "external." + key,
            "state." + local,
        )
        if key == "fills":
            link(
                "M08",
                "M08",
                "query_delivery",
                venue["original_account"][key],
                actual[key],
                "venue.original_account",
                "external.fills",
            )

    def value(x):
        return format(amount(x).normalize(), "f")

    for product in ("cash", "collateral", "contracts", "btc"):
        link(
            "M08",
            "M07",
            product,
            value(actual[product]),
            value(state[product]),
            "external." + product,
            "state." + product,
        )
    link(
        "M08",
        "M09",
        "events",
        records["integrity"]["last_event_hash"],
        model["events"][-1]["fingerprint"],
        "integrity.last_event_hash",
        "monitor.events",
    )
    return links
