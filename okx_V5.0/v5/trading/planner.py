"""M04 先冻结输入，再计算目标，最后在事务内分配不可复用的意图和客户号。"""

from __future__ import annotations

import json
from decimal import Decimal
from math import sqrt

from .common import (
    SPOT,
    VERSION,
    ZERO,
    Rejection,
    Wire,
    digest,
    encode,
    floor_lot,
    header,
    iso,
    label,
    later,
    number,
    ordered_copy,
    require,
    side_sign,
    time,
    wire,
)
from .ledger import Ledger
from .research import robust_kelly
from .sizing import exposure, held, occupied, price, size_opening, step_quantity
from .validation import validate_inputs, validate_intent


def _snapshot(decision_id: str, data: Wire) -> Wire:
    """引用在独立索引中可反查的原件；缺失对象不伪造指纹或时间。"""
    inputs = []
    instruments = data["instruments"]
    at = data["decision_at"]
    as_of = data["as_of"]

    def include(kind: str, obj: Wire, version_field: str | None = None):
        if not isinstance(obj, dict) or not obj or not obj.get("available_at"):
            return
        key = digest(obj)
        version = obj.get(version_field) if version_field else None
        inputs.append(
            {
                "kind": kind,
                "snapshot_id": kind + "-" + key[:24],
                "version": version or key,
                "available_at": obj["available_at"],
                "content_hash": key,
            }
        )

    for group, kind, version in (
        ("markets", "MarketSnapshot", None),
        ("features", "FeatureSnapshot", "feature_version"),
        ("specs", "InstrumentSpec", "spec_version"),
        ("fees", "FeeSchedule", "schedule_version"),
        ("signals", "StrategySignal", "strategy_version"),
    ):
        if isinstance(data[group], dict):
            for instrument in instruments:
                include(kind, data[group].get(instrument), version)
    include("ForecastBundle", data["forecast"], "forecast_version")
    include("RiskSnapshot", data["risk"], "risk_version")
    include("AccountSnapshot", data["account"])
    versions = {
        s.get("strategy_version")
        for s in (data["signals"] or {}).values()
        if isinstance(s, dict)
    }
    strategy = next(iter(versions)) if len(versions) == 1 else None
    return {
        **header(at, "pme-5.0", as_of=as_of),
        "decision_id": decision_id,
        "decision_at": at,
        "inputs": inputs,
        "strategy_version": strategy or "unavailable",
        "pme_version": VERSION,
        "risk_version": (data["risk"] or {}).get("risk_version", "unavailable"),
        "config_hash": digest(data["limits"]),
        "target_portfolio_id": "T-" + digest([decision_id, data])[:24],
    }


def _trade(item: Wire, product: str) -> Wire:
    return item["signals"][product]["trade_plan"][product]


def _asset_reference(data: Wire, index: int) -> Wire:
    variance = data["risk"]["covariance"][index][index]
    if data["forecast"] is None or not variance:
        return {"full_kelly_weight": None, "fractional_kelly_weight": None}
    bundle = data["forecast"]
    result = robust_kelly(
        bundle["expected_return"][index], bundle["expected_return_se"][index], variance
    )
    return {
        key: result[key] for key in ("full_kelly_weight", "fractional_kelly_weight")
    }


def _statistics(data: Wire, targets: list[Wire]) -> Wire:
    weights = [leg["final_weight"] for leg in targets]
    size = len(weights)
    covariance = data["risk"]["covariance"]
    variance = sum(
        weights[i] * weights[j] * covariance[i][j]
        for i in range(size)
        for j in range(size)
    )
    growth = None
    if data["forecast"]:
        growth = (
            sum(
                w * r
                for w, r in zip(
                    weights, data["forecast"]["expected_return"], strict=True
                )
            )
            - variance / 2
        )
    # 尾部统计按给定组合口径保存。没有逐情景收益分布时不从单一波动率编造目标 ES。
    return {
        "expected_growth": growth,
        "forecast_volatility": sqrt(max(variance, 0)),
        "expected_es": None,
    }


def _outcome(
    snapshot: Wire,
    status: str,
    reasons: list[str],
    *,
    intents=None,
    target=None,
    calculations=None,
) -> Wire:
    return {
        "snapshot": snapshot,
        "status": status,
        "reasons": reasons,
        "intents": intents or [],
        "target": target,
        "calculations": calculations or {},
    }


