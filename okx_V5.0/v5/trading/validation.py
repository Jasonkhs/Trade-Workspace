"""M04/M05 的只读字段校验。风险裁决不依赖目标腿的 approved。"""

from __future__ import annotations

from decimal import Decimal
from math import isclose

from .common import (
    BPS,
    INSTRUMENTS,
    ONE,
    PERP,
    SPOT,
    ZERO,
    Wire,
    fields,
    integer,
    label,
    number,
    require,
    side_sign,
    statistic,
    time,
    validate_header,
)
from .policy import validate_limits


def _known_rule(rule: Wire, kind: str, product: str, as_of: str, now: str) -> None:
    fields(rule, ("instrument_id", "effective_from", "effective_to"), kind)
    require(rule["instrument_id"] == product, f"{kind}.instrument_id")
    validate_header(rule, kind, cutoff=as_of, now=now)
    require(
        time(rule["effective_from"]) <= time(now)
        and (rule["effective_to"] is None or time(now) < time(rule["effective_to"])),
        f"{kind}.rule_unknown",
    )


def spec_check(spec: Wire, product: str, as_of: str, now: str, initial: Wire) -> None:
    kind = "InstrumentSpec"
    fields(
        spec,
        (
            "market_type",
            "base_asset",
            "quote_asset",
            "settlement_asset",
            "tick_size",
            "lot_size",
            "min_notional",
            "contract_multiplier",
            "min_qty",
            "max_qty",
            "status",
            "funding_interval_hours",
            "margin_tiers",
            "spec_version",
        ),
        kind,
    )
    _known_rule(spec, kind, product, as_of, now)
    require(
        spec["market_type"] == ("spot" if product == SPOT else "perpetual"),
        "InstrumentSpec.market_type",
    )
    require(
        (spec["base_asset"], spec["quote_asset"], spec["settlement_asset"])
        == ("BTC", "USDT", "USDT"),
        "InstrumentSpec.unit",
    )
    require(spec["status"] == "trading", "InstrumentSpec.status")
    label(spec["spec_version"], "InstrumentSpec.spec_version")
    for name in ("tick_size", "lot_size", "min_qty", "max_qty", "contract_multiplier"):
        number(spec[name], f"InstrumentSpec.{name}", positive=True)
    number(spec["min_notional"], "InstrumentSpec.min_notional", nonnegative=True)
    require(number(spec["min_qty"]) <= number(spec["max_qty"]), "InstrumentSpec.qty")
    if product == PERP:
        require(
            number(spec["contract_multiplier"]) == number(initial["multiplier"]),
            "InstrumentSpec.multiplier",
        )
        integer(
            spec["funding_interval_hours"], "InstrumentSpec.funding_interval_hours", 1
        )
        tiers = spec["margin_tiers"]
        require(isinstance(tiers, list) and tiers, "InstrumentSpec.tiers")
        cap = ZERO
        for tier in tiers:
            fields(
                tier,
                ("notional_cap", "max_leverage", "maintenance_margin_rate"),
                "tier",
            )
            upper = number(tier["notional_cap"], "tier.notional_cap")
            require(upper > cap, "tier.order")
            cap = upper
            number(tier["max_leverage"], "tier.max_leverage", positive=True)
            require(
                number(
                    tier["maintenance_margin_rate"],
                    "tier.maintenance_margin_rate",
                    nonnegative=True,
                )
                < ONE,
                "tier.maintenance_margin_rate.range",
            )
    else:
        require(
            number(spec["contract_multiplier"]) == ONE
            and spec["funding_interval_hours"] is None,
            "InstrumentSpec.spot_units",
        )


