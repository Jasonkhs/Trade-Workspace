"""用可手算的日收益、跨月净值和不对称分布核验研究审计。"""

import json
from math import sqrt

import numpy as np
import pandas as pd
import pytest

from backtest.study_metrics import DAY_MS, audit_metrics, daily_sharpe


def _frame(values):
    return pd.DataFrame(
        {
            "ts": np.arange(len(values)) * DAY_MS,
            "equity_curve": values,
            "position": 0.0,
            "execution_cost": 0.0,
            "open": 100.0,
        }
    )


def test_monthly_and_daily_returns_include_first_observation_and_intraday_low():
    frame = _frame([0.7, 0.9, 0.99])
    # 1 月 31 日两个盯市点，2 月 1 日一个。初值 1 落至 0.7，日末回到 0.9。
    frame["ts"] = [30 * DAY_MS, 31 * DAY_MS - 3600000, 31 * DAY_MS]
    frame["position"] = [1, 1, 0]
    frame["execution_cost"] = [0.01, 0.0, 0.01]
    result = audit_metrics(frame)
    assert result["daily_observations"] == 2
    assert result["monthly_returns"] == pytest.approx({"1970-01": -0.1, "1970-02": 0.1})
    assert result["total_return"] == pytest.approx(-0.01)
    assert result["max_drawdown"] == pytest.approx(-0.3)
    assert result["max_drawdown_daily"] == pytest.approx(-0.1)
    assert result["execution_cost_initial_capital"] == pytest.approx(0.019)
    assert result["turnover"] == 2
    assert result["daily_sharpe"] == pytest.approx(0)
    assert result["alpha_annualized"] is result["beta"] is None
    json.dumps(result, allow_nan=False)


def test_known_market_regression():
    market = np.array([0.0, -0.03, 0.02, 0.01, 0.05])
    frame = _frame(np.cumprod(1 + 0.001 + 0.5 * market))
    frame["open"] = 100 * np.cumprod(1 + market)
    result = audit_metrics(frame)
    assert result["benchmark_return"] == pytest.approx(np.prod(1 + market) - 1)
    assert result["alpha_annualized"] == pytest.approx(0.365)
    assert result["beta"] == pytest.approx(0.5)
    assert result["dsr"] is None


def test_dsr_uses_unannualized_sharpe_and_ordinary_kurtosis():
    # 重复十次 (0, 0, 3%)。均值 1%，总体标准差 sqrt(2)%，试验样本标准差 0.2。
    returns = np.tile([0.0, 0.0, 0.03], 10)
    frame = _frame(np.cumprod(1 + returns))
    sr = sqrt(29 / 60)
    trials = [sr - 0.4, sr - 0.2, sr]
    result = audit_metrics(frame, trials)
    assert daily_sharpe(frame) == pytest.approx(sr)
    assert result["annualized_sharpe"] == pytest.approx(sr * sqrt(365))
    assert result["skewness"] == pytest.approx(1 / sqrt(2))
    assert result["kurtosis"] == pytest.approx(1.5)
    assert result["dsr_daily_threshold"] == pytest.approx(0.17056089923014)
    assert result["dsr"] == pytest.approx(0.99991023036592)
    low, high = result["bootstrap"]["mean_daily_return_ci95"]
    assert low <= 0.01 <= high
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(
    "values, trials, status",
    [
        ([1.0], [0.1, 0.2], "insufficient_days"),
        ([1.0] * 30, [0.1, 0.2], "constant_returns"),
        ([1.0, 1.1] * 15, [0.1, 0.1], "constant_trials"),
        ([1.0, 1.1] * 15, [0.2], "insufficient_trials"),
    ],
)
def test_unavailable_statistics_do_not_create_a_false_pass(values, trials, status):
    result = audit_metrics(_frame(values), trials)
    assert result["dsr"] is None
    assert result["dsr_status"] == status
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(
    "column, bad",
    [
        ("ts", 0),
        ("ts", 2 * DAY_MS),
        ("open", np.nan),
        ("equity_curve", 0.0),
        ("execution_cost", -0.1),
        ("position", np.inf),
    ],
)
def test_bad_observations_rejected(column, bad):
    frame = _frame([1.0, 1.1])
    frame.loc[1, column] = bad
    with pytest.raises(ValueError):
        audit_metrics(frame)


def test_bad_search_score_rejected():
    with pytest.raises(ValueError):
        audit_metrics(_frame([1.0, 1.1]), [0.2, np.nan])
