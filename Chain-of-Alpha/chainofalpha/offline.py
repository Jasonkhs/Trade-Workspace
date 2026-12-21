"""离线演示的确定性提案器。使用人工模板和真实评价反馈，不能冒充论文中的大模型。"""

from __future__ import annotations

import random

# 表 5 的三条表达式按原式保留，描述重新表述。所需字段缺失时跳过。
PAPER_CASES = (
    (
        "VWAP_Stability_Enhance",
        "Div(Sub($close, Mean($vwap, 2)), Std($amount, 5))",
        "收盘相对近两日成交均价的偏离，用成交额波动缩放。",
    ),
    (
        "Volume_Adjusted_Mean_Corr",
        "Corr(Rank($close, 5), Rank($amount, 5), 5)",
        "近期收盘价和成交额的时间序列排名是否同向变化。",
    ),
    (
        "VWAP_Flow_Variance_Optimization",
        "Div(Abs(Sub($close, $vwap)), Add(Sum(Var($amount, 2), 4), 1))",
        "以成交额方差的累积量缩放收盘相对成交均价的绝对偏离。",
    ),
)


def _generate(context: dict, rng: random.Random) -> tuple[str, str, str]:
    available = context["fields"]
    cases = [
        case
        for case in PAPER_CASES
        if all(
            f"${field}" not in case[1] or field in available
            for field in ("amount", "vwap")
        )
    ]
    number = context["seed_number"] - 1
    if number < len(cases):
        return cases[number]

    # 独立于成交金额数据的候选系列，也适合只有开高低收量的长表。
    offset = number - len(cases)
    recent = context["effective"][-6:] + context["deprecated"][-6:]
    windows = [3, 5, 10, 15, 20, 30, 45, 60, 90, 120]
    window = windows[(offset // 6) % len(windows)]
    if offset >= 6 * len(windows):
        window = rng.randint(2, 240)
    candidates = [
        (
            "动量",
            f"Div(Delta($close,{window}),Ref($close,{window}))",
            "过去一段时间的累计涨幅。",
        ),
        (
            "日内",
            f"Mean(Div(Sub($close,$open),$open),{window})",
            "开盘至收盘涨幅的近期均值。",
        ),
        (
            "位置",
            f"Mean(Div(Sub($close,$low),Sub($high,$low)),{window})",
            "收盘在日内高低区间中的相对位置。",
        ),
        ("流量", f"Div($volume,Mean($volume,{window}))", "成交量相对近期均值的倍数。"),
        (
            "低波动",
            f"Sub(0,Std(Div($change,Ref($close,1)),{window}))",
            "单日涨幅波动较小的股票得分较高。",
        ),
        (
            "量价",
            f"Corr(Div($close,$open),$volume,{window})",
            "日内相对价格与成交量的关联。",
        ),
    ]
    # 对刚被评估过的结构降优先级，优先换一个计算方向。
    seen = [record["factor_name"].split("_")[0] for record in recent]
    start = offset % len(candidates)
    ordered = candidates[start:] + candidates[:start]
    name, expression, description = min(ordered, key=lambda item: seen.count(item[0]))
    return f"{name}_{window}", expression, description


def _refine(context: dict, rng: random.Random) -> tuple[str, str, str, str]:
    seed = context["history"][0]
    previous = context["history"][-1]
    expression = seed["factor_expression"]
    rejected = previous["rejected_by"]
    step = context["step"]
    window = 2 + (step - 1) % 60
    variants = [
        (f"Mean({expression},{window})", "对近期值求均值，检验换手和稳定性是否改善。"),
        (
            f"Rank({expression},{window + 5})",
            "改为近期百分位，考察是否能降低与已有因子的相似度。",
        ),
        (
            f"Sub({expression},Mean({expression},{window + 3}))",
            "检验偏离近期水平的部分是否更有预测力。",
        ),
        (
            f"Div({expression},Add(Std({expression},{window + 3}),0.000001))",
            "用近期波动缩放以检验异常值影响。",
        ),
    ]
    if "turnover" in rejected or "rank_icir" in rejected:
        preferred = 0
    elif "diversity" in rejected:
        preferred = 1
    elif "rank_ic" in rejected:
        preferred = 2
    else:
        preferred = (step + rng.randrange(len(variants))) % len(variants)
    seen = {record["factor_expression"] for record in context["history"]}
    ordered = variants[preferred:] + variants[:preferred]
    proposal, reason = next(
        (item for item in ordered if item[0] not in seen), ordered[0]
    )
    return f"{seed['factor_name']}_v{step}", proposal, seed["description"], reason


class Offline:
    """供无密钥的算法演示和自有行情预检使用。"""

    def __init__(self, seed: int):
        self.seed = seed

    def __call__(self, context: dict) -> dict:
        rng = random.Random(self.seed + context["id"] * 1009)
        if context["stage"] == "generation":
            name, expression, description = _generate(context, rng)
            reason = ""
        else:
            name, expression, description, reason = _refine(context, rng)
        return {
            "factor_name": name,
            "factor_expression": expression,
            "description": description,
            "reason": reason,
        }