def fee_check(fee: Wire, product: str, as_of: str, now: str) -> None:
    fields(
        fee,
        ("account_tier", "maker_rate", "taker_rate", "fee_asset", "schedule_version"),
        "FeeSchedule",
    )
    _known_rule(fee, "FeeSchedule", product, as_of, now)
    label(fee["schedule_version"], "FeeSchedule.schedule_version")
    label(fee["account_tier"], "FeeSchedule.account_tier")
    for key in ("maker_rate", "taker_rate"):
        require(number(fee[key], key, nonnegative=True) < ONE, "FeeSchedule.rate")
    require(
        fee["fee_asset"] == "USDT" or (product == SPOT and fee["fee_asset"] == "BTC"),
        "FeeSchedule.unit",
    )


def market_check(
    market: Wire, product: str, as_of: str, now: str, limits: Wire
) -> None:
    fields(
        market,
        (
            "instrument_id",
            "bid_price",
            "ask_price",
            "mark_price",
            "last_price",
            "index_price",
            "funding_rate_estimated",
            "next_funding_time",
            "field_available_at",
        ),
        "MarketSnapshot",
    )
    validate_header(market, "MarketSnapshot", cutoff=as_of, now=now, dynamic=True)
    require(market["instrument_id"] == product, "MarketSnapshot.instrument_id")
    for name in (
        "ask_price",
        "bid_price",
        "mark_price" if product == PERP else "last_price",
    ):
        number(market[name], f"MarketSnapshot.{name}", positive=True)
        fields(
            market["field_available_at"], (name,), "MarketSnapshot.field_available_at"
        )
        available = time(market["field_available_at"][name])
        age = (time(now) - available).total_seconds()
        require(
            available <= time(market["as_of"])
            and 0 <= age < limits["max_market_age_seconds"],
            f"MarketSnapshot.{name}.stale",
        )
    bid, ask = number(market["bid_price"]), number(market["ask_price"])
    require(
        ask >= bid and BPS * (ask - bid) <= number(limits["max_spread_bps"]) * bid,
        "MarketSnapshot.spread",
    )


def _vector(values: object, n: int, name: str) -> list[float]:
    require(isinstance(values, list) and len(values) == n, f"{name}.dimension")
    return [statistic(value, name) for value in values]


def risk_check(
    risk: Wire,
    instruments: list[str],
    as_of: str,
    now: str,
    limits: Wire,
    *,
    allow_expired: bool = False,
) -> bool:
    fields(
        risk,
        (
            "horizon",
            "instrument_ids",
            "volatility",
            "covariance",
            "es_alpha",
            "expected_shortfall",
            "estimation_window",
            "effective_sample_size",
            "missing_ratio",
            "estimator",
            "shrinkage_params",
            "risk_version",
        ),
        "RiskSnapshot",
    )
    expired = validate_header(
        risk,
        "RiskSnapshot",
        cutoff=as_of,
        now=now,
        dynamic=True,
        allow_expired=allow_expired,
    )
    require(risk["instrument_ids"] == instruments, "RiskSnapshot.instrument_order")
    require(risk["horizon"] == limits["rule_horizon"], "RiskSnapshot.horizon")
    n = len(instruments)
    sigma = _vector(risk["volatility"], n, "volatility")
    require(all(x >= 0 for x in sigma), "RiskSnapshot.volatility")
    matrix = risk["covariance"]
    require(
        isinstance(matrix, list) and n in (1, 2) and len(matrix) == n,
        "covariance.dimension",
    )
    vectors = [_vector(row, n, "covariance") for row in matrix]
    for index, row in enumerate(vectors):
        require(
            row[index] >= 0
            and isclose(row[index], sigma[index] ** 2, abs_tol=1e-16, rel_tol=1e-9),
            "RiskSnapshot.diagonal",
        )
    if n == 2:
        # 2×2 对称矩阵半正定等价于两个对角元素和行列式均非负。
        cov = vectors[0][1]
        require(isclose(cov, vectors[1][0], abs_tol=1e-16), "RiskSnapshot.asymmetric")
        product = vectors[0][0] * vectors[1][1]
        require(cov * cov <= product * (1 + 1e-12), "RiskSnapshot.not_psd")
    require(
        0 < statistic(risk["es_alpha"], "es_alpha") < 1
        and statistic(risk["expected_shortfall"], "expected_shortfall") >= 0,
        "RiskSnapshot.tail",
    )
    require(
        0
        <= statistic(risk["missing_ratio"], "missing_ratio")
        <= float(limits["max_missing_ratio"]),
        "RiskSnapshot.missing_ratio",
    )
    require(
        limits["min_effective_samples"]
        <= statistic(risk["effective_sample_size"], "samples")
        <= integer(risk["estimation_window"], "estimation_window", 1),
        "RiskSnapshot.samples",
    )
    label(risk["risk_version"], "risk_version")
    label(risk["estimator"], "estimator")
    require(isinstance(risk["shrinkage_params"], dict), "RiskSnapshot.shrinkage")
    return expired


