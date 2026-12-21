"""R3 §9.2 的旧版映射证据。适配结果不能直接充当 M05 的审批。"""

from __future__ import annotations

from .common import (
    PERP,
    SPOT,
    STATES,
    Rejection,
    Wire,
    digest,
    fields,
    header,
    label,
    number,
    ordered_copy,
    require,
    side_sign,
    time,
    validate_header,
)
from .storage import Store

OLD_PERP = "BTCUSDT-PERP"
OLD_PRODUCTS = {SPOT: SPOT, OLD_PERP: PERP}
STATE_ACTIONS = {
    "NORMAL": ["open_if_approved", "reduce_if_approved"],
    "CAUTION": ["open_with_reduced_budget", "reduce_if_approved"],
    "DELEVERAGING": ["cancel_opening", "reduce_by_plan"],
    "HALT": ["cancel_opening", "safe_reduction_only"],
    "RECOVERY": ["reconcile_before_orders", "limited_observation_if_approved"],
}
EXITS = {
    "NORMAL": "按触发条件转入更严格状态",
    "CAUTION": "原因消除且批准观察通过",
    "DELEVERAGING": "先转入恢复核验",
    "HALT": "修复后先转入恢复核验",
    "RECOVERY": "逐项匹配、当次批准及观察通过",
}


def map_mode(
    mode: str, *, requested: str | None = None, origin: str = "pme.v1"
) -> Wire:
    require(origin in ("pme.v1", "1.0"), "legacy.origin")
    if origin == "1.0":
        require(mode in STATES, "legacy.mode")
    else:
        require(mode in ("NORMAL", "REDUCE_ONLY", "HALT", "RECOVERY"), "legacy.mode")
    representable = mode in STATES
    allowed = STATE_ACTIONS[mode][:] if representable else ["safe_reduction_only"]
    exit_rule = (
        EXITS[mode] if representable else "旧版独立复核，不能推断已授权主动降杠杆"
    )
    valid = representable and requested in (None, mode)
    return {
        "origin": origin,
        "original": mode,
        "requested": requested,
        "risk_state": mode if valid else None,
        "allowed": allowed,
        "exit_rule": exit_rule,
        "compatible": valid,
        "reasons": [] if valid else ["legacy.cannot_expand_permissions"],
    }


def map_risk(old: Wire, *, evidence: Wire) -> Wire:
    """旧 scalar 协方差不能凭运行频率猜期限；必须有同版本显式样本与估计配置。"""
    fields(
        old,
        (
            "snapshot_id",
            "risk_version",
            "available_at",
            "expires_at",
            "volatility",
            "covariance",
        ),
        "legacy.risk",
    )
    fields(
        evidence,
        (
            "risk_version",
            "instrument_ids",
            "horizon",
            "estimator",
            "sample_version",
            "estimation_window",
            "effective_sample_size",
            "missing_ratio",
            "es_alpha",
            "expected_shortfall",
            "shrinkage_params",
            "estimator_config_version",
            "as_of",
        ),
        "legacy.evidence",
    )
    require(
        evidence["risk_version"] == old["risk_version"] and evidence["horizon"] == "1h",
        "legacy.risk.horizon_or_version",
    )
    require(
        evidence["instrument_ids"] in ([PERP], [SPOT]), "legacy.risk.instrument_order"
    )
    label(evidence["sample_version"], "sample_version")
    label(evidence["estimator_config_version"], "estimator_config_version")
    data = {
        **header(
            old["available_at"],
            "pme.v1-adapter",
            as_of=evidence["as_of"],
            valid_until=old["expires_at"],
        ),
        "volatility": [
            float(number(old["volatility"], "legacy.volatility", nonnegative=True))
        ],
        "covariance": [
            [float(number(old["covariance"], "legacy.covariance", nonnegative=True))]
        ],
        **{
            key: evidence[key]
            for key in (
                "horizon",
                "instrument_ids",
                "estimator",
                "risk_version",
                "estimation_window",
                "effective_sample_size",
                "missing_ratio",
                "es_alpha",
                "expected_shortfall",
                "shrinkage_params",
            )
        },
    }
    data["source_versions"].update(
        {"evidence": digest(evidence), "legacy": digest(old)}
    )
    from .validation import risk_check

    risk_check(
        data,
        evidence["instrument_ids"],
        old["available_at"],
        old["available_at"],
        {"rule_horizon": "1h", "min_effective_samples": 2, "max_missing_ratio": "0.1"},
    )
    return data