def _expires(data: Wire, *, degraded: bool) -> str:
    until = [later(data["decision_at"], data["limits"]["intent_ttl_seconds"])]
    objects = [data["account"], data["forecast"]]
    if not degraded:
        objects.append(data["risk"])
    for key in ("markets", "signals", "specs", "fees", "features"):
        objects.extend((data[key] or {}).values())
    for obj in objects:
        if obj and obj.get("valid_until"):
            until.append(obj["valid_until"])
        if obj and obj.get("effective_to"):
            until.append(obj["effective_to"])
    return min(until, key=time)


class Planner:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self.store = ledger.store
        self.db = ledger.db

    def plan_round(
        self,
        decision_id: str,
        decision_at: str,
        data: Wire,
        account: Wire,
        *,
        demand: str,
        limits: Wire,
    ) -> Wire:
        product = data["market"]["instrument_id"]
        return self.plan(
            decision_id,
            decision_at,
            as_of=data["cutoff"],
            account=account,
            signals={product: data.get("signal")},
            markets={product: data["market"]},
            specs={product: data.get("spec")},
            fees={product: data.get("fee")},
            risk=data.get("risk"),
            forecast=data.get("forecast"),
            demand={product: demand},
            limits=limits,
            features={product: data.get("features")},
            status=data["status"],
            manifest=data.get("manifest"),
            source_reasons=data.get("reasons", []),
        )

    def plan(
        self,
        decision_id: str,
        decision_at: str,
        *,
        as_of: str,
        account: Wire,
        signals: Wire,
        risk: Wire,
        markets: Wire,
        specs: Wire,
        fees: Wire,
        limits: Wire,
        demand: Wire,
        forecast: Wire | None = None,
        features: Wire | None = None,
        status: str = "TARGET",
        manifest: Wire | None = None,
        source_reasons: list[str] | None = None,
    ) -> Wire:
        label(decision_id, "decision_id")
        hour = iso(time(decision_at).replace(minute=0, second=0, microsecond=0))
        require(time(as_of) <= time(decision_at), "decision.cutoff")
        data = ordered_copy(
            {
                "instruments": list(markets),
                "decision_at": decision_at,
                "as_of": as_of,
                "account": account,
                "signals": signals,
                "risk": risk,
                "markets": markets,
                "specs": specs,
                "fees": fees,
                "limits": limits,
                "demand": demand,
                "forecast": forecast,
                "features": features,
                "status": status,
                "manifest": manifest,
                "source_reasons": source_reasons or [],
            }
        )
        # 按小时唯一。不同编号重复触发同一个时段，读取已保存的首个结果，不补发。
        with self.store.transaction():
            prior = self.db.execute(
                "SELECT * FROM decisions WHERE decision_id=? OR hour=?",
                (decision_id, hour),
            ).fetchall()
            if prior:
                existing = prior[0]
                if (
                    len(prior) != 1
                    or existing["hour"] != hour
                    or (
                        existing["decision_id"] == decision_id
                        and existing["fingerprint"] != digest(data)
                    )
                ):
                    self.store.record(
                        "decision_conflict",
                        decision_at,
                        {"decision_id": decision_id, "incoming_hash": digest(data)},
                    )
                    return _outcome(
                        json.loads(existing["snapshot"]),
                        "BLOCKED",
                        ["decision.conflict"],
                    )
                if existing["result"]:
                    return json.loads(existing["result"])
                decision_id = existing["decision_id"]
                snapshot = json.loads(existing["snapshot"])
                data = json.loads(existing["inputs"])
            else:
                snapshot = _snapshot(decision_id, data)
                self.db.execute(
                    "INSERT INTO decisions VALUES (?,?,?,?,?,NULL)",
                    (decision_id, hour, digest(data), encode(data), encode(snapshot)),
                )
                self.store.record("decision_snapshot", decision_at, snapshot)

        with self.store.transaction():
            row = self.db.execute(
                "SELECT result FROM decisions WHERE decision_id=?", (decision_id,)
            ).fetchone()
            if row[0]:
                return json.loads(row[0])
            try:
                result = self._calculate(snapshot, data)
            except Rejection as exc:
                result = _outcome(snapshot, "BLOCKED", [str(exc)])
            self.db.execute(
                "UPDATE decisions SET result=? WHERE decision_id=?",
                (encode(result), decision_id),
            )
            self.store.record("plan", decision_at, result)
            return result

    def _calculate(self, snapshot: Wire, data: Wire) -> Wire:
        status = data["status"]
        if status in ("NO_NEW_DECISION", "HOLD"):
            return _outcome(snapshot, status, [status, *data["source_reasons"]])
        require(status == "TARGET", "signal.status")
        if not data["signals"] or any(
            signal is None for signal in data["signals"].values()
        ):
            return _outcome(snapshot, "NO_NEW_DECISION", ["missing_signal"])
        account, limits = data["account"], data["limits"]
        at = data["decision_at"]
        require(
            self.store.get("account") is not None
            and account == self.store.get("account"),
            "AccountSnapshot.not_current",
        )
        require(snapshot["strategy_version"] != "unavailable", "strategy.inconsistent")
        degraded = validate_inputs(data, at, self.ledger.initial, allow_expired=True)
        if data["manifest"] is not None:
            self._verify_manifest(data)
        valid_until = _expires(data, degraded=degraded)
        require(time(at) < time(valid_until), "target.expired")
        protection = self.store.get("protection")
        used = occupied(data, protection)
        initial_usage = sum(used.values(), ZERO)
        cash = number(self.ledger.balances["cash"])
        margin = number(account["available_balance"])
        for pending in account["open_orders"]:
            if pending["reduce_only"]:
                continue
            instrument = pending["instrument_id"]
            blocked_value = (
                number(pending["quantity"])
                * number(pending["price_limit"])
                * number(data["specs"][instrument]["contract_multiplier"])
            )
            charge = max(
                number(data["fees"][instrument][key])
                for key in ("maker_rate", "taker_rate")
            )
            if instrument == SPOT:
                cash -= blocked_value * (1 + charge)
            else:
                margin -= blocked_value * (
                    Decimal(1) / limits["leverage_setting"] + charge
                )

        targets = []
        drafts = []
        calculations = {}
        reasons = []
        quantities = {}
        blocked = False
        for index, instrument in enumerate(data["instruments"]):
            trades, desired = (
                _trade(data, instrument),
                number(data["demand"][instrument]),
            )
            spec = data["specs"][instrument]
            current = held(account, instrument)
            pending = [
                o for o in account["open_orders"] if o["instrument_id"] == instrument
            ]
            remaining = sum(
                (side_sign(o["side"]) * number(o["quantity"]) for o in pending), ZERO
            )
            gap, reducing, constraints = step_quantity(
                instrument, desired, data, pending
            )
            amount = ZERO
            reference_price = price(data, instrument)
            contract = number(spec["contract_multiplier"])
            entry = reference_price
            if gap != ZERO and reducing:
                entry = number(
                    data["markets"][instrument]["ask_price" if gap > 0 else "bid_price"]
                )
                amount = floor_lot(
                    min(
                        abs(gap),
                        number(spec["max_qty"]),
                        number(limits["depth"][instrument]),
                    ),
                    number(spec["lot_size"]),
                )
                if amount < number(
                    spec["min_qty"]
                ) or amount * entry * contract < number(spec["min_notional"]):
                    amount = ZERO
                    constraints.append("uncloseable_dust")
                    blocked = True
                if degraded:
                    constraints.append("expired_risk_reduce_only")
            elif gap != ZERO:
                require(not degraded, "RiskSnapshot.expired")
                require(not self.store.locks(), "persistent_freeze")
                require(
                    limits["risk_state"] not in ("HALT", "DELEVERAGING"),
                    "state.no_new_risk",
                )
                entry = number(trades["entry_price"])
                stop = number(trades["stop_price"])
                require(stop % number(spec["tick_size"]) == ZERO, "stop_price.tick")
                result = size_opening(
                    data,
                    instrument,
                    gap,
                    losses=self.store.get("losses"),
                    initial_usage=initial_usage,
                    used=used,
                    cash=cash,
                    margin=margin,
                    limits=limits,
                    entry=entry,
                    stop=stop,
                )
                calculations[instrument] = result
                amount = number(result["amount"])
                constraints.extend(result["constraints"])
                used[instrument] += amount * number(result["unit_loss"])
                if not amount:
                    blocked = True
            elif not remaining:
                constraints.append("hold_existing_protection" if current else "flat")
            signed = amount if gap > ZERO else -amount
            final = current + remaining + signed
            quantities[instrument] = final
            target_notional = final * reference_price * contract
            calculations.setdefault(instrument, {})
            calculations[instrument].update(
                {
                    "requested": wire(desired),
                    "held": wire(current),
                    "pending": wire(remaining),
                    "needed": wire(gap),
                    "proposed": wire(signed),
                }
            )
            references = (
                _asset_reference(data, index)
                if not degraded
                else {"full_kelly_weight": None, "fractional_kelly_weight": None}
            )
            targets.append(
                {
                    "instrument_id": instrument,
                    "current_notional": wire(current * reference_price * contract),
                    "target_notional": wire(target_notional),
                    "target_quantity": wire(final),
                    **references,
                    "final_weight": float(target_notional / number(account["equity"])),
                    "binding_constraints": constraints,
                    "approved": False,
                }
            )
            reasons.extend(constraints)
            if amount:
                drafts.append(
                    self._intent(
                        snapshot, data, instrument, signed, entry, reducing, valid_until
                    )
                )

        gross, net = exposure(quantities, data)
        calculations["gross"] = wire(gross)
        calculations["net"] = wire(net)
        if gross > number(limits["gross_limit"]) or abs(net) > number(
            limits["net_limit"]
        ):
            reasons.append("target.exposure_limit")
            # 单腿退出仍交 M05 独立核算，不把“只减仓”当成安全证明。
            if not drafts or not all(draft["reduce_only"] for draft in drafts):
                blocked = True
        stats = (
            _statistics(data, targets)
            if not degraded
            else {
                "expected_growth": None,
                "forecast_volatility": None,
                "expected_es": None,
            }
        )
        target = {
            **header(at, "pme-5.0", as_of=data["as_of"], valid_until=valid_until),
            "decision_id": snapshot["decision_id"],
            "decision_at": at,
            "targets": targets,
            **stats,
            "risk_state": limits["risk_state"],
            "pme_version": VERSION,
            "config_version": limits["config_version"],
            "input_snapshot_ids": [item["snapshot_id"] for item in snapshot["inputs"]],
        }
        if blocked:
            return _outcome(
                snapshot, "BLOCKED", reasons, target=target, calculations=calculations
            )
        intents = []
        for draft in drafts:
            identifier = self.store.reserve(draft["order_intent_id"], draft)
            intents.append({**draft, "client_order_id": identifier})
        return _outcome(
            snapshot,
            "PLANNED" if intents else "HOLD",
            reasons,
            intents=intents,
            target=target,
            calculations=calculations,
        )

    @staticmethod
    def _verify_manifest(data: Wire):
        versions = data["manifest"].get("versions", {})
        instrument = data["instruments"][0]
        for kind, key in (
            ("spec", "specs"),
            ("fee", "fees"),
            ("market", "markets"),
            ("signal", "signals"),
            ("features", "features"),
        ):
            require(
                versions.get(kind) == digest(data[key][instrument]), f"manifest.{kind}"
            )
        for key in ("risk", "forecast"):
            require(versions.get(key) == digest(data[key]), f"manifest.{key}")

    def _intent(
        self,
        snapshot: Wire,
        data: Wire,
        product: str,
        signed: Decimal,
        entry: Decimal,
        reducing: bool,
        valid_until: str,
    ) -> Wire:
        at, decision_id = data["decision_at"], snapshot["decision_id"]
        result = {
            **header(at, "pme-5.0", as_of=data["as_of"], valid_until=valid_until),
            "order_intent_id": "I-"
            + digest([decision_id, product, reducing, snapshot["target_portfolio_id"]])[
                :24
            ],
            "decision_id": decision_id,
            "instrument_id": product,
            "side": "buy" if signed > 0 else "sell",
            "quantity": wire(abs(signed)),
            "reduce_only": reducing,
            "time_in_force": "gtc",
            "price_limit": wire(entry),
            "max_slippage_bps": data["limits"]["max_slippage_bps"],
            "created_at": at,
        }
        validate_intent(result, product, data, at)
        return result
