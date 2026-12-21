"""把无网络纸面账户映射到 BTC 永续 PME；所有报价与档位仅用于模拟。"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .pme.contracts import (
    AccountSnapshot,
    DecisionInput,
    Direction,
    InstrumentSpec,
    MarginTier,
    MarketSnapshot,
    Position,
    Product,
    ProductAllocation,
    RiskConfig,
    StrategySignal,
    Verdict,
)
from .pme.planner import plan
from .pme.risk import validate_batch


def _decimal(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("纸面账户输入必须是有限数")
    return result


def approved_paper_entry(
    broker, config, inst, side, reference, maximum_notional, volume
):
    """返回绑定审批的 BTC 合约张数和限价；缺数据时返回拒绝原因。"""
    if inst != "BTC-USDT-SWAP" or side not in {"buy", "sell"}:
        return None, "v4.01_btc_only"
    if type(broker).__name__ != "PaperBroker":
        return None, "paper_broker_execution_unverified"
    if any(name != inst and amount for name, amount in broker.positions.items()):
        return None, "unmapped_account_position"
    if broker.pending_orders():
        return None, "unresolved_paper_order"
    try:
        price = _decimal(reference)
        equity = _decimal(broker.equity())
        cap = _decimal(maximum_notional)
        liquidity_btc = _decimal(volume)
        if min(price, equity, cap, liquidity_btc) <= 0:
            return None, "missing_paper_capacity"
        rules = broker.rules(inst)
        if rules.ct_val <= 0 or rules.lot_sz <= 0 or rules.tick_sz <= 0:
            return None, "invalid_paper_rules"
        now = datetime.fromtimestamp(max(0, broker.current_ts) / 1000, tz=timezone.utc)
        if broker.current_ts <= 0:
            now = datetime.now(timezone.utc)
        fill_price = _decimal(broker._fill_price(side, float(price)))
        bid = fill_price if side == "sell" else price
        ask = fill_price if side == "buy" else price
        stop = price * (
            1 - _decimal(config.stop_distance_pct)
            if side == "buy"
            else 1 + _decimal(config.stop_distance_pct)
        )
        configured_leverage = max(1, min(30, int(config.leverage_cap)))
        product = Product.PERP
        contract = InstrumentSpec(
            product=product,
            rule_version="paper-illustrative-v4.01",
            available_at=now,
            effective_at=now,
            contract_multiplier=rules.ct_val,
            price_tick=rules.tick_sz,
            quantity_step=rules.lot_sz,
            min_notional=rules.min_sz * rules.ct_val * price,
            margin_mode="isolated",
            margin_tiers=(
                MarginTier(
                    max_notional=equity * configured_leverage,
                    max_leverage=configured_leverage,
                    maintenance_rate=Decimal("0.01"),
                ),
            ),
        )
        market = MarketSnapshot(
            snapshot_id=f"paper-illustrative-{broker.current_ts}",
            product=product,
            event_at=now,
            available_at=now,
            bid=bid,
            ask=ask,
            mark=price,
            index=price,
            liquidity=liquidity_btc / rules.ct_val,
            availability_source="paper_illustrative",
        )
        held = _decimal(broker.positions.get(inst, 0))
        account = AccountSnapshot(
            snapshot_id=f"paper-{broker.current_ts}",
            event_at=now,
            available_at=now,
            equity=equity,
            cash=_decimal(broker.cash),
            collateral=equity,
            used_margin=Decimal(0),
            available_margin=equity,
            positions=(Position(product=product, quantity=held),) if held else (),
        )
        unit_loss = abs(price - stop) + price * (
            _decimal(config.fee_rate) + _decimal(config.slippage)
        )
        # 审批限价可能高于参考价，预算按更不利的价格预留一个价格步长。
        capacity_price = max(price, fill_price) + rules.tick_sz
        risk_fraction = min(
            _decimal(config.risk_pct), cap / capacity_price * unit_loss / equity
        )
        risk_config = RiskConfig(
            config_version="paper-v4.01",
            venue="paper_illustrative",
            margin_mode="isolated",
            configured_perp_leverage=configured_leverage,
            max_gross_exposure=min(
                _decimal(config.max_portfolio_gross_pct),
                _decimal(config.max_instrument_pct),
            ),
            max_abs_net_exposure=min(
                _decimal(config.max_portfolio_gross_pct),
                _decimal(config.max_instrument_pct),
            ),
            max_directional_btc=cap / capacity_price,
            fixed_risk_fraction=risk_fraction,
            margin_buffer_fraction=Decimal("0.1"),
            fee_rate=_decimal(config.fee_rate),
            slippage_fraction=_decimal(config.slippage),
            max_liquidity_fraction=Decimal("1"),
            max_basis_stress_fraction=Decimal("0"),
            max_market_age_seconds=60,
            order_ttl_seconds=30,
            execution_latency_ms=0,
            allocations=(
                ProductAllocation(
                    purpose="directional",
                    spot_weight=Decimal(0),
                    perp_weight=Decimal(1),
                ),
            ),
        )
        signal = StrategySignal(
            signal_id=f"paper-{broker.current_ts}-{side}",
            strategy_version=config.strategy,
            direction=Direction.LONG if side == "buy" else Direction.SHORT,
            purpose="directional",
            event_at=now,
            available_at=now,
            expires_at=now + timedelta(seconds=30),
            entry_price=price,
            stop_price=stop,
        )
        decision = DecisionInput(
            decision_at=now,
            config=risk_config,
            instruments=(contract,),
            markets=(market,),
            signal=signal,
            account=account,
        )
        result = plan(decision)
        if len(result.intents) != 1:
            return None, "pme_no_single_entry"
        intent = result.intents[0]
        verdict = validate_batch(result.target, result.intents, decision)[0]
        if verdict.verdict is not Verdict.ALLOW or intent.reduce_only:
            return None, "pme_rejected:" + ";".join(verdict.reasons)
        notional = intent.quantity * rules.ct_val * intent.limit_price
        if notional > cap or intent.expires_at <= now:
            return None, "pme_cap_or_expiry"
        if (side == "buy" and fill_price > intent.limit_price) or (
            side == "sell" and fill_price < intent.limit_price
        ):
            return None, "paper_fill_exceeds_approved_limit"
        return intent, "ok"
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        return None, f"paper_snapshot_invalid:{type(exc).__name__}"
