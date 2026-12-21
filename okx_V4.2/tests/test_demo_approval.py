"""Demo 单笔开仓审批的离线行为（固定假响应，不联网、不下单）。

假客户端按实测字段构造：net_mode、acctLv=2、USDT availBal=eq=5000.0025、
余额 uTime 很旧、feeGroup=[{groupId: "4", taker: "-0.0005"}]、合约
ctVal=0.01/ctMult=1/lotSz=0.01/tickSz=0.01、leverage-info lever=1 逐仓、
max-size maxBuy=10.47/maxSell=10.52、持仓/挂单/条件单为空、position-tiers 99 档首档 100x。
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from execution.demo_approval import (
    BUDGET_CAP_USDT,
    CONFIG_VERSION,
    DEFAULT_RISK_PATH,
    SIGNAL_WINDOW_SECONDS,
    DemoApprovalDenied,
    DemoLiquidityPending,
    _entry_config,
    approve_demo_entry,
    load_risk_limits,
)
from position_engine.demo_adapter import SnapshotRejected
from position_engine.pme.contracts import Product, Side, Verdict

NOW = datetime(2026, 12, 12, 12, 2, 0, tzinfo=timezone.utc)
NOW_MS = int(NOW.timestamp() * 1000)
HOUR_MS = 3_600_000
BAR_TS = int(NOW.timestamp() * 1000) // HOUR_MS * HOUR_MS - HOUR_MS
BAR_CLOSE = datetime.fromtimestamp((BAR_TS + HOUR_MS) / 1000, tz=timezone.utc)
MARK = "50000"
BID = "49999.99"
ASK = "50000.01"
CT_VAL = "0.01"
LOT = "0.01"
TICK = "0.01"
AVATAR = "5000.002484503196"


def _rule():
    return {
        "instId": "BTC-USDT-SWAP",
        "groupId": "4",
        "state": "live",
        "ctType": "linear",
        "settleCcy": "USDT",
        "ctValCcy": "BTC",
        "ctVal": CT_VAL,
        "ctMult": "1",
        "lotSz": LOT,
        "minSz": LOT,
        "tickSz": TICK,
    }


def _tiers():
    """99 档，首档 100x；maxSz 严格递增，后面的档位按实测带小数 maxLever。"""
    rows = []
    for index in range(99):
        rows.append(
            {
                "instFamily": "BTC-USDT",
                "instId": "",
                "tdMode": "isolated",
                "tier": str(index + 1),
                "minSz": str(index * 200),
                "maxSz": str((index + 1) * 200),
                "maxLever": "100" if index == 0 else f"{max(1.0, 60 - index * 0.5):.2f}",
                "mmr": f"{0.004 + index * 0.001:.4f}",
            }
        )
    return rows


class FakeDemoClient:
    """只实现只读接口；任何写接口都记为违约。"""

    demo = True

    def __init__(self, **overrides):
        self.balance_rows = [
            {
                # uTime 是余额最近变更时间，可能很旧。
                "uTime": str(NOW_MS - 6 * HOUR_MS),
                "details": [
                    {
                        "ccy": "USDT",
                        "eq": AVATAR,
                        "availBal": AVATAR,
                        "availEq": AVATAR,
                    }
                ],
            }
        ]
        self.positions_rows = []
        self.pending_rows = []
        self.book_rows = [
            {
                "ts": str(NOW_MS),
                "bids": [[BID, "500"]],
                "asks": [[ASK, "500"]],
            }
        ]
        self.mark_rows = [{"instId": "BTC-USDT-SWAP", "ts": str(NOW_MS), "markPx": MARK}]
        self.fee_rows = [
            {
                "instType": "SWAP",
                "instFamily": "BTC-USDT",
                "taker": "",
                "feeGroup": [{"groupId": "4", "taker": "-0.0005"}],
            }
        ]
        self.tier_rows = _tiers()
        self.leverage_rows = [
            {"instId": "BTC-USDT-SWAP", "mgnMode": "isolated", "lever": "1", "posSide": "net"}
        ]
        self.max_size_rows = [
            {"instId": "BTC-USDT-SWAP", "maxBuy": "10.47", "maxSell": "10.52"}
        ]
        self.algo_rows = []
        self.config_rows = [{"posMode": "net_mode", "acctLv": "2"}]
        self.rule = _rule()
        self.account_rule = None
        self.calls = []
        self.writes = []
        self.__dict__.update(overrides)

    # 只读接口
    def account_config(self):
        self.calls.append("account_config")
        return self.config_rows

    def balance(self, _currency):
        self.calls.append("balance")
        return self.balance_rows

    def positions(self, _kind):
        self.calls.append("positions")
        return self.positions_rows

    def pending_orders(self, _kind):
        self.calls.append("pending_orders")
        return self.pending_rows

    def instruments(self, _kind, _instrument):
        self.calls.append("instruments")
        return [self.rule]

    def account_instruments(self, _kind, _instrument):
        self.calls.append("account_instruments")
        return [dict(self.account_rule or self.rule)]

    def mark_price(self, _instrument):
        self.calls.append("mark_price")
        return self.mark_rows

    def books(self, _instrument, depth=5):
        self.calls.append("books")
        return self.book_rows

    def trade_fee(self, _inst_family):
        self.calls.append("trade_fee")
        return self.fee_rows

    def position_tiers(self, _inst_family):
        self.calls.append("position_tiers")
        return self.tier_rows

    def leverage_info(self, _inst_id, mgn_mode="isolated"):
        self.calls.append("leverage_info")
        return self.leverage_rows

    def max_size(self, _inst_id, _td_mode="isolated"):
        self.calls.append("max_size")
        return self.max_size_rows

    def pending_algo_orders(self):
        self.calls.append("pending_algo_orders")
        return self.algo_rows

    # 写接口：只记录，绝不能被调用
    def place_order(self, **_kwargs):
        self.writes.append("place_order")
        raise AssertionError("审批路径不得下单")

    def place_algo_order(self, **_kwargs):
        self.writes.append("place_algo_order")
        raise AssertionError("审批路径不得下单")

    def set_leverage(self, *_args, **_kwargs):
        self.writes.append("set_leverage")
        raise AssertionError("审批路径不得修改杠杆")

    def cancel_order(self, *_args, **_kwargs):
        self.writes.append("cancel_order")
        raise AssertionError("审批路径不得撤单")


def _approve(client=None, side="long", **kwargs):
    client = client or FakeDemoClient()
    return approve_demo_entry(client, side, BAR_TS, now=NOW, **kwargs)


def _risk_per_trade(intent, stop):
    unit = abs(intent.limit_price - stop) + intent.limit_price * (
        Decimal("0.0005") + Decimal("0.0002")
    )
    return intent.quantity * Decimal(CT_VAL) * unit


def test_long_entry_returns_bound_limit_intent():
    client = FakeDemoClient()

    intent, verdict, stop, tick = _approve(client)

    assert intent.product is Product.PERP
    assert intent.side is Side.BUY
    assert intent.reduce_only is False
    assert intent.quantity == Decimal("1.20")
    assert intent.limit_price == Decimal(ASK)
    assert tick == Decimal(TICK)
    assert stop == Decimal("49000.00")
    assert stop < intent.limit_price
    assert intent.created_at == NOW
    assert intent.expires_at == NOW + timedelta(seconds=300)
    assert BAR_CLOSE + timedelta(seconds=SIGNAL_WINDOW_SECONDS) > intent.expires_at
    assert verdict.verdict is Verdict.ALLOW
    assert verdict.order_intent_id == intent.order_intent_id
    assert verdict.order_digest == intent.digest
    assert verdict.expires_at == intent.expires_at
    assert CONFIG_VERSION in verdict.rule_versions
    assert "pme-risk-1" in verdict.rule_versions
    assert client.writes == []
    assert "place_order" not in client.calls


def test_short_entry_stops_above_entry_and_uses_bid():
    intent, verdict, stop, tick = _approve(side="short")

    assert intent.side is Side.SELL
    assert intent.limit_price == Decimal(BID)
    assert tick == Decimal(TICK)
    assert stop == Decimal("50999.99")
    assert stop > intent.limit_price
    assert verdict.verdict is Verdict.ALLOW
    assert _risk_per_trade(intent, stop) <= Decimal("12.5")


def test_stop_is_two_percent_and_risk_budget_from_risk_yaml():
    limits = load_risk_limits()
    assert limits.fixed_risk_fraction == Decimal("0.0025")
    assert limits.max_instrument_exposure == Decimal("0.15")
    assert limits.max_gross_exposure == Decimal("0.60")
    assert limits.margin_buffer_fraction == Decimal("0.03")

    intent, _, stop, _ = _approve()

    distance = abs(intent.limit_price - stop)
    assert Decimal("0.0199") < distance / intent.limit_price < Decimal("0.0201")
    budget = BUDGET_CAP_USDT * limits.fixed_risk_fraction
    assert _risk_per_trade(intent, stop) <= budget
    notional = intent.quantity * Decimal(CT_VAL) * intent.limit_price
    assert notional <= BUDGET_CAP_USDT * limits.max_instrument_exposure
    assert notional <= BUDGET_CAP_USDT * limits.max_gross_exposure


def test_budget_is_min_of_available_cash_and_cap():
    big = FakeDemoClient()
    big.balance_rows[0]["details"][0].update(eq="9000", availBal="9000", availEq="9000")
    intent, verdict, _, _ = _approve(big)
    assert verdict.verdict is Verdict.ALLOW
    assert intent.quantity * Decimal(CT_VAL) * intent.limit_price <= Decimal("750")

    small = FakeDemoClient()
    small.balance_rows[0]["details"][0].update(
        eq="800.002484503196", availBal="800.002484503196", availEq="800.002484503196"
    )
    intent, verdict, _, _ = _approve(small)
    assert verdict.verdict is Verdict.ALLOW
    assert intent.quantity * Decimal(CT_VAL) * intent.limit_price <= Decimal("120.01")


def test_balance_available_cash_below_minimum_rejects():
    empty = FakeDemoClient()
    empty.balance_rows[0]["details"][0].update(eq="0", availBal="0", availEq="0")
    with pytest.raises(ValueError, match="no_available_demo_budget"):
        _approve(empty)

    no_equity = FakeDemoClient()
    no_equity.balance_rows[0]["details"][0].update(eq="0", availBal="5000", availEq="0")
    with pytest.raises(ValueError, match="invalid_eq"):
        _approve(no_equity)


def test_old_balance_u_time_is_allowed_but_future_time_rejects():
    client = FakeDemoClient()
    client.balance_rows[0]["uTime"] = str(NOW_MS - 10 * 24 * HOUR_MS)
    intent, verdict, _, _ = _approve(client)
    assert verdict.verdict is Verdict.ALLOW

    future = FakeDemoClient()
    future.balance_rows[0]["uTime"] = str(NOW_MS + 60_000)
    with pytest.raises(ValueError, match="stale_balance_event"):
        _approve(future)


def test_near_real_time_evidence_is_required():
    client = FakeDemoClient()
    client.book_rows[0]["ts"] = str(NOW_MS - 61_000)
    with pytest.raises(ValueError, match="stale_book_event"):
        _approve(client)

    client = FakeDemoClient()
    client.mark_rows[0]["ts"] = str(NOW_MS - 61_000)
    with pytest.raises(ValueError, match="stale_mark_event"):
        _approve(client)


@pytest.mark.parametrize("side", ["buy", "LONG", "", None, "flat"])
def test_invalid_side_rejects(side):
    with pytest.raises(ValueError, match="invalid_side"):
        approve_demo_entry(FakeDemoClient(), side, BAR_TS, now=NOW)


@pytest.mark.parametrize(
    "bar_ts", [None, "1800000000000", True, -HOUR_MS, 1_800_000_000_123]
)
def test_invalid_bar_timestamp_rejects(bar_ts):
    with pytest.raises(ValueError, match="invalid_bar_ts"):
        approve_demo_entry(FakeDemoClient(), "long", bar_ts, now=NOW)


def test_unclosed_or_stale_bar_rejects():
    with pytest.raises(ValueError, match="bar_not_closed"):
        approve_demo_entry(FakeDemoClient(), "long", BAR_TS + HOUR_MS, now=NOW)
    # 下一根 1H 已收盘后，上一根不再是「最近已收盘」，恰好到整点即过期。
    with pytest.raises(ValueError, match="stale_bar"):
        approve_demo_entry(FakeDemoClient(), "long", BAR_TS, now=BAR_CLOSE + timedelta(seconds=3600))
    with pytest.raises(ValueError, match="stale_bar"):
        approve_demo_entry(
            FakeDemoClient(), "long", BAR_TS, now=BAR_CLOSE + timedelta(seconds=3601)
        )


def test_bar_stays_valid_until_next_full_hour():
    just_before = BAR_CLOSE + timedelta(seconds=SIGNAL_WINDOW_SECONDS - 1)
    client = FakeDemoClient()
    # 行情证据在调用时近实时观测，因此盘口/标记价时间随决策时点前移。
    observed_ms = str(int(just_before.timestamp() * 1000))
    client.book_rows[0]["ts"] = observed_ms
    client.mark_rows[0]["ts"] = observed_ms

    intent, verdict, _, _ = approve_demo_entry(client, "long", BAR_TS, now=just_before)

    assert verdict.verdict is Verdict.ALLOW
    assert verdict.expires_at == BAR_CLOSE + timedelta(seconds=SIGNAL_WINDOW_SECONDS)
    assert intent.expires_at == verdict.expires_at


def test_decision_window_is_rechecked_after_serial_reads():
    late = BAR_CLOSE + timedelta(seconds=SIGNAL_WINDOW_SECONDS)
    with pytest.raises(ValueError, match="stale_bar"):
        approve_demo_entry(FakeDemoClient(), "long", BAR_TS, now=late)


def test_non_utc_now_rejects():
    naive = datetime(2026, 12, 12, 12, 2, 0)
    with pytest.raises(ValueError, match="invalid_now"):
        approve_demo_entry(FakeDemoClient(), "long", BAR_TS, now=naive)


def test_existing_position_blocks_entry():
    client = FakeDemoClient()
    client.positions_rows = [
        {
            "instId": "BTC-USDT-SWAP",
            "posSide": "net",
            "mgnMode": "isolated",
            "uTime": str(NOW_MS),
            "pos": "1",
            "avgPx": MARK,
        }
    ]
    with pytest.raises(ValueError, match="position_not_flat"):
        _approve(client)


def test_other_instrument_position_blocks_entry():
    client = FakeDemoClient()
    client.positions_rows = [
        {
            "instId": "ETH-USDT-SWAP",
            "posSide": "net",
            "mgnMode": "isolated",
            "uTime": str(NOW_MS),
            "pos": "1",
            "avgPx": "2000",
        }
    ]
    with pytest.raises(ValueError, match="unmapped_position"):
        _approve(client)


def test_pending_orders_block_entry():
    client = FakeDemoClient()
    client.pending_rows = [
        {
            "instId": "BTC-USDT-SWAP",
            "state": "live",
            "uTime": str(NOW_MS),
            "side": "buy",
            "ordType": "limit",
            "tdMode": "isolated",
            "posSide": "net",
            "sz": "1",
            "accFillSz": "0",
            "px": BID,
            "clOrdId": "x",
        }
    ]
    with pytest.raises(ValueError, match="pending_orders_present"):
        _approve(client)


def test_conditional_orders_block_entry():
    client = FakeDemoClient()
    client.algo_rows = [{"instId": "BTC-USDT-SWAP", "algoId": "1", "state": "live"}]
    with pytest.raises(ValueError, match="pending_algo_orders_present"):
        _approve(client)


def test_account_must_be_net_mode_and_demo():
    client = FakeDemoClient()
    client.config_rows = [{"posMode": "long_short_mode"}]
    with pytest.raises(ValueError, match="account_position_mode_mismatch"):
        _approve(client)

    production = FakeDemoClient()
    production.demo = False
    with pytest.raises(ValueError, match="demo_client_required"):
        _approve(production)


def test_contract_rules_must_match_between_public_and_account():
    client = FakeDemoClient()
    client.account_rule = {**_rule(), "ctVal": "0.1"}
    with pytest.raises(ValueError, match="instrument_mismatch"):
        _approve(client)


def test_fee_group_must_match_contract():
    client = FakeDemoClient()
    client.fee_rows[0]["feeGroup"] = [{"groupId": "5", "taker": "-0.0005"}]
    with pytest.raises(ValueError, match="fee_group_not_unique"):
        _approve(client)


def test_observed_fee_must_be_a_negative_taker_rate():
    client = FakeDemoClient()
    client.fee_rows[0]["feeGroup"] = [{"groupId": "4", "taker": "0.0005"}]
    with pytest.raises(ValueError, match="invalid_taker_fee"):
        _approve(client)


def test_demo_leverage_uses_exchange_tier_not_thirty_cap():
    client = FakeDemoClient()
    client.leverage_rows = [
        {"instId": "BTC-USDT-SWAP", "mgnMode": "isolated", "lever": "40", "posSide": "net"}
    ]
    intent, verdict, _, _ = _approve(client)
    assert verdict.verdict is Verdict.ALLOW
    assert intent.quantity > 0

    over_tier = FakeDemoClient()
    over_tier.leverage_rows = [
        {"instId": "BTC-USDT-SWAP", "mgnMode": "isolated", "lever": "101", "posSide": "net"}
    ]
    with pytest.raises(ValueError, match="leverage_exceeds_tiers"):
        _approve(over_tier)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [
            {"instId": "BTC-USDT-SWAP", "mgnMode": "cross", "lever": "1"},
        ],
        [
            {"instId": "BTC-USDT-SWAP", "mgnMode": "isolated", "lever": "1", "posSide": "long"},
        ],
        [
            {"instId": "ETH-USDT-SWAP", "mgnMode": "isolated", "lever": "1"},
        ],
    ],
)
def test_leverage_info_must_be_single_isolated_btc_row(rows):
    client = FakeDemoClient()
    client.leverage_rows = rows
    with pytest.raises(ValueError, match="leverage_info_mismatch"):
        _approve(client)


def test_max_size_must_cover_final_quantity():
    client = FakeDemoClient()
    client.max_size_rows = [{"instId": "BTC-USDT-SWAP", "maxBuy": "0.50", "maxSell": "0.50"}]
    with pytest.raises(ValueError, match="max_size_exceeded"):
        _approve(client)

    short = FakeDemoClient()
    short.max_size_rows = [
        {"instId": "BTC-USDT-SWAP", "maxBuy": "10.47", "maxSell": "0.50"}
    ]
    with pytest.raises(ValueError, match="max_size_exceeded"):
        _approve(short, side="short")


def test_first_tier_must_cover_max_allowed_notional():
    client = FakeDemoClient()
    client.tier_rows[0]["maxSz"] = "1"
    with pytest.raises(ValueError, match="insufficient_margin_tier_coverage"):
        _approve(client)


def test_budget_cap_must_be_positive_decimal():
    with pytest.raises(ValueError, match="invalid_budget_cap"):
        _approve(budget_cap=Decimal("0"))
    with pytest.raises(ValueError, match="invalid_budget_cap"):
        _approve(budget_cap=4500)


def test_risk_yaml_path_must_be_readable():
    with pytest.raises(ValueError, match="risk_yaml_unreadable"):
        approve_demo_entry(
            FakeDemoClient(),
            "long",
            BAR_TS,
            now=NOW,
            risk_path=Path(DEFAULT_RISK_PATH).with_name("missing-risk.yaml"),
        )


def test_single_instrument_cap_is_min_of_instrument_and_portfolio():
    limits = load_risk_limits()
    config = _entry_config(
        limits=limits,
        leverage=1,
        fee_rate=Decimal("0.0005"),
        budget=Decimal("5000"),
        mark=Decimal(MARK),
    )
    assert config.max_gross_exposure == Decimal("0.15")
    assert config.max_abs_net_exposure == Decimal("0.15")
    assert config.configured_perp_leverage == 1
    assert config.allocations[0].perp_weight == 1
    assert config.allocations[0].spot_weight == 0
    assert config.max_directional_btc == Decimal("0.15") * Decimal("5000") / Decimal(MARK)


def test_approval_never_reads_credentials_or_writes_orders():
    client = FakeDemoClient()
    _approve(client)
    forbidden = {"place_order", "place_algo_order", "set_leverage", "cancel_order"}
    assert forbidden.isdisjoint(client.calls)
    assert client.writes == []
    assert not hasattr(client, "api_key")
    assert not hasattr(client, "api_secret")


def test_definite_rejections_raise_demo_approval_denied():
    position = FakeDemoClient()
    position.positions_rows = [
        {
            "instId": "BTC-USDT-SWAP",
            "posSide": "net",
            "mgnMode": "isolated",
            "uTime": str(NOW_MS),
            "pos": "1",
            "avgPx": MARK,
        }
    ]
    with pytest.raises(DemoApprovalDenied, match="position_not_flat"):
        _approve(position)

    pending = FakeDemoClient()
    pending.pending_rows = [
        {
            "instId": "BTC-USDT-SWAP",
            "state": "live",
            "uTime": str(NOW_MS),
            "side": "buy",
            "ordType": "limit",
            "tdMode": "isolated",
            "posSide": "net",
            "sz": "1",
            "accFillSz": "0",
            "px": BID,
            "clOrdId": "x",
        }
    ]
    with pytest.raises(DemoApprovalDenied, match="pending_orders_present"):
        _approve(pending)

    algo = FakeDemoClient()
    algo.algo_rows = [{"instId": "BTC-USDT-SWAP", "algoId": "1", "state": "live"}]
    with pytest.raises(DemoApprovalDenied, match="pending_algo_orders_present"):
        _approve(algo)

    oversized = FakeDemoClient()
    oversized.max_size_rows = [
        {"instId": "BTC-USDT-SWAP", "maxBuy": "0.50", "maxSell": "10.52"}
    ]
    with pytest.raises(DemoApprovalDenied, match="max_size_exceeded"):
        _approve(oversized)

    thick = FakeDemoClient()
    thick.tier_rows[0]["maxSz"] = "1"
    with pytest.raises(DemoApprovalDenied, match="insufficient_margin_tier_coverage"):
        _approve(thick)

    broke = FakeDemoClient()
    broke.balance_rows[0]["details"][0].update(eq="0", availBal="0", availEq="0")
    with pytest.raises(DemoApprovalDenied, match="no_available_demo_budget"):
        _approve(broke)


def test_top_of_book_below_min_lot_pends():
    # 实测盘口一档常见 0.03–0.06 张：10% 不足 0.01 张最小可成交量。
    thin = FakeDemoClient()
    thin.book_rows[0]["bids"] = [[BID, "0.06"]]
    thin.book_rows[0]["asks"] = [[ASK, "0.06"]]

    with pytest.raises(DemoLiquidityPending, match="liquidity_below_min_size") as info:
        _approve(thin)

    assert not isinstance(info.value, DemoApprovalDenied)


def test_liquidity_only_counts_the_executable_side():
    thin_bid = FakeDemoClient()
    thin_bid.book_rows[0]["bids"] = [[BID, "0.001"]]
    thin_bid.book_rows[0]["asks"] = [[ASK, "500"]]
    intent, verdict, _, _ = _approve(thin_bid)
    assert verdict.verdict is Verdict.ALLOW
    assert intent.quantity == Decimal("1.20")

    thin_ask = FakeDemoClient()
    thin_ask.book_rows[0]["bids"] = [[BID, "500"]]
    thin_ask.book_rows[0]["asks"] = [[ASK, "0.001"]]
    with pytest.raises(DemoLiquidityPending, match="liquidity_below_min_size"):
        _approve(thin_ask)


def test_liquidity_above_min_lot_approves_reduced_quantity():
    client = FakeDemoClient()
    # 0.15 张的 10% = 0.015 张，按最小步长取整后是 1 手（0.01 张）。
    client.book_rows[0]["asks"] = [[ASK, "0.15"]]
    client.book_rows[0]["bids"] = [[BID, "500"]]

    intent, verdict, _, _ = _approve(client)

    assert verdict.verdict is Verdict.ALLOW
    assert intent.quantity == Decimal("0.01")
    assert intent.quantity * Decimal(CT_VAL) * intent.limit_price <= Decimal("5.01")


def test_transient_snapshot_errors_are_not_denials():
    stale = FakeDemoClient()
    stale.book_rows[0]["ts"] = str(NOW_MS - 61_000)
    with pytest.raises(SnapshotRejected) as stale_info:
        _approve(stale)
    assert not isinstance(stale_info.value, DemoApprovalDenied)

    malformed = FakeDemoClient()
    malformed.tier_rows[0]["maxSz"] = "not-a-number"
    with pytest.raises(SnapshotRejected) as malformed_info:
        _approve(malformed)
    assert not isinstance(malformed_info.value, DemoApprovalDenied)


def test_input_errors_are_plain_value_errors():
    with pytest.raises(ValueError) as side_info:
        approve_demo_entry(FakeDemoClient(), "buy", BAR_TS, now=NOW)
    assert type(side_info.value) is ValueError

    with pytest.raises(ValueError) as bar_info:
        approve_demo_entry(FakeDemoClient(), "long", 123, now=NOW)
    assert type(bar_info.value) is ValueError

