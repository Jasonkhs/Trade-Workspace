"""按同步观测估计小时风险，在交接时复查矩阵和期限。"""

from __future__ import annotations

import math
from decimal import Decimal
from statistics import covariance, stdev

from .contracts import HOUR, check_header, finite, instant, instruments, positive, text


def check_covariance(matrix, ids, *, tolerance=1e-12):
    """BTC 首版至多两条腿。主子式非负等价于方差非负且相关系数绝对值不超过一。"""
    n = len(instruments(ids))
    if (
        not isinstance(matrix, list)
        or len(matrix) != n
        or any(not isinstance(r, list) or len(r) != n for r in matrix)
    ):
        raise ValueError("covariance 维度不匹配")
    data = [[finite(x, "covariance") for x in row] for row in matrix]
    if n > 2 or not 0 <= finite(tolerance, "tolerance") <= 1e-8:
        raise ValueError("超出首版风险维度或数值容差范围")
    if any(data[i][i] < 0 for i in range(n)):
        raise ValueError("covariance 不是半正定矩阵")
    if n == 1:
        return
    # 分别取平方根，避免先相乘时上溢或下溢。容差施加在无量纲相关系数上。
    limit = math.sqrt(data[0][0]) * math.sqrt(data[1][1])
    upper, lower = data[0][1], data[1][0]
    if abs(upper - lower) > tolerance * limit:
        raise ValueError("covariance 不对称")
    if max(abs(upper), abs(lower)) > limit * (1 + tolerance):
        raise ValueError("covariance 不是半正定矩阵")


def validate_risk(risk, ids, horizon, at, *, min_samples=2):
    check_header(risk, at=at)
    products = instruments(ids)
    if risk["instrument_ids"] != products:
        raise ValueError("instrument_ids 顺序不匹配")
    if risk["horizon"] != horizon or horizon != "1h":
        raise ValueError("horizon 期限不一致")
    if (
        not 0 < finite(risk["es_alpha"], "es_alpha") < 1
        or finite(risk["expected_shortfall"], "expected_shortfall") < 0
    ):
        raise ValueError("尾部损失或置信水平无效")
    samples = positive(risk["effective_sample_size"], "effective_sample_size")
    window = positive(risk["estimation_window"], "estimation_window")
    if samples < positive(min_samples, "min_samples") or samples > window:
        raise ValueError("共同有效样本不足")
    if not 0 <= finite(risk["missing_ratio"], "missing_ratio") < 1:
        raise ValueError("missing_ratio 无效")
    text(risk["risk_version"], "risk_version")
    text(risk["estimator"], "estimator")
    if not isinstance(risk["shrinkage_params"], dict):
        raise ValueError("shrinkage_params 应为字典")
    check_covariance(risk["covariance"], products)
    if len(risk["volatility"]) != len(products):
        raise ValueError("volatility 维度不匹配")
    for idx, sigma in enumerate(risk["volatility"]):
        if finite(sigma, "volatility") < 0 or not math.isclose(
            sigma, math.sqrt(risk["covariance"][idx][idx]), rel_tol=1e-10
        ):
            raise ValueError("volatility 与 covariance 对角不一致")


def validate_forecast(forecast, ids, horizon, at):
    check_header(forecast, at=at)
    products = instruments(ids)
    if forecast["instrument_ids"] != products:
        raise ValueError("instrument_ids 顺序不一致")
    if horizon != "1h" or forecast["horizon"] != horizon:
        raise ValueError("horizon 不匹配")
    if forecast["return_definition"] != "simple_gross_decimal_1h":
        raise ValueError("return_definition 未登记")
    if "covariance" in forecast:
        raise ValueError("预测不能携带 covariance")
    for key in ("method", "forecast_version"):
        text(forecast[key], key)
    for key in ("expected_return", "expected_return_se"):
        if len(forecast[key]) != len(products):
            raise ValueError(f"{key} 维度不匹配")
        for value in forecast[key]:
            if finite(value, key) < 0 and key == "expected_return_se":
                raise ValueError("expected_return_se 不能为负")


def _tail_mean(losses, alpha):
    """等概率样本按最差部分的质量加权，跨分位点只取所需概率。"""
    count = len(losses) * (1 - alpha)
    ordered = sorted(losses, reverse=True)
    mass = math.fsum(
        loss * max(0, min(1, count - index)) for index, loss in enumerate(ordered)
    )
    return max(0.0, mass / count)


def calculate_risk(products, bars, end, lookback, min_coverage, es_alpha, horizon):
    if horizon != "1h":
        raise ValueError("仅支持 1h 风险模型")
    if (
        not 0 < finite(min_coverage, "min_coverage") <= 1
        or not 0 < finite(es_alpha, "es_alpha") < 1
    ):
        raise ValueError("min_coverage 或 es_alpha 不合格")
    price = {
        (r["instrument_id"], instant(r["close_time"])): Decimal(r["close"])
        for r in bars
    }
    returns = []
    for offset in range(lookback - 1, -1, -1):
        t = end - offset * HOUR
        if all(
            (instrument, t) in price and (instrument, t - HOUR) in price
            for instrument in products
        ):
            returns.append(
                [
                    float(price[(ident, t)] / price[(ident, t - HOUR)] - 1)
                    for ident in products
                ]
            )
    count = len(returns)
    result = dict(
        horizon=horizon,
        instrument_ids=products,
        volatility=None,
        covariance=None,
        es_alpha=es_alpha,
        expected_shortfall=None,
        estimation_window=lookback,
        effective_sample_size=count,
        missing_ratio=1 - count / lookback,
        estimator="sample-covariance/equal-weight-hourly-ES-loss-ratio",
        shrinkage_params={},
        risk_version="common-sample-v1",
    )
    if count < 2 or count / lookback < min_coverage:
        return result, ["INSUFFICIENT_COMMON_SAMPLE"]
    columns = list(zip(*returns, strict=True))
    matrix = [[covariance(a, b) for b in columns] for a in columns]
    check_covariance(matrix, products)
    result.update(
        volatility=[stdev(x) for x in columns],
        covariance=matrix,
        expected_shortfall=_tail_mean(
            [-math.fsum(row) / len(products) for row in returns], es_alpha
        ),
    )
    return result, []
