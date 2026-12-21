"""已见样本独立复算脚本的反例。只用合成的四个开盘和一对成交。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from acceptance.verify_study import HOUR, check_raw, check_signals, check_trace


def synthetic_inputs():
    data = []
    fills = []
    for i, row in enumerate(
        [
            ("10", 1, 0, "0", "1"),
            ("10", 1, 1, "0.01", "0.99"),
            ("12", 0, 1, "0", "1.188"),
            ("12", 0, 0, "0.01", "1.17612"),
        ]
    ):
        price, signal, position, cost, equity = row
        data.append(
            dict(
                ts=i * HOUR,
                open=price,
                signal=signal,
                position=position,
                execution_cost=cost,
                equity_curve=equity,
            )
        )
        if cost != "0":
            leg = dict(
                ts=i * HOUR,
                side="buy" if position else "sell",
                price=price,
                quantity="2",
                fee_rate="0.01",
                fee_usdt=str(D(price) * D("0.02")),
            )
            fills.append({**leg, "reference": {**leg, "quantity": "2.00"}})
    return data, fills


def test_decimal_arithmetic_and_split_fee_treatment():
    data, fills = synthetic_inputs()
    result = check_trace(data, fills, D("0.01"))
    assert result["max_decimal_error"] == 0
    assert result["net_return"] == D("0.17612")
    assert result["wallet_usdt"] == D("10003.56")
    assert result["fee_x2"] == D("0.15248")


def test_first_mismatching_fill_fails_before_end_value():
    """T09 即使汇总没动，十进制末位差错也不得视作补零。"""
    data, fills = synthetic_inputs()
    fills[0]["reference"]["quantity"] = "2.0000000001"
    with pytest.raises(ValueError, match="quantity · 第 2 行"):
        check_trace(data, fills, D("0.01"))
    with pytest.raises(ValueError, match="无成交"):
        check_trace(data, [], D("0.01"))


def test_signal_day_boundary_late_availability():
    """T05 每个前缀只使用当时的 48 根小时线，不能将晚到的信号挪到开盘前。"""
    origin = datetime(2026, 1, 1, tzinfo=UTC)
    rows, signals = [], []
    for i in range(62):
        rows.append(
            dict(
                ts=int(origin.timestamp() * 1000) + i * HOUR,
                close=str(3 + i),
                signal=int(48 <= i < 59),
            )
        )
        signals.append(
            dict(
                direction=None if i < 47 else 1,
                status="NO_NEW_DECISION" if i < 47 else "TARGET",
                available_at=(origin + timedelta(hours=i + 1, minutes=1)).isoformat(),
            )
        )
    check_signals(rows, signals)
    rows[47]["signal"] = 1
    with pytest.raises(ValueError, match="执行时序 · 第 48 行"):
        check_signals(rows, signals)
    rows[47]["signal"] = 0
    signals[50]["available_at"] = signals[49]["available_at"]
    with pytest.raises(ValueError, match="可得时刻 · 第 51 行"):
        check_signals(rows, signals)


def test_archive_check_includes_non_price_fields():
    original = dict(ts=0, open="10", high="12", low="8", close="11", volume="120.01")
    check_raw([original], [{**original, "volume": "120.010"}])
    with pytest.raises(ValueError, match="volume"):
        check_raw([original], [{**original, "volume": "120.011"}])
