"""V4.2 Demo 只读杠杆探测测试。

全部使用进程内伪造的 Demo 适配器与静态 JSON 回包，不访问网络、账户、密钥，
也不实例化 ``OKXClient``。合约规格与真实 BTC-USDT-SWAP 一致：
``ctVal=0.01``、``ctMult=1``、``lotSz=0.01``、``minSz=0.01``，张数始终用
Decimal 按 lotSz 向下取整（不会把 1.22 截成 1、0.61 截成 0）。
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard import demo_probe  # noqa: E402
from dashboard.demo_probe import ProbeError, probe  # noqa: E402

SYMBOL = demo_probe.SYMBOL
RESULT_KEYS = {
    "blocked",
    "cross_leverage",
    "available",
    "tier_cap",
    "regular",
    "reduced",
    "reasons",
}
PATHS = {
    "config": "/api/v5/account/config",
    "balance": "/api/v5/account/balance",
    "leverage": "/api/v5/account/leverage-info",
    "instruments": "/api/v5/public/instruments",
    "tiers": "/api/v5/public/position-tiers",
    "orders": "/api/v5/trade/orders-pending",
}


def _ok(data):
    return {"code": "0", "msg": "", "data": data}


CONFIG = _ok([{"acctLv": "2", "posMode": "net_mode", "acctId": "acct-secret-001"}])
BALANCE = _ok(
    [{"details": [{"ccy": "USDT", "availEq": "4400", "eq": "5000", "uTime": "1"}]}]
)
LEVERAGE = _ok([{"instId": SYMBOL, "mgnMode": "cross", "lever": "3"}])
INSTRUMENTS = _ok(
    [
        {
            "instId": SYMBOL,
            "instType": "SWAP",
            "ctVal": "0.01",
            "ctMult": "1",
            "lotSz": "0.01",
            "minSz": "0.01",
            "ctValCcy": "BTC",
        }
    ]
)
TIERS = _ok(
    [
        {
            "tdMode": "cross",
            "instFamily": "BTC-USDT",
            "minSz": "0",
            "maxSz": "100",
            "maxLever": "50",
        }
    ]
)
ORDERS = _ok([])
BASE = {
    PATHS["config"]: CONFIG,
    PATHS["balance"]: BALANCE,
    PATHS["leverage"]: LEVERAGE,
    PATHS["instruments"]: INSTRUMENTS,
    PATHS["tiers"]: TIERS,
    PATHS["orders"]: ORDERS,
}


class FakeClient:
    """只实现只读适配器约定：demo 属性 + _request(GET, ...)。"""

    def __init__(self, responses, *, demo=True):
        self.responses = responses
        self.demo = demo
        self.calls = []

    def _request(self, method, path, params=None, private=False):
        self.calls.append(
            {
                "method": method,
                "path": path,
                "params": dict(params or {}),
                "private": private,
            }
        )
        value = self.responses[path]
        if isinstance(value, BaseException):
            raise value
        return value


def _client(**overrides):
    responses = dict(BASE)
    for key, value in overrides.items():
        responses[PATHS[key]] = value
    return FakeClient(responses)


def _unwrapped_client():
    """模拟 V4 SDK：``_request`` 已解包，直接返回 ``list[dict]``。"""
    responses = {
        path: payload["data"] if isinstance(payload, Mapping) else payload
        for path, payload in BASE.items()
    }
    return FakeClient(responses)


def _instrument_row(**overrides):
    row = {
        "instId": SYMBOL,
        "instType": "SWAP",
        "ctVal": "0.01",
        "ctMult": "1",
        "lotSz": "0.01",
        "minSz": "0.01",
        "ctValCcy": "BTC",
    }
    row.update(overrides)
    return row


def _snap(**overrides):
    snap = {"blocked": False, "mark": 47550.0, "position": None}
    snap.update(overrides)
    return snap


def _balance(eq="5000", avail="4400"):
    return _ok([{"details": [{"ccy": "USDT", "availEq": avail, "eq": eq}]}])


def _has(out, text):
    return any(text in reason for reason in out["reasons"])


# ---------------------------------------------------------------------------
# 固定结构、真实合约规格与只读调用
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mark", [47550.0, 47693.0])
def test_fractional_contracts_follow_lot_size(mark):
    out = probe(_client(), _snap(mark=mark))

    assert set(out) == RESULT_KEYS
    assert out["blocked"] is True
    assert set(out["regular"]) == set(demo_probe.PLAN_KEYS)
    assert set(out["reduced"]) == set(demo_probe.PLAN_KEYS)
    # lotSz=0.01：1.2284 张向下取整为 1.22，恢复 50% 独立取整为 0.61。
    assert out["regular"]["contracts"] == 1.22
    assert out["reduced"]["contracts"] == 0.61
    assert out["cross_leverage"] == 3.0
    assert out["available"] == 4400.0
    assert out["tier_cap"] == 50
    assert out["reasons"] == [demo_probe.READONLY_REASON]
    assert json.loads(json.dumps(out, ensure_ascii=False)) == out


def test_real_spec_plans_use_leverage_allocate():
    out = probe(_client(), _snap())

    # 名义 1.22 × 475.5 = 580.11；预算 min(5000×5%, 4400)=250 -> 3 倍。
    assert out["regular"] == {
        "contracts": 1.22,
        "notional": 580.11,
        "leverage": 3,
        "initial_margin": 193.37,
    }
    # 恢复态：原目标名义 584.112… × 50% = 292.056…，按 lotSz 取整得 0.61。
    assert out["reduced"] == {
        "contracts": 0.61,
        "notional": 290.055,
        "leverage": 2,
        "initial_margin": 145.0275,
    }


def test_probe_uses_only_documented_get_requests():
    client = _client()
    probe(client, _snap())

    assert all(call["method"] == "GET" for call in client.calls)
    assert [(call["path"], call["private"]) for call in client.calls] == [
        (PATHS["config"], True),
        (PATHS["balance"], True),
        (PATHS["leverage"], True),
        (PATHS["instruments"], False),
        (PATHS["tiers"], False),
        (PATHS["orders"], True),
    ]
    by_path = {call["path"]: call["params"] for call in client.calls}
    assert by_path[PATHS["config"]] == {}
    assert by_path[PATHS["balance"]] == {"ccy": "USDT"}
    assert by_path[PATHS["leverage"]] == {"instId": SYMBOL, "mgnMode": "cross"}
    assert by_path[PATHS["instruments"]] == {"instType": "SWAP", "instId": SYMBOL}
    assert by_path[PATHS["tiers"]] == {
        "instType": "SWAP",
        "tdMode": "cross",
        "instFamily": "BTC-USDT",
    }
    assert by_path[PATHS["orders"]] == {"instType": "SWAP", "instId": SYMBOL}


def test_result_contains_no_account_identifiers():
    out = probe(_client(), _snap())
    text = json.dumps(out, ensure_ascii=False)
    for marker in ("acct-secret", "acctId", "OK-ACCESS", "apiKey"):
        assert marker not in text


def test_unwrapped_sdk_list_payloads_are_accepted():
    client = _unwrapped_client()
    out = probe(client, _snap())

    assert out == probe(_client(), _snap())
    assert out["regular"]["contracts"] == 1.22
    assert out["reduced"]["contracts"] == 0.61
    assert all(isinstance(call["params"], dict) for call in client.calls)


def test_list_payload_with_non_mapping_item_raises():
    with pytest.raises(ProbeError):
        probe(_client(config=[{"acctLv": "2"}, "oops"]), _snap())


# ---------------------------------------------------------------------------
# 目标张数：min(5000, eq)、敞口/风险、恢复 50%
# ---------------------------------------------------------------------------


def test_equity_is_capped_at_5000():
    capped = probe(_client(), _snap())
    richer = probe(_client(balance=_balance(eq="6400")), _snap())
    assert richer["regular"] == capped["regular"]
    assert richer["reduced"] == capped["reduced"]


def test_small_equity_floors_below_lot_size():
    out = probe(
        _client(balance=_balance(eq="20", avail="20")),
        _snap(),
    )
    assert out["regular"]["contracts"] == 0
    assert out["regular"]["notional"] == 0.0
    assert out["regular"]["leverage"] is None
    assert out["regular"]["initial_margin"] is None
    assert out["reduced"]["contracts"] == 0
    assert _has(out, "低于最小下单量 0.01")


def test_zero_equity_reports_zero_target():
    out = probe(_client(balance=_balance(eq="0", avail="0")), _snap())
    assert out["regular"]["contracts"] == 0
    assert out["regular"]["leverage"] is None
    assert _has(out, "目标张数为 0")


def test_fractional_lot_is_preserved():
    instruments = _ok(
        [
            {
                "instId": SYMBOL,
                "instType": "SWAP",
                "ctVal": "0.01",
                "ctMult": "1",
                "lotSz": "0.1",
                "minSz": "0.5",
                "ctValCcy": "BTC",
            }
        ]
    )
    out = probe(_client(instruments=instruments), _snap())
    assert out["regular"]["contracts"] == 1.2
    assert out["regular"]["notional"] == 570.6
    assert out["reduced"]["contracts"] == 0.6


# ---------------------------------------------------------------------------
# 档位与动态杠杆
# ---------------------------------------------------------------------------


def test_tier_match_uses_contracts_floor_for_max_lever():
    tiers = _ok(
        [
            {
                "tdMode": "cross",
                "instFamily": "BTC-USDT",
                "maxSz": "1.5",
                "maxLever": "50",
            },
            {
                "tdMode": "cross",
                "instFamily": "BTC-USDT",
                "maxSz": "100",
                "maxLever": "20.9",
            },
        ]
    )
    out = probe(_client(tiers=tiers), _snap())
    assert out["tier_cap"] == 50  # 1.22 张落在 maxSz=1.5 的档位

    held = probe(_client(tiers=tiers), _snap(position={"size": 50.0, "mode": "cross"}))
    assert held["tier_cap"] == 20  # 50 张落在 maxSz=100 的档位，20.9 下取整
    assert _has(held, "存量仓位 50 张")


def test_tier_cap_below_required_leverage_blocks_target():
    tiers = _ok(
        [
            {
                "tdMode": "cross",
                "instFamily": "BTC-USDT",
                "maxSz": "100",
                "maxLever": "1",
            }
        ]
    )
    out = probe(_client(tiers=tiers), _snap())
    assert out["tier_cap"] == 1
    assert out["regular"]["leverage"] is None
    assert out["regular"]["initial_margin"] is None
    assert _has(out, "目标杠杆超过上限")


def test_no_matching_tier_reports_missing_data():
    tiers = _ok(
        [
            {
                "tdMode": "cross",
                "instFamily": "BTC-USDT",
                "maxSz": "1",
                "maxLever": "50",
            }
        ]
    )
    out = probe(_client(tiers=tiers), _snap())
    assert out["tier_cap"] == 0
    assert out["regular"]["leverage"] is None
    assert _has(out, "数据缺失：没有匹配张数的全仓档位")


def test_leverage_mismatch_and_over_limit_are_reported():
    out = probe(
        _client(leverage=_ok([{"instId": SYMBOL, "mgnMode": "cross", "lever": "60"}])),
        _snap(),
    )
    assert out["cross_leverage"] == 60.0
    assert _has(out, "超过用户上限 50")
    assert _has(out, "超过档位上限 50")
    assert _has(out, "与目标杠杆 3 不符")

    tiered = probe(
        _client(
            leverage=_ok([{"instId": SYMBOL, "mgnMode": "cross", "lever": "30"}]),
            tiers=_ok(
                [
                    {
                        "tdMode": "cross",
                        "instFamily": "BTC-USDT",
                        "maxSz": "100",
                        "maxLever": "20",
                    }
                ]
            ),
        ),
        _snap(),
    )
    assert _has(tiered, "超过档位上限 20")


def test_missing_cross_leverage_is_a_data_gap():
    out = probe(
        _client(
            leverage=_ok([{"instId": SYMBOL, "mgnMode": "isolated", "lever": "10"}])
        ),
        _snap(),
    )
    assert out["cross_leverage"] == 0.0
    assert _has(out, "数据缺失：未取得 BTC-USDT-SWAP 的全仓杠杆")


# ---------------------------------------------------------------------------
# 旧冻结、仓位、挂单、账户模式
# ---------------------------------------------------------------------------


def test_legacy_freeze_is_reported():
    out = probe(_client(), _snap(blocked=True))
    assert out["blocked"] is True
    assert _has(out, "旧冻结锁")


def test_existing_isolated_position_keeps_fractional_contracts():
    position = {"size": 1.26, "mode": "isolated", "leverage": "5"}
    out = probe(_client(), _snap(position=position))
    assert _has(out, "存量仓位 1.26 张")
    assert _has(out, "逐仓")


def test_pending_orders_block_and_other_symbols_are_ignored():
    mine = _ok([{"instId": SYMBOL, "ordId": "1", "state": "live"}])
    out = probe(_client(orders=mine), _snap())
    assert _has(out, "1 笔普通挂单")

    other = _ok([{"instId": "ETH-USDT-SWAP", "ordId": "2", "state": "live"}])
    clean = probe(_client(orders=other), _snap())
    assert clean["reasons"] == [demo_probe.READONLY_REASON]


def test_account_mode_mismatch_is_reported():
    out = probe(
        _client(config=_ok([{"acctLv": "1", "posMode": "long_short_mode"}])), _snap()
    )
    assert _has(out, "acctLv=1")
    assert _has(out, "posMode=long_short_mode")


def test_missing_balance_and_avail_eq_is_unavailable():
    no_usdt = probe(_client(balance=_ok([{"details": []}])), _snap())
    assert no_usdt["available"] == 0.0
    assert no_usdt["regular"]["leverage"] is None
    assert _has(no_usdt, "没有 USDT 明细")

    missing_avail = probe(
        _client(
            balance=_ok([{"details": [{"ccy": "USDT", "availEq": "", "eq": "5000"}]}])
        ),
        _snap(),
    )
    assert missing_avail["available"] == 0.0  # 绝不用权益替代
    assert missing_avail["regular"]["leverage"] is None
    assert _has(missing_avail, "按不可用处理")
    assert _has(missing_avail, "可用保证金不足")


# ---------------------------------------------------------------------------
# 无效输入快速失败
# ---------------------------------------------------------------------------


def test_requires_demo_client():
    with pytest.raises(PermissionError):
        probe(FakeClient(dict(BASE), demo=False), _snap())


@pytest.mark.parametrize("snap", [{}, {"mark": 0}, {"mark": "abc"}])
def test_invalid_snapshot_raises(snap):
    with pytest.raises(ValueError):
        probe(_client(), snap)


@pytest.mark.parametrize(
    "response",
    [
        {"code": "500", "msg": "boom", "data": []},
        {"code": "0", "data": {"details": []}},
        {"code": "0"},
    ],
)
def test_malformed_envelope_raises(response):
    with pytest.raises(ProbeError):
        probe(_client(config=response), _snap())


def test_empty_config_data_raises():
    with pytest.raises(ProbeError):
        probe(_client(config=_ok([])), _snap())


def test_non_btc_contract_raises():
    instruments = _ok(
        [
            {
                "instId": SYMBOL,
                "instType": "SWAP",
                "ctVal": "0.01",
                "ctMult": "1",
                "lotSz": "0.01",
                "minSz": "0.01",
                "ctValCcy": "USDT",
            }
        ]
    )
    with pytest.raises(ProbeError):
        probe(_client(instruments=instruments), _snap())


@pytest.mark.parametrize(
    ("field", "value"),
    [("lotSz", "0"), ("lotSz", "-0.01"), ("minSz", "0"), ("minSz", "-1")],
)
def test_instrument_lot_and_min_must_be_positive(field, value):
    row = _instrument_row(**{field: value})
    with pytest.raises(ProbeError):
        probe(_client(instruments=_ok([row])), _snap())


def test_bad_leverage_number_raises():
    with pytest.raises(ProbeError):
        probe(
            _client(
                leverage=_ok([{"instId": SYMBOL, "mgnMode": "cross", "lever": "abc"}])
            ),
            _snap(),
        )


def test_missing_instrument_row_raises():
    with pytest.raises(ProbeError):
        probe(_client(instruments=_ok([{"instId": "ETH-USDT-SWAP"}])), _snap())
