"""版本化的数据边界。价格为 USDT/BTC，金额为 USDT。"""

import hashlib
import json
import re
from dataclasses import MISSING, dataclass, fields, is_dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from types import UnionType
from typing import cast, get_args, get_origin, get_type_hints

SCHEMA_VERSION = "pme.v1"
ZERO = Decimal(0)
DECIMAL_PATTERN = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
UTC_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z"
)


class Product(StrEnum):
    SPOT = "BTC-USDT"
    PERP = "BTCUSDT-PERP"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class Direction(StrEnum):
    LONG = "long"
    SHORT = "short"
    FLAT = "flat"


class Mode(StrEnum):
    NORMAL = "NORMAL"
    REDUCE_ONLY = "REDUCE_ONLY"
    HALT = "HALT"
    RECOVERY = "RECOVERY"


class Verdict(StrEnum):
    ALLOW = "allow"
    REJECT = "reject"
    REDUCE_ONLY = "reduce_only"
    HALT = "halt"


class OrderStatus(StrEnum):
    ACCEPTED = "accepted"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCEL_PENDING = "cancel_pending"
    CANCELED = "canceled"
    EXPIRED = "expired"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True, kw_only=True)
class MarginTier:
    max_notional: Decimal
    max_leverage: int
    maintenance_rate: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class InstrumentSpec:
    product: Product
    rule_version: str
    available_at: datetime
    effective_at: datetime
    contract_multiplier: Decimal
    price_tick: Decimal
    quantity_step: Decimal
    min_notional: Decimal
    margin_mode: str
    margin_tiers: tuple[MarginTier, ...] = ()
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketSnapshot:
    snapshot_id: str
    product: Product
    event_at: datetime
    available_at: datetime
    bid: Decimal | None
    ask: Decimal | None
    mark: Decimal | None
    index: Decimal | None
    liquidity: Decimal | None
    quality: str = "verified"
    reason: str | None = None
    tradable: bool = True
    last: Decimal | None = None
    availability_source: str = "observed"
    availability_delay_ms: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class StrategySignal:
    signal_id: str
    strategy_version: str
    direction: Direction
    purpose: str
    event_at: datetime
    available_at: datetime
    expires_at: datetime
    entry_price: Decimal | None
    stop_price: Decimal | None
    perp_entry_price: Decimal | None = None
    perp_stop_price: Decimal | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ForecastBundle:
    model_version: str
    available_at: datetime
    horizon_seconds: int
    expected_return: Decimal
    estimation_error: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskSnapshot:
    snapshot_id: str
    risk_version: str
    available_at: datetime
    expires_at: datetime
    basis_stress_fraction: Decimal
    volatility: Decimal | None = None
    covariance: Decimal | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductAllocation:
    purpose: str
    spot_weight: Decimal
    perp_weight: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskConfig:
    config_version: str
    venue: str
    margin_mode: str
    configured_perp_leverage: int
    max_gross_exposure: Decimal
    max_abs_net_exposure: Decimal
    max_directional_btc: Decimal
    fixed_risk_fraction: Decimal
    margin_buffer_fraction: Decimal
    fee_rate: Decimal
    slippage_fraction: Decimal
    max_liquidity_fraction: Decimal
    max_basis_stress_fraction: Decimal
    max_market_age_seconds: int
    order_ttl_seconds: int
    execution_latency_ms: int
    allocations: tuple[ProductAllocation, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Position:
    product: Product
    quantity: Decimal
    average_entry: Decimal = ZERO


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingOrder:
    order_intent_id: str
    product: Product
    side: Side
    remaining_quantity: Decimal
    limit_price: Decimal
    status: OrderStatus = OrderStatus.ACCEPTED
    reduce_only: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class AccountSnapshot:
    snapshot_id: str
    event_at: datetime
    available_at: datetime
    equity: Decimal
    cash: Decimal
    collateral: Decimal
    used_margin: Decimal
    available_margin: Decimal
    positions: tuple[Position, ...] = ()
    pending_orders: tuple[PendingOrder, ...] = ()
    reconciled: bool = True
    mode: Mode = Mode.NORMAL
    reconciliation_differences: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class DecisionInput:
    decision_at: datetime
    config: RiskConfig
    instruments: tuple[InstrumentSpec, ...]
    markets: tuple[MarketSnapshot, ...]
    signal: StrategySignal | None
    account: AccountSnapshot
    risk: RiskSnapshot | None = None
    forecast: ForecastBundle | None = None

    @property
    def fingerprint(self) -> str:
        return fingerprint(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetPortfolio:
    decision_id: str
    decision_at: datetime
    input_fingerprint: str
    config_version: str
    target_positions: tuple[Position, ...]
    current_gross_exposure: Decimal | None = None
    current_net_exposure: Decimal | None = None
    target_gross_exposure: Decimal | None = None
    target_net_exposure: Decimal | None = None
    reasons: tuple[str, ...] = ()
    mode: Mode = Mode.NORMAL


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderIntent:
    decision_id: str
    order_intent_id: str
    product: Product
    side: Side
    quantity: Decimal
    limit_price: Decimal
    reduce_only: bool
    created_at: datetime
    expires_at: datetime

    @property
    def digest(self) -> str:
        return fingerprint(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanResult:
    target: TargetPortfolio
    intents: tuple[OrderIntent, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskDecision:
    verdict: Verdict
    reasons: tuple[str, ...]
    decision_id: str
    order_intent_id: str
    order_digest: str
    snapshot_fingerprint: str
    config_version: str
    rule_versions: tuple[str, ...]
    approved_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderUpdate:
    event_id: str
    order_intent_id: str
    decision_id: str
    product: Product
    status: OrderStatus
    remaining_quantity: Decimal
    event_at: datetime
    booked_at: datetime
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class FillEvent:
    event_id: str
    order_intent_id: str
    decision_id: str
    product: Product
    side: Side
    quantity: Decimal
    price: Decimal
    fee: Decimal
    event_at: datetime
    booked_at: datetime
    fee_currency: str = "USDT"


@dataclass(frozen=True, slots=True, kw_only=True)
class FundingEvent:
    event_id: str
    effective_at: datetime
    booked_at: datetime
    mark: Decimal
    rate: Decimal
    product: Product = Product.PERP


@dataclass(frozen=True, slots=True, kw_only=True)
class LiquidationEvent:
    event_id: str
    effective_at: datetime
    booked_at: datetime
    mark: Decimal | None
    status: str
    quantity: Decimal
    reason: str
    fee: Decimal = ZERO
    product: Product = Product.PERP
    position_equity: Decimal | None = None
    maintenance_margin: Decimal | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class PortfolioState:
    account: AccountSnapshot
    fees_paid: Decimal
    funding_cash_flow: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ScenarioExpected:
    first_spot_quantity: Decimal
    first_perp_quantity: Decimal
    final_equity: Decimal
    total_fills: int


@dataclass(frozen=True, slots=True, kw_only=True)
class Scenario:
    version: str
    config: RiskConfig
    instruments: tuple[InstrumentSpec, ...]
    markets: tuple[MarketSnapshot, ...]
    signals: tuple[StrategySignal, ...]
    risk_snapshots: tuple[RiskSnapshot, ...]
    initial_account: AccountSnapshot
    decision_times: tuple[datetime, ...]
    funding_events: tuple[FundingEvent, ...]
    expected: ScenarioExpected | None = None
    reconciliations: tuple[AccountSnapshot, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class BacktestResult:
    version: str
    input_fingerprint: str
    code_fingerprint: str
    config_fingerprint: str
    plans: tuple[PlanResult, ...]
    approvals: tuple[RiskDecision, ...]
    events: tuple[OrderUpdate | FillEvent | FundingEvent | LiquidationEvent, ...]
    states: tuple[PortfolioState, ...]
    decision_inputs: tuple[DecisionInput, ...] = ()
    max_drawdown: Decimal | None = None
    max_gross_exposure: Decimal | None = None
    max_abs_net_exposure: Decimal | None = None
    total_fees: Decimal = ZERO
    total_funding: Decimal = ZERO
    reconciliation_results: tuple[AccountSnapshot, ...] = ()


def require_utc(value: datetime) -> None:
    if value.utcoffset() != timedelta(0):
        raise ValueError("时间必须带有明确的 UTC 时区")


def to_wire(value: object) -> object:
    """将数据转换为可重复写入 JSON 和取摘要的值。"""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("十进制值必须有限")
        if value.is_zero():
            return "0"
        result = format(value, "f")
        return result.rstrip("0").rstrip(".") if "." in result else result
    if isinstance(value, datetime):
        require_utc(value)
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, StrEnum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: to_wire(getattr(value, field.name)) for field in fields(value)
        }
    if isinstance(value, (tuple, list)):
        return [to_wire(item) for item in value]
    if isinstance(value, dict):
        return {key: to_wire(item) for key, item in value.items()}
    if value is None or type(value) in (str, int, bool):
        return value
    raise TypeError(f"无可序列化的契约类型: {type(value).__name__}")


def fingerprint(value: object) -> str:
    payload = json.dumps(
        to_wire(value), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _from_wire(value: object, annotation: type, path: str) -> object:
    if get_origin(annotation) is UnionType:
        branches = get_args(annotation)
        if value is None and type(None) in branches:
            return None
        for branch in branches:
            try:
                return _from_wire(value, branch, path)
            except ValueError:
                continue
        raise ValueError(f"{path} 不匹配任何允许的数据结构")
    if get_origin(annotation) is tuple:
        if not isinstance(value, list):
            raise ValueError(f"{path} 需要数组")
        item_type = get_args(annotation)[0]
        return tuple(
            _from_wire(item, item_type, f"{path}[{index}]")
            for index, item in enumerate(value)
        )
    if is_dataclass(annotation):
        if not isinstance(value, dict):
            raise ValueError(f"{path} 需要对象")
        expected = get_type_hints(annotation)
        unknown = value.keys() - expected.keys()
        if unknown:
            raise ValueError(f"{path} 有未知字段 {sorted(unknown)}")
        required = {
            field.name
            for field in fields(annotation)
            if field.default is MISSING and field.default_factory is MISSING
        }
        missing = required - value.keys()
        if missing:
            raise ValueError(f"{path} 缺少字段 {sorted(missing)}")
        return annotation(
            **{
                name: _from_wire(item, expected[name], f"{path}.{name}")
                for name, item in value.items()
            }
        )
    if annotation is Decimal:
        if not isinstance(value, str) or DECIMAL_PATTERN.fullmatch(value) is None:
            raise ValueError(f"{path} 需要十进制字符串")
        try:
            decimal = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError(f"{path} 不是有效的十进制字符串") from exc
        return decimal
    if annotation is datetime:
        if not isinstance(value, str) or UTC_PATTERN.fullmatch(value) is None:
            raise ValueError(f"{path} 需要以 Z 结尾的 UTC 时间")
        try:
            return datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{path} 不是有效的 UTC 时间") from exc
    if isinstance(annotation, type) and issubclass(annotation, StrEnum):
        try:
            return annotation(value)
        except ValueError as exc:
            raise ValueError(f"{path} 超出允许值") from exc
    if type(value) is annotation:
        return value
    raise ValueError(f"{path} 需要 {annotation.__name__}")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = {}
    for name, value in pairs:
        if name in values:
            raise ValueError(f"JSON 对象重复定义字段 {name}")
        values[name] = value
    return values


def load_scenario(path: str | Path) -> Scenario:
    with Path(path).open(encoding="utf-8") as source:
        wire = json.load(source, object_pairs_hook=_unique_object)
    scenario = cast(Scenario, _from_wire(wire, Scenario, "scenario"))
    if scenario.version != SCHEMA_VERSION:
        raise ValueError(f"不支持的契约版本: {scenario.version}")
    return scenario