def forecast_check(bundle: Wire, instruments: list[str], as_of: str, now: str) -> None:
    fields(
        bundle,
        (
            "horizon",
            "instrument_ids",
            "expected_return",
            "expected_return_se",
            "return_definition",
            "method",
            "forecast_version",
        ),
        "ForecastBundle",
    )
    validate_header(bundle, "ForecastBundle", cutoff=as_of, now=now, dynamic=True)
    require(
        bundle["horizon"] == "1h" and bundle["instrument_ids"] == instruments,
        "ForecastBundle.horizon_or_order",
    )
    require(
        bundle["return_definition"]
        in ("simple_gross_decimal_1h", "simple_net_decimal_1h"),
        "ForecastBundle.return_definition",
    )
    _vector(bundle["expected_return"], len(instruments), "expected_return")
    errors = _vector(
        bundle["expected_return_se"], len(instruments), "expected_return_se"
    )
    require(all(error >= 0 for error in errors), "ForecastBundle.negative_se")
    label(bundle["method"], "method")
    label(bundle["forecast_version"], "forecast_version")


def signal_check(
    signal: Wire, product: str, demand: Decimal, as_of: str, now: str
) -> None:
    fields(
        signal,
        (
            "instrument_id",
            "direction",
            "signal_strength",
            "confidence",
            "holding_horizon",
            "strategy_version",
            "trade_plan",
        ),
        "StrategySignal",
    )
    validate_header(signal, "StrategySignal", cutoff=as_of, now=now, dynamic=True)
    require(
        signal["instrument_id"] == product and signal["holding_horizon"] == "1h",
        "StrategySignal.instrument_or_horizon",
    )
    label(signal["strategy_version"], "strategy_version")
    require(
        0 <= statistic(signal["confidence"], "confidence") <= 1,
        "StrategySignal.confidence",
    )
    statistic(signal["signal_strength"], "signal_strength")
    direction = signal["direction"]
    require(
        type(direction) is int and direction in (-1, 0, 1), "StrategySignal.direction"
    )
    fields(signal["trade_plan"], (product,), "trade_plan")
    plan = signal["trade_plan"][product]
    fields(plan, ("entry_price", "stop_price", "exit_signal"), "trade_plan")
    require(type(plan["exit_signal"]) is bool, "trade_plan.exit_signal")
    if direction == 0:
        require(
            plan["exit_signal"] is True and demand == ZERO,
            "StrategySignal.exit_not_explicit",
        )
    else:
        require(
            demand * direction > ZERO and not plan["exit_signal"],
            "StrategySignal.direction_mismatch",
        )
        require(product == PERP or direction > 0, "spot.short")
        price = number(plan["entry_price"], "entry_price", positive=True)
        stop = number(plan["stop_price"], "stop_price", positive=True)
        require(direction * (price - stop) > ZERO, "trade_plan.stop_direction")


