"""F05 合成章程与控制状态。只有调用方显式选用合成配置才可进行离线演练。"""

from __future__ import annotations

from decimal import Decimal

from .common import (
    INSTRUMENTS,
    ONE,
    PERP,
    SPOT,
    STATES,
    ZERO,
    Wire,
    fields,
    integer,
    label,
    number,
    ordered_copy,
    require,
    time,
)


def synthetic_limits(**overrides) -> Wire:
    """第 08 章隔离场景。未指定的数值均为工程试验参数，没有运行批准。"""
    limits = {
        "config_version": "F05-synthetic-v5.0",
        "synthetic": True,
        "environment": "offline",
        "instruments": [SPOT, PERP],
        "risk_state": "NORMAL",
        "margin_mode": "isolated",
        "leverage_setting": 5,
        "order_risk_fraction": "0.02",
        "portfolio_budget": "12.50",
        "asset_budget": "12.50",
        "daily_budget": "25",
        "leg_budget": {SPOT: "12.50", PERP: "12.50"},
        "stress_per_btc": {SPOT: "250", PERP: "250"},
        "gross_limit": "1",
        "net_limit": "1",
        "concentration_limit": "1",
        "order_notional_limit": "100000",
        "max_drawdown": "0.25",
        "rolling_loss_limit": "100",
        "margin_buffer": "10",
        "max_spread_bps": "50",
        "max_slippage_bps": "10",
        "price_band_bps": "100",
        "depth": {SPOT: "1", PERP: "1000"},
        "max_market_age_seconds": 30,
        "max_clock_skew_ms": 500,
        "max_heartbeat_age_seconds": 10,
        "min_effective_samples": 4,
        "max_missing_ratio": "0.1",
        "intent_ttl_seconds": 20,
        "review_ttl_seconds": 10,
        "frequency_seconds": 60,
        "max_orders": 6,
        "max_window_notional": "100000",
        "forecast_required": True,
        "tail_required": False,
        "tail": None,
        "caution_fraction": "0.5",
        "recovery_fraction": None,
        "protection_required": True,
        "rule_horizon": "1h",
    }
    require(not set(overrides) - set(limits), "limits.unknown_field")
    limits.update(overrides)
    return ordered_copy(limits)


def synthetic_context(
    now: str,
    *,
    account: Wire,
    run_id: str,
    markets: Wire,
    specs: Wire,
    fees: Wire,
    mode: str = "replay",
    **overrides,
) -> Wire:
    """模拟监督证据。临发时必须再次采集，不能把审批时点直接用作发送时点。"""
    context = {
        "now": now,
        "account": account,
        "account_id": account["account_id"],
        "environment": "offline",
        "run_id": run_id,
        "mode": mode,
        "offline": True,
        "markets": markets,
        "specs": specs,
        "fees": fees,
        "writer_ok": True,
        "heartbeat_ok": True,
        "heartbeat_at": now,
        "clock_skew_ms": 0,
        "margin_ok": True,
        "protection_ok": True,
        "audit_ok": True,
        "authorized": True,
        "frozen": False,
        "retired": False,
        "risk_state": "NORMAL",
        "recovery_approved": False,
        "recovery_fraction": None,
        "recovery_event": None,
        "halt_reduce_for": None,
        "cooldown_complete": False,
        "daily_loss": "0",
        "rolling_loss": "0",
    }
    require(not set(overrides) - set(context), "context.unknown_field")
    context.update(overrides)
    return ordered_copy(context)


def validate_limits(limits: Wire, instruments: list[str]) -> None:
    fields(limits, tuple(synthetic_limits()), "limits")
    require(
        limits["synthetic"] is True and limits["environment"] == "offline",
        "limits.scope",
    )
    label(limits["config_version"], "config_version")
    require(limits["rule_horizon"] == "1h", "limits.horizon")
    require(
        limits["risk_state"] in STATES and limits["margin_mode"] == "isolated",
        "limits.state",
    )
    require(integer(limits["leverage_setting"], "leverage", 1) <= 30, "leverage.range")
    require(
        type(limits["forecast_required"]) is bool
        and type(limits["tail_required"]) is bool
        and limits["protection_required"] is True,
        "limits.dependencies",
    )
    allowed = limits["instruments"]
    require(
        isinstance(allowed, list)
        and all(i in INSTRUMENTS for i in allowed)
        and set(instruments) <= set(allowed),
        "limits.instruments",
    )
    for key in (
        "order_risk_fraction",
        "gross_limit",
        "net_limit",
        "concentration_limit",
        "portfolio_budget",
        "asset_budget",
        "daily_budget",
        "rolling_loss_limit",
        "order_notional_limit",
        "max_window_notional",
        "max_drawdown",
        "max_spread_bps",
        "max_slippage_bps",
        "price_band_bps",
        "margin_buffer",
        "max_missing_ratio",
    ):
        value = number(limits[key], "limits." + key, nonnegative=True)
        if key in ("order_risk_fraction", "max_drawdown", "max_missing_ratio"):
            require(value <= ONE, f"limits.{key}.range")
    if limits["caution_fraction"] is not None:
        require(
            number(limits["caution_fraction"], "caution_fraction", positive=True) < ONE,
            "limits.caution_fraction",
        )
    if limits["recovery_fraction"] is not None:
        require(
            number(limits["recovery_fraction"], "recovery_fraction", positive=True)
            < ONE,
            "limits.recovery_fraction",
        )
    for key in (
        "intent_ttl_seconds",
        "review_ttl_seconds",
        "frequency_seconds",
        "max_orders",
        "max_market_age_seconds",
        "max_heartbeat_age_seconds",
        "min_effective_samples",
    ):
        integer(limits[key], key, 1)
    integer(limits["max_clock_skew_ms"], "max_clock_skew_ms")
    for key in ("stress_per_btc", "leg_budget", "depth"):
        fields(limits[key], tuple(instruments), "limits." + key)
        for instrument in instruments:
            number(limits[key][instrument], key, nonnegative=True)


