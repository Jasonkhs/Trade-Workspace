"""第 08 章的合成输入，只通过 M01→M02→M03 接口产出。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from v5.data import DataEngine, validate_forecast, validate_risk
from v5.data.contracts import (
    CLOCK,
    HOUR,
    PERP,
    PRODUCTS,
    digest,
    finite,
    header,
    hour,
    instant,
    money,
    stamp,
    text,
)
from .signals import generate_signals

# 合成规则固定版本和起点，与所回放的自然日无关。不能据此推断交易所历史。
SYNTHETIC_EFFECTIVE_FROM = datetime(1970, 1, 1, tzinfo=UTC)


def _event(ident, kind, when, event_id, *, revision_seq=1, **fields):
    return {
        "schema_version": "1.0",
        "kind": kind,
        "instrument_id": ident,
        "exchange": "SYNTHETIC",
        "market_type": PRODUCTS[ident],
        "exchange_symbol": ident,
        "source_id": "r3-offline",
        "event_id": event_id,
        "lifecycle": "chapter08",
        "data_version": "r3-script-v1",
        "quality_status": "valid",
        "availability_basis": "observed",
        "revision_seq": revision_seq,
        **{name: stamp(when + timedelta(seconds=i)) for i, name in enumerate(CLOCK, 1)},
        **fields,
    }


def scenario_events(
    close_time,
    *,
    instrument_id=PERP,
    price="50000",
    revision_price=None,
    fee_rate="0.001",
    include_quote=True,
):
    close = hour(close_time)
    ident = instrument_id
    if ident not in PRODUCTS or type(include_quote) is not bool:
        raise ValueError("产品或报价标记不正确")
    money(price, "price", above_zero=True)
    money(fee_rate, "fee_rate", nonnegative=True)
    perp = ident == PERP
    base = {"effective_from": stamp(SYNTHETIC_EFFECTIVE_FROM), "effective_to": None}
    rules = [
        _event(
            ident,
            "instrument_spec",
            SYNTHETIC_EFFECTIVE_FROM,
            "spec-v1",
            **base,
            base_asset="BTC",
            quote_asset="USDT",
            settlement_asset="USDT",
            tick_size="0.1",
            lot_size="1" if perp else "0.0001",
            min_notional="1",
            contract_multiplier="0.001" if perp else "1",
            min_qty="1" if perp else "0.0001",
            max_qty="10000" if perp else "10",
            status="trading",
            funding_interval_hours=8 if perp else None,
            margin_tiers=[
                {
                    "notional_cap": "100000",
                    "max_leverage": "30",
                    "maintenance_margin_rate": "0.005",
                }
            ]
            if perp
            else [],
            spec_version="synthetic-btc-v1",
        ),
        _event(
            ident,
            "fee_schedule",
            SYNTHETIC_EFFECTIVE_FROM,
            "fee-v1",
            **base,
            account_tier="synthetic",
            maker_rate=fee_rate,
            taker_rate=fee_rate,
            fee_asset="USDT",
            schedule_version="synthetic-fees-v1",
        ),
    ]

    def bar(value, revision):
        money(value, "price", above_zero=True)
        return _event(
            ident,
            "bar",
            close + timedelta(seconds=26 * (revision - 1)),
            f"bar-{stamp(close)}-{revision}",
            revision_seq=revision,
            open_time=stamp(close - HOUR),
            close_time=stamp(close),
            calendar_id="UTC",
            timeframe="1h",
            price_type="trade",
            open=value,
            high=value,
            low=value,
            close=value,
            is_final=True,
            volume_base=None if perp else "1",
            volume_contracts="1000" if perp else None,
        )

    rows = rules + [bar(price, 1)]
    values = {"last_price": price, "index_price": price, "mark_price": price}
    if include_quote:
        values.update(bid_price=price, ask_price=price)
    if perp:
        values.update(
            funding_rate_estimated="0.00005",
            next_funding_time=stamp(close + timedelta(hours=8 - close.hour % 8)),
        )
    for field, value in values.items():
        rows.append(
            _event(
                ident,
                "market_field",
                close,
                f"{field}-{stamp(close)}",
                event_time=stamp(close),
                field=field,
                value=value,
            )
        )
    if revision_price is not None:
        rows.append(bar(revision_price, 2))
    return rows


def scenario_round(
    db,
    close_time,
    *,
    instrument_id=PERP,
    price="50000",
    stop_price="49000",
    direction=1,
    revision_price=None,
    fee_rate="0.001",
    include_quote=True,
    mode="target",
    expected_return=0.002,
    expected_return_se=0.001,
    volatility=0.01,
    history=None,
):
    """生成一轮独立、可复查的合成输入。不会生成数量、成交、权益或资金费。"""
    close = hour(close_time)

    def t(seconds):
        return close + timedelta(seconds=seconds)

    version = "synthetic-view-v1"
    if history is not None:
        if not isinstance(history, dict) or history.get("content_hash") != digest(
            {k: v for k, v in history.items() if k != "content_hash"}
        ):
            raise ValueError("外部均线历史指纹不匹配")
        version = text(history["strategy_version"], "strategy_version")
        if history["direction"] != direction or (
            direction is None and mode != "missing"
        ):
            raise ValueError("外部均线方向或缺证语义不匹配")
        if instant(history["as_of"]) > t(6):
            raise ValueError("外部均线历史在信号截止后才可得")
    engine = DataEngine(db)
    ident = instrument_id
    generated = scenario_events(
        close,
        instrument_id=ident,
        price=price,
        revision_price=revision_price,
        fee_rate=fee_rate,
        include_quote=include_quote,
    )
    receipt = engine.ingest(generated)
    if receipt["counts"].get("quarantined"):
        raise ValueError("模拟输入冲突，检查 M01 隔离记录")
    spec = engine.get_instrument_specs([ident], t(14), t(10))
    fees = engine.get_fee_schedules([ident], t(14), t(10), account_tier="synthetic")
    market = engine.get_market_snapshot([ident], t(4), published_at=t(5))
    features = engine.get_features([ident], ["close"], t(4), published_at=t(6))
    if not spec["items"] or not fees["items"]:
        raise ValueError("模拟规格或费率缺失")
    sigma = finite(volatility, "volatility")
    risk = {
        **header(
            t(5),
            t(6),
            t(60),
            {"model": "synthetic-risk-v1", "market": market["snapshot_ids"][ident]},
        ),
        "horizon": "1h",
        "instrument_ids": [ident],
        "volatility": [sigma],
        "covariance": [[sigma * sigma]],
        "es_alpha": 0.95,
        "expected_shortfall": 0.03,
        "estimation_window": 48,
        "effective_sample_size": 48,
        "missing_ratio": 0.0,
        "estimator": "synthetic-positive-loss-ratio",
        "shrinkage_params": {},
        "risk_version": "synthetic-risk-v1",
    }
    validate_risk(risk, [ident], "1h", t(10))
    result = generate_signals(
        market["items"][ident],
        features["items"][ident],
        t(6),
        direction=direction,
        stop_price=stop_price,
        mode=mode,
        generated_at=t(7),
        available_at=t(7),
        valid_until=t(60),
        strategy_version=version,
    )
    if history is not None:
        if result["signal"] is not None:
            result["signal"]["source_versions"]["ema_history"] = history["content_hash"]
        else:
            result["reasons"].extend(history["reasons"])
    forecast = None
    if result["signal"] is not None:
        forecast = {
            **header(
                t(7),
                t(8),
                t(60),
                {"model": "synthetic-forecast-v1", "signal": digest(result["signal"])},
            ),
            "horizon": "1h",
            "instrument_ids": [ident],
            "expected_return": [expected_return],
            "expected_return_se": [expected_return_se],
            "return_definition": "simple_gross_decimal_1h",
            "method": "synthetic",
            "forecast_version": "synthetic-forecast-v1",
        }
        validate_forecast(forecast, [ident], "1h", t(10))
    inputs = {
        name: engine.get_snapshot(data["snapshot_ids"][ident], t(10))
        for name, data in (("market", market), ("features", features))
    }
    bodies = {
        "market": market["items"][ident],
        "features": features["items"][ident],
        "spec": spec["items"][ident],
        "fee": fees["items"][ident],
        "risk": risk,
        "forecast": forecast,
        "signal": result["signal"],
    }
    reasons = (
        result["reasons"]
        + market["reasons"]
        + features["reasons"]
        + fees["reasons"]
        + spec["reasons"]
    )
    cutoff = stamp(t(10))
    manifest = {
        "basis": "synthetic",
        "cutoff": cutoff,
        "instrument_id": ident,
        "versions": {
            key: digest(value) for key, value in bodies.items() if value is not None
        },
        "snapshots": {key: data["snapshot_id"] for key, data in inputs.items()},
        "raw_ids": sorted(
            {
                row["raw_id"]
                for data in inputs.values()
                for row in data["manifest"]["inputs"]
            }
        ),
        "as_of": {
            key: value["as_of"] for key, value in bodies.items() if value is not None
        },
        "available_at": {
            key: value["available_at"]
            for key, value in bodies.items()
            if value is not None
        },
        "revision_seq": engine.get_bars([ident], "1h", close - HOUR, close, t(10))[0][
            "revision_seq"
        ],
    }
    if history is not None:
        manifest["ema_history"] = {
            "strategy_version": version,
            "content_hash": history["content_hash"],
            "as_of": history["as_of"],
        }
    manifest["fingerprint"] = digest(manifest)
    output = {
        "status": result["status"],
        "reasons": reasons,
        **bodies,
        "manifest": manifest,
        "cutoff": cutoff,
    }
    return {**output, "id": digest(output)}
