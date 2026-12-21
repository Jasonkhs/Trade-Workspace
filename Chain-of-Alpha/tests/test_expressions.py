"""表 7 全算子的解析值、未来不变性及表达式边界。"""

from __future__ import annotations

import math
from statistics import stdev

import numpy as np
import pandas as pd
import pytest

from chainofalpha.expressions import (
    FIELD_NAMES,
    OPERATOR_SIGNATURES,
    canonical,
    evaluate,
)


@pytest.fixture
def fields():
    index = pd.bdate_range("2020-01-02", periods=7)
    close = pd.DataFrame(
        {"001": [1, 2, 4, 6, 2, 100, 7], "002": [8, 6, 5, 3, 8, 6, 9]},
        index=index,
        dtype=float,
    )
    volume = pd.DataFrame(
        {"001": [8, 1, 2, 3, 4, 25, 5], "002": [2, 6, 3, 8, 2, 4, 5]},
        index=index,
        dtype=float,
    )
    return {
        "close": close,
        "open": close + 0.1,
        "volume": volume,
        "high": close + 1,
        "low": close - 1,
        "vwap": close - 0.2,
        "amount": (close - 0.2) * volume,
        "change": close.diff(),
    }


# 第五日 001 的四天窗口为 [2, 4, 6, 2]，成交量为 [1, 2, 3, 4]。
# 价格离差平方和 11，价格与日期的离差乘积之和 1，日期离差平方和 5。
# Skew、Kurt 采用无偏样本偏度和超额峰度。
OPERATOR_CASES = [
    ("Add($close, $volume)", 6),
    ("Sub(0, $close)", -2),
    ("Mul($close, $volume)", 8),
    ("Div($close, $volume)", 0.5),
    ("Log($close)", math.log(2)),
    ("Abs($change)", 4),
    ("Power($close, -2)", 0.25),
    ("Sign($change)", -1),
    ("Mean($close, 4)", 3.5),
    ("Std($close, 4)", math.sqrt(11 / 3)),
    ("Var($close, 4)", 11 / 3),
    ("Sum($close, 4)", 14),
    ("Max($close, 4)", 6),
    ("Min($close, 4)", 2),
    ("Med($close, 4)", 3),
    ("Mad($close, 4)", 1.5),
    ("Rank($close, 4)", 1.5 / 4),
    ("Quantile($close, 4, 0.75)", 4.5),
    ("Count($close, 4)", 4),
    ("Ref($close, 2)", 4),
    ("Delta($close, 2)", -2),
    ("IdxMax($close, 4)", 3),
    ("IdxMin($close, 4)", 1),
    ("Resi($close, 4)", -1.8),
    ("Slope($close, 4)", 0.2),
    ("Rsquare($close, 4)", 1 / 55),
    ("Skew($close, 4)", 6 / (11 / 3) ** 1.5),
    ("Kurt($close, 4)", -156 / 121),
    ("Corr($close, $volume, 4)", 1 / math.sqrt(55)),
    ("Cov($close, $volume, 4)", 1 / 3),
    ("If(Gt($close, $volume), 1, -1)", -1),
    ("Gt($close, 2)", 0),
    ("Lt($close, $volume)", 1),
    ("Ge($close, 2)", 1),
    ("Le($close, 2)", 1),
    ("Eq($close, 2)", 1),
    ("Ne($close, $volume)", 1),
    ("And(Eq($close, 2), Lt($volume, 4))", 0),
    ("Or(Eq($close, 2), Lt($volume, 4))", 1),
    ("Not(Ge($close, 2))", 0),
]


def test_operator_coverage():
    names = {signature.split("(")[0] for signature in OPERATOR_SIGNATURES}
    assert {expression.split("(")[0] for expression, _ in OPERATOR_CASES} == names
    assert len(names) == 40
    assert set(FIELD_NAMES) == {
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "change",
        "vwap",
    }


@pytest.mark.parametrize("expression,expected", OPERATOR_CASES)
def test_operator_value_and_prefix_independence(fields, expression, expected):
    short = {name: frame.iloc[:5].copy() for name, frame in fields.items()}
    result = evaluate(expression, fields)
    assert result.iloc[4, 0] == pytest.approx(expected, abs=1e-10)
    pd.testing.assert_frame_equal(result.iloc[:5], evaluate(expression, short))


