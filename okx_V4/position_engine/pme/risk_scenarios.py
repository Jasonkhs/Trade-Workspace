"""枚举未成交风险的执行路径，并重算现金、敞口与保证金。"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from .contracts import (
    ZERO,
    AccountSnapshot,
    DecisionInput,
    InstrumentSpec,
    MarginTier,
    MarketSnapshot,
    OrderStatus,
    Product,
    Side,
    StrategySignal,
    TargetPortfolio,
)

ONE = Decimal(1)
HALF = Decimal("0.5")
# 仍然可能成交的挂单状态；挂单待撤也会增加风险。
ACTIVE_PENDING_STATUSES = (
    OrderStatus.ACCEPTED,
    OrderStatus.PARTIAL,
    OrderStatus.CANCEL_PENDING,
)
# 最坏路径的成交比例组合：全部成交、部分成交、完全不成交。
PARTIAL_FILL_FRACTIONS = (ZERO, HALF, ONE)


@dataclass(frozen=True, slots=True)
class _Context:
    target: TargetPortfolio
    decision: DecisionInput
    instruments: dict[Product, InstrumentSpec | None]
    markets: dict[Product, MarketSnapshot | None]
    prices: dict[Product, Decimal | None]
    quantities: dict[Product, Decimal]
    signal: StrategySignal | None
    hedge: bool
    spot_entry: Decimal | None
    spot_risk_per_btc: Decimal | None
    perp_risk_per_btc: Decimal | None
    risk_budget: Decimal
    cost_rate: Decimal
    cash_price: Decimal
    available_collateral: Decimal
    basis_stress: Decimal
    perp_multiplier: Decimal


@dataclass(frozen=True, slots=True)
class _WorstCase:
    gross_exposure: Decimal
    net_exposure: Decimal
    directional_btc: Decimal
    perp_notional: Decimal
    margin_requirement: Decimal
    cash_need: Decimal
    stop_risk: Decimal


@dataclass(frozen=True, slots=True)
class _Leg:
    """一笔可能成交的数量变化；数量用产品单位（现货 BTC、永续合约张数）。"""

    product: Product
    quantity: Decimal
    price: Decimal


def _pending_legs(account: AccountSnapshot) -> list[_Leg]:
    """仍然可能成交的挂单：挂单待撤也要计入风险。"""
    return [
        _Leg(
            product=pending.product,
            quantity=(
                pending.remaining_quantity
                if pending.side is Side.BUY
                else -pending.remaining_quantity
            ),
            price=pending.limit_price,
        )
        for pending in account.pending_orders
        if pending.status in ACTIVE_PENDING_STATUSES
    ]


def _worst_case(context: _Context, legs: Sequence[_Leg]) -> _WorstCase | None:
    """按买/卖两侧独立的成交比例枚举最坏路径。

    同一产品上的买入与卖出分开累加，避免用净额低估「一边先成交」的情形；
    仍然有效的挂单按可能成交计入；现货现金只覆盖已成交的买入。
    """
    account = context.decision.account
    equity = account.equity
    if equity <= 0:
        return None
    spot_price = context.prices[Product.SPOT]
    perp_price = context.prices[Product.PERP]
    spot_start = context.quantities[Product.SPOT]
    perp_start = context.quantities[Product.PERP] * context.perp_multiplier
    all_legs = tuple(legs) + tuple(_pending_legs(account))
    spot_buys, spot_sells = _side_totals(all_legs, Product.SPOT)
    perp_buys, perp_sells = _side_totals(all_legs, Product.PERP)
    if (spot_start != 0 or spot_buys or spot_sells) and spot_price is None:
        return None
    if (perp_start != 0 or perp_buys or perp_sells) and perp_price is None:
        return None
    spot_price = spot_price if spot_price is not None else ZERO
    perp_price = perp_price if perp_price is not None else ZERO
    spot_buy_price = max(
        [context.cash_price]
        + [
            leg.price
            for leg in all_legs
            if leg.product is Product.SPOT and leg.quantity > 0
        ]
    )
    multiplier = context.perp_multiplier
    spot_risk_per_btc = (
        context.spot_risk_per_btc if context.spot_risk_per_btc is not None else ZERO
    )
    perp_risk_per_btc = (
        context.perp_risk_per_btc if context.perp_risk_per_btc is not None else ZERO
    )
    current_risk = (
        abs(spot_start) * spot_risk_per_btc + abs(perp_start) * perp_risk_per_btc
    )

    worst: _WorstCase | None = None
    for spot_buy_fill in PARTIAL_FILL_FRACTIONS:
        for spot_sell_fill in PARTIAL_FILL_FRACTIONS:
            for perp_buy_fill in PARTIAL_FILL_FRACTIONS:
                for perp_sell_fill in PARTIAL_FILL_FRACTIONS:
                    spot_after = (
                        spot_start
                        + spot_buy_fill * spot_buys
                        - spot_sell_fill * spot_sells
                    )
                    perp_after = (
                        perp_start
                        + (perp_buy_fill * perp_buys - perp_sell_fill * perp_sells)
                        * multiplier
                    )
                    spot_notional = abs(spot_after) * spot_price
                    perp_notional = abs(perp_after) * perp_price
                    stop_risk = max(
                        ZERO,
                        abs(spot_after) * spot_risk_per_btc
                        + abs(perp_after) * perp_risk_per_btc
                        - current_risk,
                    )
                    candidate = _WorstCase(
                        gross_exposure=(spot_notional + perp_notional) / equity,
                        net_exposure=abs(
                            spot_after * spot_price + perp_after * perp_price
                        )
                        / equity,
                        directional_btc=abs(spot_after + perp_after),
                        perp_notional=perp_notional,
                        margin_requirement=_margin_requirement(context, perp_notional),
                        # 卖出可能不成交，现金不能靠卖出预期收入补足。
                        cash_need=spot_buy_fill
                        * spot_buys
                        * spot_buy_price
                        * (ONE + context.cost_rate),
                        stop_risk=stop_risk,
                    )
                    worst = (
                        candidate if worst is None else _max_metrics(worst, candidate)
                    )
    return worst


def _side_totals(legs: Sequence[_Leg], product: Product) -> tuple[Decimal, Decimal]:
    """产品单位上的买入量与卖出量（均为正数）。"""
    buys = sum(
        (leg.quantity for leg in legs if leg.product is product and leg.quantity > 0),
        ZERO,
    )
    sells = sum(
        (-leg.quantity for leg in legs if leg.product is product and leg.quantity < 0),
        ZERO,
    )
    return (buys, sells)


def _max_metrics(left: _WorstCase, right: _WorstCase) -> _WorstCase:
    return _WorstCase(
        gross_exposure=max(left.gross_exposure, right.gross_exposure),
        net_exposure=max(left.net_exposure, right.net_exposure),
        directional_btc=max(left.directional_btc, right.directional_btc),
        perp_notional=max(left.perp_notional, right.perp_notional),
        margin_requirement=max(left.margin_requirement, right.margin_requirement),
        cash_need=max(left.cash_need, right.cash_need),
        stop_risk=max(left.stop_risk, right.stop_risk),
    )


def _margin_requirement(context: _Context, perp_notional: Decimal) -> Decimal:
    """永续保证金占用：初始保证金 + 缓冲（不低于维持保证金）+ 基差压力损失。"""
    if perp_notional <= 0:
        return ZERO
    config = context.decision.config
    leverage = max(ONE, Decimal(config.configured_perp_leverage))
    instrument = context.instruments[Product.PERP]
    tier = _tier_for(instrument, perp_notional)
    maintenance = tier.maintenance_rate if tier is not None else ZERO
    buffer_rate = max(config.margin_buffer_fraction, maintenance)
    return (
        perp_notional / leverage
        + perp_notional * buffer_rate
        + perp_notional * context.basis_stress
    )


def _tier_for(
    instrument: InstrumentSpec | None, notional: Decimal
) -> MarginTier | None:
    if instrument is None or not instrument.margin_tiers:
        return None
    for tier in sorted(instrument.margin_tiers, key=lambda row: row.max_notional):
        if notional <= tier.max_notional:
            return tier
    return None