def validate_inputs(
    data: Wire, now: str, initial: Wire, *, allow_expired: bool
) -> bool:
    """M04 截止点与 M05 消费时点分别核验；静态规则按预计生效区间处理。"""
    as_of = data["as_of"]
    require(time(as_of) <= time(data["decision_at"]) <= time(now), "decision.time")
    instruments, limits = data["instruments"], data["limits"]
    require(
        instruments and all(item in INSTRUMENTS for item in instruments),
        "instruments.invalid",
    )
    validate_limits(limits, instruments)
    account = data["account"]
    validate_header(account, "AccountSnapshot", cutoff=as_of, now=now, dynamic=True)
    require(
        account.get("reconciliation_status") == "matched", "AccountSnapshot.unmatched"
    )
    require(number(account.get("equity"), "equity") > ZERO, "AccountSnapshot.equity")
    require(limits["leverage_setting"] == initial["leverage"], "leverage.mismatch")
    required_legs = {position["instrument_id"] for position in account["positions"]}
    required_legs |= {order["instrument_id"] for order in account["open_orders"]}
    require(required_legs <= set(instruments), "portfolio.missing_leg")
    for name in ("specs", "markets", "fees", "signals", "demand"):
        fields(data[name], tuple(instruments), name)
        require(set(data[name]) == set(instruments), f"{name}.instrument_mismatch")
    for product in instruments:
        demand = number(data["demand"][product], "demand")
        spec_check(data["specs"][product], product, as_of, now, initial)
        fee_check(data["fees"][product], product, as_of, now)
        market_check(data["markets"][product], product, as_of, now, limits)
        signal_check(data["signals"][product], product, demand, as_of, now)
        if data["features"] is not None:
            fields(data["features"], (product,), "features")
            feature = data["features"][product]
            validate_header(
                feature, "FeatureSnapshot", cutoff=as_of, now=now, dynamic=True
            )
            require(
                feature.get("instrument_id") == product, "FeatureSnapshot.instrument_id"
            )
    if limits["forecast_required"] or data["forecast"] is not None:
        forecast_check(data["forecast"], instruments, as_of, now)
    return risk_check(
        data["risk"], instruments, as_of, now, limits, allow_expired=allow_expired
    )


def validate_intent(intent: Wire, product: str, data: Wire, now: str) -> None:
    validate_header(intent, "OrderIntent", cutoff=now, now=now, dynamic=True)
    require(
        intent["instrument_id"] == product
        and intent["time_in_force"] in ("gtc", "ioc", "fok"),
        "OrderIntent.product_or_time",
    )
    require(
        time(intent["created_at"]) == time(data["decision_at"]),
        "OrderIntent.created_at",
    )
    spec, market, limits = (
        data["specs"][product],
        data["markets"][product],
        data["limits"],
    )
    qty = number(intent["quantity"], "OrderIntent.quantity", positive=True)
    price = number(intent["price_limit"], "OrderIntent.price_limit", positive=True)
    side_sign(intent["side"])
    require(type(intent["reduce_only"]) is bool, "OrderIntent.reduce_only")
    require(
        qty % number(spec["lot_size"]) == ZERO
        and number(spec["min_qty"]) <= qty <= number(spec["max_qty"]),
        "OrderIntent.quantity_step",
    )
    require(price % number(spec["tick_size"]) == ZERO, "OrderIntent.price_tick")
    notional = qty * number(spec["contract_multiplier"]) * price
    require(
        number(spec["min_notional"])
        <= notional
        <= number(limits["order_notional_limit"]),
        "OrderIntent.notional",
    )
    require(qty <= number(limits["depth"][product]), "OrderIntent.capacity")
    reference = number(market["mark_price" if product == PERP else "last_price"])
    require(
        abs(price - reference) * BPS <= reference * number(limits["price_band_bps"]),
        "OrderIntent.price_band",
    )
    slippage = number(intent["max_slippage_bps"], "max_slippage_bps", nonnegative=True)
    require(slippage <= number(limits["max_slippage_bps"]), "OrderIntent.slippage")
    buy = intent["side"] == "buy"
    opposite = number(market["ask_price" if buy else "bid_price"])
    require(
        (price - opposite) * (1 if buy else -1) * BPS <= opposite * slippage,
        "OrderIntent.execution_band",
    )
