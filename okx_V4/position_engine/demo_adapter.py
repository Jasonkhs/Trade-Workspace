"""OKX Demo 只读响应到 BTC 永续 PME 的严格映射；不发送订单。

两套入口共用同一份映射：
- ``build_demo_decision`` 把调用方注入的只读响应装配成 ``DecisionInput``；
- ``collect_demo_evidence`` 用独立 Demo 客户端补齐盘口、费率与逐仓档位等证据，
  并且在确认 BTC 永续净仓为空时，明确走「空仓开仓预算」路径推导逐仓抵押品
  （OKX 没有为逐仓空仓提供独立的抵押品接口，推导值与余额快照同源，新鲜度由
  观测时间保证，且不超过实际可用资金与预算上限）。

OKX 的 balance/position/order 的 ``uTime`` 是状态最近变更时间，不是观测时间；
需要按「观测新鲜度」判定的实盘路径把 ``metadata_freshness`` 设为 ``observation``，
此时 ``uTime`` 只要求不晚于观测与决策时点，快照新鲜度由 ``ObservedRows.observed_at``
承担。行情（盘口/标记价）的 ``ts`` 始终按交易所事件时间校验。缺省 ``event`` 保持
原有严格行为。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from hashlib import sha256
from json import dumps

from .pme.contracts import (
    AccountSnapshot,
    DecisionInput,
    Direction,
    InstrumentSpec,
    MarginTier,
    MarketSnapshot,
    OrderStatus,
    PendingOrder,
    Position,
    Product,
    RiskConfig,
    Side,
    StrategySignal,
)

OKX_BTC_SWAP = "BTC-USDT-SWAP"
OKX_INST_FAMILY = "BTC-USDT"
POSITION_TIERS_PATH = "/api/v5/public/position-tiers"
LEVERAGE_INFO_PATH = "/api/v5/account/leverage-info"
MAX_SIZE_PATH = "/api/v5/account/max-size"
ALGO_ORDERS_PATH = "/api/v5/trade/orders-algo-pending"
MAX_TAKER_FEE = Decimal("0.001")
MAX_REPORTED_LEVERAGE = 200
METADATA_EVENT = "event"
METADATA_OBSERVATION = "observation"
METADATA_FRESHNESS = (METADATA_EVENT, METADATA_OBSERVATION)


class SnapshotRejected(ValueError):
    """所需 OKX 事实缺失、过时或互相矛盾。"""


@dataclass(frozen=True, slots=True)
class ObservedRows:
    """一次只读响应及本机完成接收的 UTC 时点。"""

    rows: list[dict]
    observed_at: datetime


def _utc_now(now):
    if now is None:
        return datetime.now(timezone.utc)
    if (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() != timedelta(0)
    ):
        raise SnapshotRejected("invalid_observation_time")
    return now


def _clock(now):
    """返回观测时钟：缺省逐步取真实 UTC，测试可注入固定时点。"""
    if now is None:
        return lambda: datetime.now(timezone.utc)
    fixed = _utc_now(now)
    return lambda: fixed


def _stamp(name, rows, clock):
    if not isinstance(rows, list):
        raise SnapshotRejected(f"invalid_{name}_rows")
    observed = clock()
    if observed.tzinfo is None or observed.utcoffset() != timedelta(0):
        raise SnapshotRejected(f"invalid_{name}_observation_time")
    return ObservedRows(rows, observed)


def _client_read(client, method_name, *, args=(), kwargs=None, missing):
    method = getattr(client, method_name, None)
    if callable(method):
        return method(*args, **(kwargs or {}))
    raise SnapshotRejected(f"missing_{missing}")


def _generic_read(client, path, params, *, missing, private=False):
    request = getattr(client, "_request", None)
    if not callable(request):
        raise SnapshotRejected(f"missing_{missing}")
    return request("GET", path, params=params, private=private)


def _read_book(client):
    return _client_read(
        client, "books", args=(OKX_BTC_SWAP,), kwargs={"depth": 5}, missing="book"
    )


def _read_fee(client):
    return _client_read(client, "trade_fee", args=(OKX_INST_FAMILY,), missing="fee")


def _read_margin_tiers(client):
    method = getattr(client, "position_tiers", None)
    if callable(method):
        return method(OKX_INST_FAMILY)
    return _generic_read(
        client,
        POSITION_TIERS_PATH,
        {"instType": "SWAP", "tdMode": "isolated", "instFamily": OKX_INST_FAMILY},
        missing="margin_tiers",
    )


def _read_leverage(client):
    method = getattr(client, "leverage_info", None)
    if callable(method):
        return method(OKX_BTC_SWAP, mgn_mode="isolated")
    return _generic_read(
        client,
        LEVERAGE_INFO_PATH,
        {"instId": OKX_BTC_SWAP, "mgnMode": "isolated"},
        missing="leverage_info",
        private=True,
    )


def _read_max_size(client):
    method = getattr(client, "max_size", None)
    if callable(method):
        return method(OKX_BTC_SWAP, "isolated")
    return _generic_read(
        client,
        MAX_SIZE_PATH,
        {"instId": OKX_BTC_SWAP, "tdMode": "isolated"},
        missing="max_size",
        private=True,
    )


def _read_algo_orders(client):
    method = getattr(client, "pending_algo_orders", None)
    if callable(method):
        return method()
    return _generic_read(
        client,
        ALGO_ORDERS_PATH,
        {"ordType": "conditional"},
        missing="pending_algo_orders",
        private=True,
    )


def collect_demo_evidence(
    client,
    *,
    book=None,
    fee=None,
    margin_tiers=None,
    isolated_collateral=None,
    now=None,
    budget_cap=None,
    max_age_seconds=None,
):
    """用独立 Demo 客户端采集全部只读证据，不发送任何订单。

    盘口、费率与逐仓档位可由调用方以 ``ObservedRows`` 注入（便于回放与测试），
    否则用客户端只读接口采集。``isolated_collateral`` 缺省时必须提供 ``budget_cap``
    与 ``max_age_seconds``：只有在确认 BTC 永续净仓为空时，才按空仓开仓预算路径
    从余额推导逐仓抵押品。
    """
    if getattr(client, "demo", False) is not True:
        raise SnapshotRejected("demo_client_required")
    clock = _clock(now)
    evidence = {}
    calls = {
        "account_config": lambda: client.account_config(),
        "balance": lambda: client.balance("USDT"),
        "positions": lambda: client.positions("SWAP"),
        "pending_orders": lambda: client.pending_orders("SWAP"),
        "public_instrument": lambda: client.instruments("SWAP", OKX_BTC_SWAP),
        "account_instrument": lambda: client.account_instruments("SWAP", OKX_BTC_SWAP),
        "mark": lambda: client.mark_price(OKX_BTC_SWAP),
    }
    for name, call in calls.items():
        evidence[name] = _stamp(name, call(), clock)
    for name, supplied, reader in (
        ("book", book, _read_book),
        ("fee", fee, _read_fee),
        ("margin_tiers", margin_tiers, _read_margin_tiers),
    ):
        if supplied is not None:
            if not isinstance(supplied, ObservedRows) or not isinstance(
                supplied.rows, list
            ):
                raise SnapshotRejected(f"missing_{name}")
            evidence[name] = supplied
            continue
        evidence[name] = _stamp(name, reader(client), clock)
    if isolated_collateral is not None:
        if not isinstance(isolated_collateral, ObservedRows) or not isinstance(
            isolated_collateral.rows, list
        ):
            raise SnapshotRejected("missing_isolated_collateral")
        evidence["isolated_collateral"] = isolated_collateral
    else:
        if budget_cap is None or max_age_seconds is None:
            raise SnapshotRejected("missing_isolated_collateral")
        evidence["isolated_collateral"] = derive_flat_isolated_collateral(
            evidence=evidence,
            decision_at=observed_decision_time(evidence),
            max_age=timedelta(seconds=max_age_seconds),
            budget_cap=budget_cap,
        )
    return evidence


def observed_decision_time(evidence: dict[str, ObservedRows]) -> datetime:
    """这批证据里最晚的观测时点；决策时点必须不早于它。"""
    observed = [
        source.observed_at
        for source in evidence.values()
        if isinstance(source, ObservedRows)
    ]
    if not observed:
        raise SnapshotRejected("missing_evidence")
    return max(observed)


def require_flat_net_position(*, evidence, decision_at, max_age) -> None:
    """只允许 BTC 永续净持仓逐仓为空：任何非零净仓都拒绝开仓预算路径。"""
    rows, _ = _many(evidence, "positions", decision_at, max_age)
    for row in rows:
        if row.get("instId") != OKX_BTC_SWAP or row.get("posSide") != "net":
            raise SnapshotRejected("unmapped_position")
        if row.get("mgnMode") != "isolated":
            raise SnapshotRejected("position_margin_mode_mismatch")
        try:
            quantity = Decimal(str(row.get("pos")))
        except (InvalidOperation, TypeError) as exc:
            raise SnapshotRejected("invalid_position") from exc
        if not quantity.is_finite():
            raise SnapshotRejected("invalid_position")
        if quantity != 0:
            raise SnapshotRejected("position_not_flat")
    return None


def require_no_pending_orders(*, evidence, decision_at, max_age) -> None:
    """开仓前必须没有普通挂单，任何残留挂单都拒绝。"""
    rows, _ = _many(evidence, "pending_orders", decision_at, max_age)
    if rows:
        raise SnapshotRejected("pending_orders_present")
    return None


def demo_entry_budget(*, evidence, decision_at, max_age, budget_cap) -> Decimal:
    """空仓开仓预算：可用 USDT 与预算上限的较小者，不能凭空放大。"""
    if not isinstance(budget_cap, Decimal) or not budget_cap.is_finite() or budget_cap <= 0:
        raise SnapshotRejected("invalid_budget_cap")
    balance, balance_at, detail = _balance_detail(evidence, decision_at, max_age)
    _not_future(balance, "uTime", balance_at, decision_at, "balance")
    available = _number(detail, "availBal")
    budget = min(available, budget_cap)
    if budget <= 0:
        raise SnapshotRejected("no_available_demo_budget")
    return budget


def derive_flat_isolated_collateral(
    *, evidence, decision_at, max_age, budget_cap
) -> ObservedRows:
    """空仓开仓预算路径：没有逐仓抵押品接口时，用余额推导可核验的抵押品。

    只在净仓为空时使用；有持仓时逐仓抵押品必须来自交易所专属来源。
    推导结果与余额快照同源，事件时间取余额观测时点，新鲜度仍按观测时间校验。
    """
    require_flat_net_position(
        evidence=evidence, decision_at=decision_at, max_age=max_age
    )
    budget = demo_entry_budget(
        evidence=evidence, decision_at=decision_at, max_age=max_age, budget_cap=budget_cap
    )
    _, balance_at, _ = _balance_detail(evidence, decision_at, max_age)
    return ObservedRows(
        [
            {
                "instId": OKX_BTC_SWAP,
                "ts": str(int(balance_at.timestamp() * 1000)),
                "isolatedEquity": format(budget, "f"),
                "usedMargin": "0",
                "availableMargin": format(budget, "f"),
                "derivedFrom": "flat_position_budget",
            }
        ],
        balance_at,
    )


def read_isolated_leverage(client, *, now=None) -> tuple[int, ObservedRows]:
    """读取真实逐仓杠杆设置；Demo 只按交易所上限校验，不额外叠加 30 倍。"""
    rows = _read_leverage(client)
    observed = _clock(now)()
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise SnapshotRejected("leverage_info_mismatch")
    row = rows[0]
    if (
        row.get("instId") != OKX_BTC_SWAP
        or row.get("mgnMode") != "isolated"
        or row.get("posSide") not in (None, "net")
    ):
        raise SnapshotRejected("leverage_info_mismatch")
    number = _number(row, "lever", positive=True)
    if number != number.to_integral_value():
        raise SnapshotRejected("invalid_leverage")
    leverage = int(number)
    if leverage > MAX_REPORTED_LEVERAGE:
        raise SnapshotRejected("invalid_leverage")
    return leverage, ObservedRows([dict(row)], observed)


def require_max_size(client, intent) -> Decimal:
    """用 account/max-size 校验最终下单数量的交易所容量上限。"""
    rows = _read_max_size(client)
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise SnapshotRejected("max_size_mismatch")
    row = rows[0]
    if row.get("instId") != OKX_BTC_SWAP:
        raise SnapshotRejected("max_size_mismatch")
    capacity = _number(row, "maxBuy" if intent.side is Side.BUY else "maxSell")
    if intent.quantity > capacity:
        raise SnapshotRejected("max_size_exceeded")
    return capacity


def require_no_algo_orders(client) -> None:
    """开仓前必须没有条件单，避免与既有止损/止盈单叠加。"""
    rows = _read_algo_orders(client)
    if not isinstance(rows, list):
        raise SnapshotRejected("invalid_pending_algo_rows")
    if rows:
        raise SnapshotRejected("pending_algo_orders_present")
    return None


def observed_top_of_book(*, evidence, decision_at, max_age):
    """最新盘口买一/卖一及数量；事件时间必须接近决策时点。"""
    book, book_at = _one(evidence, "book", decision_at, max_age)
    book_event = _event_time(book, "ts", book_at, decision_at, max_age, "book")
    try:
        bid, bid_size = Decimal(book["bids"][0][0]), Decimal(book["bids"][0][1])
        ask, ask_size = Decimal(book["asks"][0][0]), Decimal(book["asks"][0][1])
    except (KeyError, IndexError, TypeError, InvalidOperation) as exc:
        raise SnapshotRejected("invalid_book_levels") from exc
    if (
        not all(x.is_finite() and x > 0 for x in (bid, ask, bid_size, ask_size))
        or bid > ask
    ):
        raise SnapshotRejected("invalid_book_levels")
    return bid, ask, bid_size, ask_size, book_event, book_at


def observed_mark_price(*, evidence, decision_at, max_age):
    """最新标记价及其交易所事件时间。"""
    mark_row, mark_at = _one(evidence, "mark", decision_at, max_age)
    mark_event = _event_time(
        mark_row, "ts", mark_at, decision_at, max_age, "mark"
    )
    if mark_row.get("instId") != OKX_BTC_SWAP:
        raise SnapshotRejected("mark_instrument_mismatch")
    return _number(mark_row, "markPx", positive=True), mark_event, mark_at


def observed_price_tick(*, evidence, decision_at, max_age) -> Decimal:
    """公共合约规则里的价格步长，用于止损价取整。"""
    public, _ = _one(evidence, "public_instrument", decision_at, max_age)
    if public.get("instId") != OKX_BTC_SWAP:
        raise SnapshotRejected("instrument_mismatch")
    return _number(public, "tickSz", positive=True)


def observed_min_quantity(*, evidence, decision_at, max_age) -> Decimal:
    """公共合约规则里的最小可成交数量（张），用于判断盘口流动性是否够下一手。"""
    public, _ = _one(evidence, "public_instrument", decision_at, max_age)
    if public.get("instId") != OKX_BTC_SWAP:
        raise SnapshotRejected("instrument_mismatch")
    return _number(public, "minSz", positive=True)


def observed_taker_fee(
    *,
    evidence,
    decision_at,
    max_age,
    metadata_freshness=METADATA_EVENT,
) -> Decimal:
    """按合约 groupId 匹配费率组的真实吃单费率（正数）。"""
    public, _ = _one(evidence, "public_instrument", decision_at, max_age)
    group_id = public.get("groupId")
    if not isinstance(group_id, str) or not group_id:
        raise SnapshotRejected("missing_instrument_group_id")
    return _fee_rate(evidence, group_id, decision_at, max_age, metadata_freshness)


def _fee_rate(evidence, group_id, decision_at, max_age, metadata_freshness):
    fee_row, fee_at = _one(evidence, "fee", decision_at, max_age)
    if fee_row.get("instType") != "SWAP":
        raise SnapshotRejected("fee_instrument_type_mismatch")
    # 费率接口不保证带事件时间；按观测判定时只在字段存在时要求不晚于决策时点。
    if "ts" in fee_row or metadata_freshness == METADATA_EVENT:
        _event_time(
            fee_row, "ts", fee_at, decision_at, max_age, "fee", metadata_freshness
        )
    groups = fee_row.get("feeGroup")
    if not isinstance(groups, list) or any(
        not isinstance(item, dict) for item in groups
    ):
        raise SnapshotRejected("invalid_fee_groups")
    matching = [item for item in groups if item.get("groupId") == group_id]
    if len(matching) != 1:
        raise SnapshotRejected("fee_group_not_unique")
    try:
        taker = Decimal(str(matching[0]["taker"]))
    except (KeyError, InvalidOperation, TypeError) as exc:
        raise SnapshotRejected("invalid_taker_fee") from exc
    if not taker.is_finite() or taker >= 0:
        raise SnapshotRejected("invalid_taker_fee")
    rate = -taker
    if rate > MAX_TAKER_FEE:
        raise SnapshotRejected("invalid_taker_fee")
    return rate


def _balance_detail(evidence, decision_at, max_age):
    balance, balance_at = _one(evidence, "balance", decision_at, max_age)
    details = balance.get("details")
    if (
        not isinstance(details, list)
        or len(details) != 1
        or not isinstance(details[0], dict)
        or details[0].get("ccy") != "USDT"
    ):
        raise SnapshotRejected("unsupported_account_assets")
    return balance, balance_at, details[0]


def _number(row, key, *, positive=False):
    try:
        value = Decimal(str(row[key]))
    except (KeyError, InvalidOperation, TypeError) as exc:
        raise SnapshotRejected(f"invalid_{key}") from exc
    if (
        not value.is_finite()
        or (positive and value <= 0)
        or (not positive and value < 0)
    ):
        raise SnapshotRejected(f"invalid_{key}")
    return value


def _time_ms(value, name):
    try:
        number = int(value)
        if number <= 0:
            raise ValueError
        return datetime.fromtimestamp(number / 1000, tz=timezone.utc)
    except (ValueError, TypeError, OverflowError) as exc:
        raise SnapshotRejected(f"invalid_{name}_timestamp") from exc


def _one(evidence, key, at, max_age):
    source = evidence.get(key)
    if not isinstance(source, ObservedRows):
        raise SnapshotRejected(f"missing_{key}")
    observed = source.observed_at
    if observed.tzinfo is None or observed.utcoffset() != timedelta(0):
        raise SnapshotRejected(f"invalid_{key}_observation_time")
    if observed > at or at - observed > max_age:
        raise SnapshotRejected(f"stale_{key}")
    if (
        not isinstance(source.rows, list)
        or len(source.rows) != 1
        or not isinstance(source.rows[0], dict)
    ):
        raise SnapshotRejected(f"invalid_{key}_rows")
    return source.rows[0], observed


def _many(evidence, key, at, max_age):
    source = evidence.get(key)
    if not isinstance(source, ObservedRows) or not isinstance(source.rows, list):
        raise SnapshotRejected(f"missing_{key}")
    observed = source.observed_at
    if (
        observed.tzinfo is None
        or observed.utcoffset() != timedelta(0)
        or observed > at
        or at - observed > max_age
    ):
        raise SnapshotRejected(f"stale_{key}")
    if any(not isinstance(row, dict) for row in source.rows):
        raise SnapshotRejected(f"invalid_{key}_rows")
    return source.rows, observed


def _event_time(
    row, key, observed, at, max_age, source, metadata_freshness=METADATA_EVENT
):
    """交易所事件时间：不允许晚于观测/决策时点；event 模式还要求足够新。"""
    event = _time_ms(row.get(key), source)
    if event > observed or event > at:
        raise SnapshotRejected(f"stale_{source}_event")
    if metadata_freshness == METADATA_OBSERVATION:
        return event
    if at - event > max_age:
        raise SnapshotRejected(f"stale_{source}_event")
    return event


def _not_future(row, key, observed, at, source):
    """状态型时间戳（如余额 uTime）只要求不晚于观测与决策时点。"""
    event = _time_ms(row.get(key), source)
    if event > observed or event > at:
        raise SnapshotRejected(f"stale_{source}_event")
    return event


def _tier_matches(row) -> bool:
    """逐仓档位按 instFamily 返回时 instId 可能为空，两种写法都接受。"""
    instrument = row.get("instId")
    if instrument == OKX_BTC_SWAP:
        return True
    if instrument not in (None, ""):
        return False
    return OKX_INST_FAMILY in {row.get("instFamily"), row.get("uly")}


def build_demo_decision(
    evidence: dict[str, ObservedRows],
    *,
    decision_at: datetime,
    config: RiskConfig,
    signal: StrategySignal,
    budget_cap: Decimal | None = None,
    metadata_freshness: str = METADATA_EVENT,
) -> DecisionInput:
    """从经时间戳包装的 OKX 原始响应构造决策，任何缺口均拒绝。

    evidence 键：account_config、balance、positions、pending_orders、
    public_instrument、account_instrument、book、mark、fee、margin_tiers、
    isolated_collateral。逐仓抵押品必须来自可核验的 BTC 逐仓专属来源，或由
    ``derive_flat_isolated_collateral`` 的空仓开仓预算路径推导。

    ``budget_cap`` 非空时把可投放预算封顶在该额度内，并要求逐仓抵押品不超过
    预算上限与实际可用资金（供 Demo 单笔开仓预算使用）。
    """
    if decision_at.tzinfo is None or decision_at.utcoffset() != timedelta(0):
        raise SnapshotRejected("decision_time_not_utc")
    if metadata_freshness not in METADATA_FRESHNESS:
        raise SnapshotRejected("invalid_metadata_freshness")
    if config.venue != "OKX" or config.margin_mode != "isolated":
        raise SnapshotRejected("unsupported_config")
    max_age = timedelta(seconds=config.max_market_age_seconds)
    if max_age <= timedelta(0):
        raise SnapshotRejected("invalid_max_age")
    account_config, _ = _one(evidence, "account_config", decision_at, max_age)
    if account_config.get("posMode") != "net_mode":
        raise SnapshotRejected("account_position_mode_mismatch")
    public, public_at = _one(evidence, "public_instrument", decision_at, max_age)
    private, _ = _one(evidence, "account_instrument", decision_at, max_age)
    fields = (
        "instId",
        "ctType",
        "settleCcy",
        "ctValCcy",
        "ctVal",
        "lotSz",
        "minSz",
        "tickSz",
    )
    if (
        any(public.get(key) != private.get(key) for key in fields)
        or public.get("instId") != OKX_BTC_SWAP
        or public.get("state") != "live"
        or private.get("state") != "live"
        or public.get("ctType") != "linear"
        or public.get("settleCcy") != "USDT"
        or public.get("ctValCcy") != "BTC"
    ):
        raise SnapshotRejected("instrument_mismatch")
    multiplier = _number(public, "ctVal", positive=True)
    step = _number(public, "lotSz", positive=True)
    minimum = _number(public, "minSz", positive=True)
    tick = _number(public, "tickSz", positive=True)
    group_id = public.get("groupId")
    if not isinstance(group_id, str) or not group_id:
        raise SnapshotRejected("missing_instrument_group_id")
    bid, ask, bid_size, ask_size, book_event, book_at = observed_top_of_book(
        evidence=evidence, decision_at=decision_at, max_age=max_age
    )
    book_row, _ = _one(evidence, "book", decision_at, max_age)
    mark_price, mark_event, mark_at = observed_mark_price(
        evidence=evidence, decision_at=decision_at, max_age=max_age
    )
    if abs((book_event - mark_event).total_seconds()) > config.max_market_age_seconds:
        raise SnapshotRejected("book_mark_time_mismatch")
    taker_rate = _fee_rate(evidence, group_id, decision_at, max_age, metadata_freshness)
    if taker_rate != config.fee_rate:
        raise SnapshotRejected("fee_config_mismatch")
    tier_source = evidence.get("margin_tiers")
    if (
        not isinstance(tier_source, ObservedRows)
        or not isinstance(tier_source.rows, list)
        or not tier_source.rows
    ):
        raise SnapshotRejected("missing_margin_tiers")
    if (
        not isinstance(tier_source.observed_at, datetime)
        or tier_source.observed_at.tzinfo is None
        or tier_source.observed_at.utcoffset() != timedelta(0)
        or tier_source.observed_at > decision_at
        or decision_at - tier_source.observed_at > max_age
    ):
        raise SnapshotRejected("stale_margin_tiers")
    tiers = []
    previous_max_contracts = Decimal(0)
    for row in tier_source.rows:
        if not isinstance(row, dict):
            raise SnapshotRejected("invalid_margin_tier_row")
        if not _tier_matches(row):
            raise SnapshotRejected("tier_instrument_mismatch")
        max_contracts = _number(row, "maxSz", positive=True)
        if max_contracts <= previous_max_contracts:
            raise SnapshotRejected("nonincreasing_margin_tiers")
        previous_max_contracts = max_contracts
        leverage_number = _number(row, "maxLever", positive=True)
        # 实测高编号档位的 maxLever 带小数；向下取整只收紧档位上限，绝不放大杠杆。
        leverage = int(leverage_number.to_integral_value(rounding=ROUND_FLOOR))
        maintenance = _number(row, "mmr")
        if maintenance >= 1 or leverage < 1:
            raise SnapshotRejected("invalid_margin_tier")
        tiers.append(
            MarginTier(
                max_notional=max_contracts * multiplier * mark_price,
                max_leverage=leverage,
                maintenance_rate=maintenance,
            )
        )
    if not any(tier.max_leverage >= config.configured_perp_leverage for tier in tiers):
        raise SnapshotRejected("leverage_exceeds_tiers")
    balance, balance_at, detail = _balance_detail(
        evidence, decision_at, max_age
    )
    balance_event = _event_time(
        balance, "uTime", balance_at, decision_at, max_age, "balance", metadata_freshness
    )
    equity_raw = _number(detail, "eq", positive=True)
    cash_raw = _number(detail, "availBal")
    if budget_cap is not None:
        if (
            not isinstance(budget_cap, Decimal)
            or not budget_cap.is_finite()
            or budget_cap <= 0
        ):
            raise SnapshotRejected("invalid_budget_cap")
        budget = min(cash_raw, budget_cap)
        if budget <= 0:
            raise SnapshotRejected("no_available_demo_budget")
        equity = min(equity_raw, budget)
        cash = budget
    else:
        equity, cash = equity_raw, cash_raw
    isolated, isolated_at = _one(evidence, "isolated_collateral", decision_at, max_age)
    _event_time(
        isolated,
        "ts",
        isolated_at,
        decision_at,
        max_age,
        "isolated_collateral",
        metadata_freshness,
    )
    if isolated.get("instId") != OKX_BTC_SWAP:
        raise SnapshotRejected("isolated_collateral_instrument_mismatch")
    collateral = _number(isolated, "isolatedEquity", positive=True)
    used_margin = _number(isolated, "usedMargin")
    available_margin = _number(isolated, "availableMargin")
    if used_margin + available_margin > collateral:
        raise SnapshotRejected("inconsistent_margin_balance")
    if budget_cap is not None:
        if collateral > budget_cap or available_margin > budget_cap:
            raise SnapshotRejected("collateral_exceeds_budget_cap")
        if used_margin != 0:
            raise SnapshotRejected("isolated_margin_not_flat")
        if available_margin > cash_raw or collateral > cash_raw:
            raise SnapshotRejected("collateral_exceeds_available_cash")
    # 首档裁剪：实测 99 档中只有第一档（100x）用于覆盖校验与杠杆上限；
    # 更高档位杠杆更低，仍逐档参与风险匹配。
    if tiers[0].max_notional < equity * config.max_gross_exposure:
        raise SnapshotRejected("insufficient_margin_tier_coverage")
    position_rows, positions_at = _many(evidence, "positions", decision_at, max_age)
    pending_rows, pending_at = _many(evidence, "pending_orders", decision_at, max_age)
    positions = []
    if len(position_rows) > 1:
        raise SnapshotRejected("duplicate_net_position")
    for row in position_rows:
        if row.get("instId") != OKX_BTC_SWAP or row.get("posSide") != "net":
            raise SnapshotRejected("unmapped_position")
        if row.get("mgnMode") != "isolated":
            raise SnapshotRejected("position_margin_mode_mismatch")
        _event_time(
            row,
            "uTime",
            positions_at,
            decision_at,
            max_age,
            "position",
            metadata_freshness,
        )
        try:
            qty = Decimal(str(row.get("pos")))
        except (InvalidOperation, TypeError) as exc:
            raise SnapshotRejected("invalid_position") from exc
        if not qty.is_finite():
            raise SnapshotRejected("invalid_position")
        positions.append(
            Position(
                product=Product.PERP, quantity=qty, average_entry=_number(row, "avgPx")
            )
        )
    pending = []
    for row in pending_rows:
        if row.get("instId") != OKX_BTC_SWAP or row.get("state") not in {
            "live",
            "partially_filled",
        }:
            raise SnapshotRejected("unmapped_pending_order")
        _event_time(
            row,
            "uTime",
            pending_at,
            decision_at,
            max_age,
            "order",
            metadata_freshness,
        )
        if row.get("side") not in {"buy", "sell"} or row.get("ordType") != "limit":
            raise SnapshotRejected("unsupported_pending_order")
        if row.get("tdMode") != "isolated" or row.get("posSide") != "net":
            raise SnapshotRejected("pending_margin_or_position_mode_mismatch")
        remaining = _number(row, "sz", positive=True) - _number(row, "accFillSz")
        if remaining <= 0 or not (row.get("clOrdId") or row.get("ordId")):
            raise SnapshotRejected("invalid_pending_remaining_or_id")
        pending.append(
            PendingOrder(
                order_intent_id=str(row.get("clOrdId") or row.get("ordId")),
                product=Product.PERP,
                side=Side(row["side"]),
                remaining_quantity=remaining,
                limit_price=_number(row, "px", positive=True),
                status=OrderStatus.PARTIAL
                if row["state"] == "partially_filled"
                else OrderStatus.ACCEPTED,
            )
        )
    rule_version = sha256(dumps(public, sort_keys=True).encode()).hexdigest()[:12]
    instrument = InstrumentSpec(
        product=Product.PERP,
        rule_version=rule_version,
        available_at=public_at,
        effective_at=public_at,
        contract_multiplier=multiplier,
        price_tick=tick,
        quantity_step=step,
        min_notional=minimum * multiplier * mark_price,
        margin_mode="isolated",
        margin_tiers=tuple(tiers),
    )
    if signal.direction is Direction.LONG:
        # 空仓单向 FOK：买入只吃卖一，可用量取 ask_size。
        liquidity = ask_size
    elif signal.direction is Direction.SHORT:
        # 卖出只吃买一，可用量取 bid_size。
        liquidity = bid_size
    else:
        liquidity = min(bid_size, ask_size)
    market = MarketSnapshot(
        snapshot_id=f"okx-book-{book_row['ts']}",
        product=Product.PERP,
        event_at=book_event,
        available_at=book_at,
        bid=bid,
        ask=ask,
        mark=mark_price,
        index=None,
        liquidity=liquidity,
        availability_source="okx_rest_observed",
    )
    account = AccountSnapshot(
        snapshot_id=f"okx-balance-{balance['uTime']}",
        event_at=balance_event,
        available_at=balance_at,
        equity=equity,
        cash=cash,
        collateral=collateral,
        used_margin=used_margin,
        available_margin=available_margin,
        positions=tuple(positions),
        pending_orders=tuple(pending),
    )
    return DecisionInput(
        decision_at=decision_at,
        config=config,
        instruments=(instrument,),
        markets=(market,),
        signal=signal,
        account=account,
    )