def diagnose_legacy_approvals(intents: list[Wire], decisions: list[Wire]) -> Wire:
    """逐笔 ALLOW 仅作为历史记录。返回拒绝原因与重新审批要求，永远不签发通行证。"""
    reasons = []
    actions = {}
    for old in decisions:
        fields(old, ("order_intent_id", "verdict"), "legacy.decision")
        identity, verdict = old["order_intent_id"], old["verdict"]
        require(verdict in ("allow", "reject", "halt", "reduce_only"), "legacy.action")
        if identity in actions:
            reasons.append("legacy.duplicate")
        actions[identity] = verdict
    for item in intents:
        identity = item["order_intent_id"]
        verdict = actions.get(identity)
        if verdict not in ("allow", "reduce_only"):
            reasons.append("legacy.missing_or_denied." + identity)
        elif verdict == "reduce_only" and item.get("reduce_only") is not True:
            reasons.append("legacy.reduce_flag." + identity)
    if len(intents) != len(actions):
        reasons.append("legacy.batch_membership")
    reasons.append("legacy.batch_review_required")
    return {"can_submit": False, "reasons": reasons, "original_actions": actions}


def diagnose_account(old: Wire, account: Wire) -> Wire:
    """逐项比较 M07 独立快照。旧 reconciled 布尔值不能代替完整、同日的证据。"""
    fields(
        old,
        ("snapshot_id", "available_at", "reconciled", "positions", "equity"),
        "legacy.account",
    )
    validate_header(account, "AccountSnapshot", dynamic=True)
    require(
        account.get("reconciliation_status") == "matched" and old["reconciled"] is True,
        "legacy.account.not_matched",
    )
    require(
        time(account.get("reconciled_at")) == time(old["available_at"]),
        "legacy.account.cutoff",
    )
    positions = {}
    for row in old["positions"]:
        require(row["product"] in OLD_PRODUCTS, "legacy.account.product")
        product = OLD_PRODUCTS[row["product"]]
        require(product not in positions, "legacy.account.duplicate")
        positions[product] = number(row["quantity"])
    new = {p["instrument_id"]: number(p["quantity"]) for p in account["positions"]}
    require(
        positions == new and number(old["equity"]) == number(account["equity"]),
        "legacy.account.difference",
    )
    return {
        "legacy_id": old["snapshot_id"],
        "reference": digest(account),
        "matched_fields": ["equity", "positions"],
        "execution_authorized": False,
    }


def reserve_legacy_intent(
    store: Store, old: Wire, *, time_in_force: str, max_slippage_bps: str
) -> Wire:
    """将旧客户号缺口和原始指纹一起保存，重启仍可取回。"""
    old = ordered_copy(old)
    fields(
        old,
        (
            "decision_id",
            "order_intent_id",
            "product",
            "side",
            "quantity",
            "limit_price",
            "reduce_only",
            "created_at",
            "expires_at",
        ),
        "legacy.intent",
    )
    require(
        old["product"] in OLD_PRODUCTS and time_in_force in ("gtc", "ioc", "fok"),
        "legacy.intent.product",
    )
    side_sign(old["side"])
    number(old["quantity"], "legacy.quantity", positive=True)
    number(old["limit_price"], "legacy.limit_price", positive=True)
    number(max_slippage_bps, "legacy.max_slippage_bps", nonnegative=True)
    require(type(old["reduce_only"]) is bool, "legacy.reduce_only")
    require(time(old["created_at"]) < time(old["expires_at"]), "legacy.expiry")
    label(old["decision_id"], "decision_id")
    identifier = label(old["order_intent_id"], "order_intent_id")
    item = {
        **header(old["created_at"], "pme.v1-adapter", valid_until=old["expires_at"]),
        **{
            key: old[key]
            for key in (
                "decision_id",
                "order_intent_id",
                "side",
                "quantity",
                "reduce_only",
                "created_at",
            )
        },
        "instrument_id": OLD_PRODUCTS[old["product"]],
        "price_limit": old["limit_price"],
        "time_in_force": time_in_force,
        "max_slippage_bps": max_slippage_bps,
    }
    item["source_versions"]["original"] = digest(old)
    try:
        with store.transaction():
            result = {**item, "client_order_id": store.reserve(identifier, item)}
            store.record(
                "legacy_mapping", old["created_at"], {"original": old, "mapped": result}
            )
            return result
    except Rejection as exc:
        with store.transaction():
            store.record(
                "legacy_conflict",
                old["created_at"],
                {"original": old, "reason": str(exc)},
            )
            store.freeze(str(exc), old["created_at"], identifier)
        raise
