"""公式必须由受限解释器计算，不能把模型文本当作可执行 Python。"""

import numpy as np
import pandas as pd
import pytest

from src import expressions, factor_engine
from src.factor_engine import FactorEngine, Formula


@pytest.fixture
def fields():
    close = pd.DataFrame(
        {"A": [2.0, 4.0, 8.0, 16.0, 64.0], "B": [1.0, 0.0, 3.0, np.nan, 6.0]},
        index=pd.date_range("2023-01-01", periods=5),
    )
    return {"close": close, "open": close + 1, "funding_rate": close / 1000}


def test_window_drives_lag_and_undefined_results_stay_missing(fields):
    formula = "Div($close,Ref($close,W))"
    expected = pd.DataFrame(
        {"A": [np.nan, np.nan, 4.0, 4.0, 8.0], "B": [np.nan, np.nan, 3.0, np.nan, 2.0]},
        index=fields["close"].index,
    )
    pd.testing.assert_frame_equal(expressions.evaluate(formula, fields, 2), expected)
    daily = expressions.evaluate(formula, fields, 1)
    assert daily.iloc[-1, 0] == 4.0
    assert pd.isna(daily.iloc[2, 1])  # 3 / 0
    assert pd.isna(daily.iloc[4, 1])  # 6 / 缺失，不能向前填充


def test_engine_respects_declared_sign_and_applies_prefix_check(fields, monkeypatch):
    cfg = {"loop": {"exec_timeout_sec": 5}, "backtest": {"winsor_q": 0.0}}
    engine = FactorEngine(fields, fields["close"].notna(), cfg)
    formula = Formula("Mean($close,W)")
    assert engine.lookahead_check(formula, 2)["passed"]
    positive = engine.build(formula, 2, 1)
    assert positive.loc["2023-01-02", "A"] > 0
    pd.testing.assert_frame_equal(engine.build(formula, 2, -1), -positive)

    # 模拟算子实现意外访问未来。即使语法已通过，截断检验仍须拦截。
    def leaking_operator(expression, data, window):
        return data["close"].shift(-1)

    monkeypatch.setattr(factor_engine, "evaluate", leaking_operator)
    check = engine.lookahead_check(formula, 2)
    assert not check["passed"]
    assert check["nan_mismatch_cells"] > 0


@pytest.mark.parametrize(
    "formula",
    [
        "Mean($funding_rate,W)",
        "If(Gt($close,Ref($close,1)),Delta($close,1),0)",
        "Corr($open,$close,W)",
        "Rank($close,W)",
        "Slope($close,W)",
    ],
)
def test_formula_prefix_includes_exact_nan_pattern(formula, fields):
    full = expressions.evaluate(formula, fields, 2)
    assert full["A"].notna().any()
    for end in (1, 3, 4):
        part = {name: frame.iloc[:end] for name, frame in fields.items()}
        actual = expressions.evaluate(formula, part, 2)
        pd.testing.assert_frame_equal(actual, full.iloc[:end], check_exact=True)


@pytest.mark.parametrize(
    "formula",
    [
        "__import__('os')",
        "$close.__class__",
        "$close.shift(-1)",
        "Mean($close,2);print(1)",
        "Ref($close,-1)",
        "Ref($close,0)",
        "Mean($close,505)",
        "Ref($close,0.5)",
        "Ref($close,Sub(1,2))",
        "Mean($close,$open)",
        "Add($close,W)",
        "Power($close,W)",
        "Quantile($close,2,W)",
        "Add($close,1e9999)",
        "Add($close,NaN)",
        "Quantile($close,2,1.1)",
        "Mean($close,2,3)",
        "Add($close,$unlisted_indicator)",
        "Add(Add($high,$low),Sub($close,$open))",
        "1",
        "Abs(" * 80 + "$close" + ")" * 80,
    ],
)
def test_parser_rejects_unknown_fields_unsafe_or_unbounded_input(formula):
    with pytest.raises(ValueError):
        expressions.canonical(formula)


def test_parser_limits_size_even_for_shallow_well_formed_expressions():
    tree = "$close"
    for _ in range(5):
        tree = f"Add({tree},{tree})"
    assert expressions.canonical(tree) == tree  # 63 个节点
    with pytest.raises(ValueError):
        expressions.canonical(f"Add({tree},{tree})")  # 深度仅 6，但有 127 个节点
    with pytest.raises(ValueError):
        expressions.canonical(" " * 1024 + "$close")


@pytest.mark.parametrize("window", [-1, 0, 1.5, True, 505])
def test_dynamic_lag_cannot_evade_literal_limits(fields, window):
    with pytest.raises(ValueError):
        expressions.evaluate("Ref($close,W)", fields, window)


def test_fields_must_exist_and_share_labels(fields):
    with pytest.raises(ValueError):
        expressions.evaluate("Mean($volume,2)", fields)
    fields["open"] = fields["open"][["B", "A"]]
    with pytest.raises(ValueError):
        expressions.evaluate("Sub($close,$open)", fields)


@pytest.mark.parametrize("rows", [[0, 0, 1], [1, 0, 2]])
def test_formula_requires_strict_chronology(fields, rows):
    with pytest.raises(ValueError):
        expressions.evaluate("Mean($close,W)", {"close": fields["close"].iloc[rows]}, 2)


@pytest.mark.parametrize(
    "variant",
    [
        "Mean( $close , 8 )",
        "Mul(Mean($close,W),-1)",
        "Sub(0,Mean($close,W))",
        "Add(10,Mean($close,W))",
        "Sub(Mean($close,W),7)",
        "Div(Mean($close,W),2)",
        "Power(Mean($close,W),1)",
    ],
)
def test_affine_or_window_only_variants_cannot_create_new_roots(variant):
    assert expressions.signature(variant) == expressions.signature("Mean($close,W)")


def test_direction_and_commutative_variants_are_not_new_evidence():
    sig = expressions.signature
    assert sig("Sub($close,$open)") == sig("Sub($open,$close)")
    assert sig("Add($open,$close)") == sig("Add($close,$open)")
    assert sig("Mean($close,W)") != sig("Mean($open,W)")
    assert sig("Mean($close,W)") != sig("Std($close,W)")
    assert sig("Div($close,$open)") != sig("Div($open,$close)")
    assert sig("Log(Sub($close,$open))") != sig("Log(Sub($open,$close))")
    assert sig("Log(Add($close,2))") != sig("Log($close)")
    assert sig("Not(Gt($close,$open))") == sig("Ge($open,$close)")


@pytest.mark.parametrize("left,right", [("Gt", "Lt"), ("Ge", "Le")])
def test_dual_comparisons_represent_the_same_signal(left, right):
    assert expressions.signature(f"{left}($high,$close)") == expressions.signature(
        f"{right}($close,$high)"
    )
