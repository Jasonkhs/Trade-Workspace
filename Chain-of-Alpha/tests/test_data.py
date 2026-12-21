"""导入交易日长表，检查时点、缺测、单位和基准的独立性。"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from chainofalpha.data import (
    forward_returns,
    load_benchmark,
    load_inputs,
    load_market,
    load_market_with_benchmark,
)
from chainofalpha.expressions import evaluate

HEADER = "date,symbol,open,high,low,close,volume"
FIRST = "2020-01-03,001,10,11,9,10,30"


def write_csv(tmp_path, body):
    path = tmp_path / "自有日线.csv"
    path.write_text(body, encoding="utf-8-sig")
    return path


def test_point_in_time_membership_and_suspension(tmp_path):
    # 周末不是观测日期。002 在周一停牌，不能以前一天价格代替。
    path = write_csv(
        tmp_path,
        f"""{HEADER},amount,benchmark_close,in_universe
2020-01-07,002,21,23,20,22,10,218,108,1
{FIRST},300,100,0
2020-01-03,002,20,21,18,20,10,190,100,1
2020-01-06,001,10,12,10,11,30,315,110,1
2020-01-07,001,11,12,10,12,0,0,108,0
""",
    )
    fields, benchmark, universe = load_inputs(path)
    close = fields["close"]
    assert list(close.columns) == ["001", "002"]
    assert list(close.index) == list(pd.bdate_range("2020-01-03", periods=3))
    assert list(benchmark) == [100, 110, 108]
    assert universe.values.tolist() == [[False, True], [True, False], [False, True]]
    assert set(fields) == {
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "vwap",
        "change",
    }
    assert math.isnan(close.iloc[1, 1])
    assert math.isnan(fields["change"].iloc[2, 1])
    assert fields["change"].iloc[1, 0] == 1
    assert math.isnan(fields["vwap"].iloc[2, 0])
    assert fields["vwap"].iloc[1, 0] == pytest.approx(10.5)
    # 入池第一个交易日允许使用入池前的真实行情，退池时保留估值。
    assert evaluate("Mean($close, 2)", fields).iloc[1, 0] == 10.5
    assert close.iloc[-1, 0] == 12
    daily = forward_returns(close, 1)
    assert daily.iloc[0, 0] == pytest.approx(0.1)
    assert daily["002"].isna().all()
    assert daily.iloc[-1].isna().all()
    two_days = forward_returns(close, 2)
    assert two_days.iloc[0, 1] == pytest.approx(0.1)
    assert two_days.iloc[1:].isna().all().all()
    assert load_market_with_benchmark(path)[1].equals(benchmark)


def test_no_invented_fields_or_prices(tmp_path):
    fields, benchmark, universe = load_inputs(
        write_csv(tmp_path, f"{HEADER}\n{FIRST}\n")
    )
    assert "amount" not in fields and "vwap" not in fields
    assert benchmark is None
    assert universe.iloc[0, 0]
    assert math.isnan(fields["change"].iloc[0, 0])
    path = write_csv(tmp_path, f"{HEADER},vwap,change\n{FIRST},10.2,-1.1\n")
    derived = load_market(path)
    assert derived["amount"].iloc[0, 0] == pytest.approx(306)
    assert derived["change"].iloc[0, 0] == pytest.approx(-1.1)


@pytest.mark.parametrize("first_field", ["amount", "vwap"])
def test_future_optional_columns_do_not_rewrite_the_past(tmp_path, first_field):
    # 训练期仅报成交金额或仅报均价。第三日才增加另一字段和供应商涨跌额。
    history = [FIRST, "2020-01-06,001,10,12,10,11,30"]
    facts = {"amount": [300, 315], "vwap": [10, 10.5]}
    past = [
        f"{row},{value}" for row, value in zip(history, facts[first_field], strict=True)
    ]
    baseline = load_market(
        write_csv(tmp_path, "\n".join([f"{HEADER},{first_field}", *past]))
    )
    additional = "vwap" if first_field == "amount" else "amount"
    all_days = [
        f"{HEADER},{first_field},{additional},change",
        *(row + ",," for row in past),
        "2020-01-07,001,11,12,10,12,30,11,330,0.99"
        if first_field == "vwap"
        else "2020-01-07,001,11,12,10,12,30,330,11,0.99",
    ]
    complete = load_market(write_csv(tmp_path, "\n".join(all_days)))
    for name in ("change", "amount", "vwap"):
        pd.testing.assert_frame_equal(complete[name].iloc[:2], baseline[name])
    assert complete["change"].iloc[1, 0] == 1
    assert complete["change"].iloc[2, 0] == pytest.approx(0.99)


@pytest.mark.parametrize(
    "symbol",
    [
        "date",
        "DaTe",
        "  date ",
        "=1+1",
        " +2",
        "-10",
        "@A",
        "＝2",
        "＋3",
        "－4",
        "＠B",
        "\tT00",
        "X\nY",
        "A\x00B",
        "AB\u200bCD",
    ],
)
def test_reject_unsafe_csv_column_names(tmp_path, symbol):
    row = f'2020-01-03,"{symbol}",10,11,9,10,30'
    with pytest.raises(ValueError):
        load_market(write_csv(tmp_path, f"{HEADER}\n{row}"))


def test_preserve_ordinary_tickers_and_leading_zeroes(tmp_path):
    symbols = ["000001", "SZ000002", "600000.SH", "AAPL", "BRK.B", "BRK-B", "NA"]
    lines = [HEADER, *(f"2020-01-03,{symbol},10,11,9,10,30" for symbol in symbols)]
    fields = load_market(write_csv(tmp_path, "\n".join(lines)))
    assert list(fields["close"]) == sorted(symbols)


@pytest.mark.parametrize(
    "bad_row",
    [
        "2020-02-30,001,10,11,9,10,30",
        "2020-01-03,,10,11,9,10,30",
        "2020-01-03,001,10,11,9,10,-30",
        "2020-01-03,001,10,11,9,0,30",
        "2020-01-03,001,10,11,9,12,30",
        "2020-01-03,001,8,11,9,10,30",
        "2020-01-03,001,10,11,9,inf,30",
        "2020-01-03,001,10,11,9,10,NaN",
        "2020-01-03,001,10,11,9,,30",
        "2020-01-03,001,10,11,9,10,money",
        FIRST + "\n" + FIRST,
    ],
)
def test_reject_bad_row(tmp_path, bad_row):
    with pytest.raises(ValueError):
        load_market(write_csv(tmp_path, HEADER + "\n" + bad_row + "\n"))


@pytest.mark.parametrize(
    "body",
    [
        "date,symbol,close\n2020-01-03,001,100\n",
        f"{HEADER}\n",
        f"{HEADER},in_universe\n{FIRST},2",
        f"{HEADER},amount\n{FIRST},",
        f"{HEADER},vwap\n{FIRST},999",
        f"{HEADER},vwap,amount\n{FIRST},10,321",
        f"{HEADER},amount\n{FIRST},-1",
        f"{HEADER},benchmark_close\n{FIRST},10\n2020-01-03,002,10,11,9,10,30,11",
    ],
)
def test_reject_bad_column_or_inconsistent_units(tmp_path, body):
    with pytest.raises(ValueError):
        load_market(write_csv(tmp_path, body))


def test_standalone_benchmark(tmp_path):
    path = write_csv(tmp_path, "date,close\n2020-01-06,103\n2020-01-03,100\n")
    benchmark = load_benchmark(path)
    assert list(benchmark.index) == list(pd.bdate_range("2020-01-03", periods=2))
    assert list(benchmark) == [100, 103]
    for invalid in ["2020-01-03,100", "2020-01-06,0", "2020-01-06,inf"]:
        path = write_csv(tmp_path, "date,close\n2020-01-03,100\n" + invalid)
        with pytest.raises(ValueError):
            load_benchmark(path)


@pytest.mark.parametrize("horizon", [0, -1, 1.5, True])
def test_positive_integer_horizon(horizon):
    with pytest.raises(ValueError):
        forward_returns(pd.DataFrame({"A": [10, 20, 30]}), horizon)