def test_three_published_expressions():
    # 表 5 的公式按同一组人工价格测试，不使用表中报告的市场表现作为预期值。
    prices = [10, 12, 10, 8, 12, 10, 15, 17, 12]
    close = pd.DataFrame(
        {"A": prices}, index=pd.bdate_range("2021-01-01", periods=9), dtype=float
    )
    amount = [2 * price for price in prices]
    fields = {"close": close, "vwap": close - 0.5, "amount": close * 2}
    deviation = evaluate("Div(Sub($close, Mean($vwap, 2)), Std($amount, 5))", fields)
    relation = evaluate("Corr(Rank($close, 5), Rank($amount, 5), 5)", fields)
    flow = evaluate(
        "Div(Abs(Sub($close, $vwap)), Add(Sum(Var($amount, 2), 4), 1))", fields
    )
    assert deviation.iloc[-1, 0] == pytest.approx(-2.0 / stdev(amount[-5:]))
    assert relation.iloc[-1, 0] == pytest.approx(1)
    # 两点的样本方差为差值平方的一半。
    variance_sum = sum((b - a) ** 2 / 2 for a, b in zip(amount[-5:], amount[-4:]))
    assert flow.iloc[-1, 0] == pytest.approx(0.5 / (1 + variance_sum))
    assert relation.iloc[:8].isna().all().all()


def test_missing_values_zero_and_domain_errors(fields):
    fields["close"].iloc[2, 0] = np.nan
    counts = evaluate("Count($close, 4)", fields)
    assert counts.iloc[:3].isna().all().all()
    assert counts.iloc[4, 0] == 3
    assert np.isnan(evaluate("Mean($close, 4)", fields).iloc[4, 0])
    for expression in [
        "Gt($close, 0)",
        "Ne($close, 1)",
        "And(Gt($close, 0), Eq($volume, 2))",
        "If(Gt($close, 0), $volume, 1)",
    ]:
        assert np.isnan(evaluate(expression, fields).iloc[2, 0])
    for expression in [
        "Div(1, Sub($volume, $volume))",
        "Log(Sub(0, $volume))",
        "Power(Sub(0,$volume), 0.5)",
        "Corr($close, Sub($volume,$volume), 3)",
        "Rsquare(Sub($volume,$volume), 3)",
    ]:
        assert evaluate(expression, fields).isna().all().all()


def test_canonical_deduplication(fields):
    left = " Add( $close, 1.0 ) "
    right = "Add($close,1)"
    assert canonical(left) == canonical(right)
    assert canonical(right) != canonical("Add($close, 2)")
    pd.testing.assert_frame_equal(
        evaluate(left, fields), evaluate(canonical(left), fields)
    )


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "1",
        "Add(2, 3)",
        "$label",
        "$benchmark_close",
        "$Close",
        "close",
        "Ref($close, -1)",
        "Ref($close, 0)",
        "Mean($close, 505)",
        "Delta($close, 1.5)",
        "Rank($close, $volume)",
        "Quantile($close, 3, -0.01)",
        "Quantile($close, 3, 1.2)",
        "Power($close, 9)",
        "Power($close, -9)",
        "Add($close, 1e9999)",
        "Add($close, nan)",
        "Mul($close)",
        "Sum($close, 2, 0)",
        "mean($close, 2)",
        "Add(Add($close,$open), Add($volume,$high))",
        "$close.shift(-1)",
        "$close[0]",
        "Mean($close, 1) + $close",
        "exec('pass')",
        "__import__('os')",
        "Add($close,1);pass",
        "Abs(" * 1000 + "$close" + ")" * 1000,
    ],
)
def test_invalid_or_unsafe_input_is_rejected(fields, expression):
    with pytest.raises(ValueError):
        evaluate(expression, fields)


def test_omitted_field_cannot_be_fabricated(fields):
    del fields["vwap"]
    with pytest.raises(ValueError):
        evaluate("Sub($close, $vwap)", fields)


def test_extreme_old_observations_cannot_poison_a_later_window():
    # 两只股票的最近四日完全相同。先前极端量级不应改变窗内统计量。
    close = pd.DataFrame(
        {
            "A": [1e6] * 5 + [1, 2, 3, 4],
            "B": [1e18, -1e18, 1e18, -1e18, 1e18, 1, 2, 3, 4],
        }
    )
    expected = {"Mean": 2.5, "Sum": 10, "Std": math.sqrt(5 / 3), "Var": 5 / 3}
    for operator, value in expected.items():
        expression = f"{operator}($close,4)"
        whole = evaluate(expression, {"close": close}).iloc[-1]
        recent = evaluate(expression, {"close": close.iloc[-4:]}).iloc[-1]
        np.testing.assert_allclose(whole, recent, rtol=1e-12)
        np.testing.assert_allclose(whole, value, rtol=1e-12)