def evaluate_state(
    state: str,
    *,
    reconciled: bool,
    locks: list[Wire] | None = None,
    reduced_fraction: str | None = None,
    approved: bool = False,
    requested: str | None = None,
    conditions_met: bool = False,
) -> Wire:
    """输出权限交集。切换状态是建议，既不改账，也不删除任何锁。"""
    require(state in STATES, "risk_state.invalid")
    reasons = []
    if requested is not None and requested != state:
        require(requested in STATES, "risk_state.invalid")
        if state in ("HALT", "DELEVERAGING") and requested != "RECOVERY":
            reasons.append("recovery_required")
        elif requested in ("NORMAL", "CAUTION", "RECOVERY") and (
            not approved or not conditions_met or not reconciled or locks
        ):
            reasons.append("transition_not_approved")
        else:
            state = requested
    if not reconciled:
        reasons.append("reconciliation_required")
    if locks:
        reasons.append("persistent_freeze")
    reduce = reconciled and not locks
    factor = ZERO
    if state == "HALT" and approved is not True:
        reduce = False
        reasons.append("halt.reduction_not_approved")
    elif state == "NORMAL":
        factor = ONE
    elif state == "CAUTION" or state == "RECOVERY":
        if reduced_fraction is None:
            reasons.append("reduced_limit_missing")
        elif state == "RECOVERY" and not (approved and conditions_met):
            reasons.append("recovery_approval_missing")
        else:
            factor = number(reduced_fraction, "reduced_fraction", positive=True)
            require(factor < ONE, "reduced_fraction.range")
        if state == "RECOVERY" and not (approved and conditions_met):
            reduce = False
    if not reduce:
        factor = ZERO
    return {
        "risk_state": state,
        "allow_new": bool(factor),
        "allow_reduce": bool(reduce),
        "fraction": str(factor),
        "cancel_opening": state in ("HALT", "DELEVERAGING"),
        "reasons": reasons,
        "incident_ids": [row["incident_id"] for row in (locks or [])],
    }


def expected_shortfall(
    scenarios: list[Wire], *, alpha: str, required_ids: list[str]
) -> Decimal:
    """按概率质量，从损失最大处截取 1−α。边界情景只取余下的概率。"""
    confidence = number(alpha, "tail.alpha", positive=True)
    require(confidence < ONE, "tail.alpha.range")
    require(
        isinstance(scenarios, list) and isinstance(required_ids, list), "tail.scenarios"
    )
    require(
        bool(required_ids)
        and all(isinstance(item, str) for item in required_ids)
        and len(set(required_ids)) == len(required_ids),
        "tail.required_ids",
    )
    values = {}
    for scenario in scenarios:
        fields(scenario, ("id", "loss", "probability"), "tail")
        identity = label(scenario["id"], "scenario.id")
        require(identity not in values, "tail.duplicate")
        values[identity] = (
            number(scenario["loss"], "tail.loss", nonnegative=True),
            number(scenario["probability"], "tail.probability", positive=True),
        )
    require(set(values) == set(required_ids), "tail.missing_scenario")
    require(sum(p for _, p in values.values()) == ONE, "tail.probability_mass")
    remaining = ONE - confidence
    weighted = ZERO
    for loss, probability in sorted(values.values(), reverse=True):
        taken = min(probability, remaining)
        weighted += taken * loss
        remaining -= taken
        if remaining == ZERO:
            break
    return weighted / (ONE - confidence)


def check_health(ctx: Wire, limits: Wire) -> None:
    for name in (
        "offline",
        "authorized",
        "writer_ok",
        "audit_ok",
        "heartbeat_ok",
        "protection_ok",
    ):
        require(ctx.get(name) is True, "context." + name)
    require(ctx.get("frozen") is False, "context.frozen")
    require(ctx.get("retired") is False, "context.retired")
    require(ctx.get("margin_ok") is True, "context.margin")
    require(
        type(ctx.get("clock_skew_ms")) is int
        and abs(ctx["clock_skew_ms"]) <= limits["max_clock_skew_ms"],
        "context.clock_skew",
    )
    age = (time(ctx["now"]) - time(ctx.get("heartbeat_at"))).total_seconds()
    require(0 <= age < limits["max_heartbeat_age_seconds"], "context.heartbeat_expired")
