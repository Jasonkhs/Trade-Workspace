"""离线演练的固定提案顺序。两种公式策略共享假设池，经典模式走原沙箱。"""

from .expressions import inspect_formula

# 名称、类别、机制、受限公式、方向、窗口和经典模式等价的计算式。
_POOL = [
    (
        "rev_ret",
        "反转",
        "短期价格过度反应后回归",
        "Sub(Div($close,Ref($close,W)),1)",
        "negative",
        [1, 3, 5],
        "c / c.shift(window) - 1",
    ),
    (
        "funding_mean",
        "资金费率",
        "高费率反映多头拥挤",
        "Mean($funding_rate,W)",
        "negative",
        [3, 7, 14],
        "data['funding_rate'].rolling(window).mean()",
    ),
    (
        "low_vol",
        "波动率",
        "高波动资产易被高估",
        "Std(Log(Div($close,Ref($close,1))),W)",
        "negative",
        [10, 20, 30],
        "np.log(c / c.shift(1)).rolling(window).std()",
    ),
    (
        "taker_buy",
        "情绪",
        "主动买单主导时追涨盘易拥挤",
        "Mean($taker_buy_ratio,W)",
        "negative",
        [3, 5, 10],
        "data['taker_buy_ratio'].rolling(window).mean()",
    ),
    (
        "relative_volume",
        "流动性",
        "集中放量反映投机需求升温",
        "Div($quote_volume,Mean($quote_volume,W))",
        "negative",
        [5, 10, 20],
        "data['quote_volume'] / data['quote_volume'].rolling(window).mean()",
    ),
    (
        "range_mean",
        "振幅",
        "日内分歧大可能抬高风险溢价",
        "Mean(Div(Sub($high,$low),$close),W)",
        "positive",
        [5, 10, 20],
        "((data['high'] - data['low']) / c).rolling(window).mean()",
    ),
    (
        "price_position",
        "趋势",
        "价格处于近期高位时动量可能延续",
        "Rank($close,W)",
        "positive",
        [10, 20, 40],
        "c.rolling(window).rank(pct=True)",
    ),
    (
        "funding_change",
        "资金费率",
        "费率跳升反映杠杆需求快速累积",
        "Delta($funding_rate,W)",
        "negative",
        [1, 3, 7],
        "data['funding_rate'].diff(window)",
    ),
    (
        "flow_stability",
        "情绪",
        "主动买入占比剧变时交易者分歧扩大",
        "Std($taker_buy_ratio,W)",
        "negative",
        [5, 10, 20],
        "data['taker_buy_ratio'].rolling(window).std()",
    ),
    (
        "liquidity_shock",
        "流动性",
        "单位成交额对应的大幅波动代表冲击成本较高",
        "Mean(Div(Abs(Log(Div($close,Ref($close,1)))),$quote_volume),W)",
        "positive",
        [5, 10, 20],
        "(np.log(c / c.shift(1)).abs() / data['quote_volume']).rolling(window).mean()",
    ),
    (
        "close_location",
        "量价",
        "收盘偏向日内高点反映持续买压",
        "Mean(Div(Sub($close,$low),Sub($high,$low)),W)",
        "positive",
        [3, 7, 14],
        "((c - data['low']) / (data['high'] - data['low'])).rolling(window).mean()",
    ),
    (
        "peak_distance",
        "反转",
        "远离近期高点后恐慌卖盘可能耗尽",
        "Div($close,Max($close,W))",
        "negative",
        [7, 14, 28],
        "c / c.rolling(window).max()",
    ),
    (
        "funding_risk",
        "资金费率",
        "费率波动大意味着杠杆需求不稳定",
        "Std($funding_rate,W)",
        "negative",
        [7, 14, 28],
        "data['funding_rate'].rolling(window).std()",
    ),
    (
        "price_volume",
        "量价",
        "放量与涨幅同步可能反映价格发现",
        "Corr(Log(Div($close,Ref($close,1))),$quote_volume,W)",
        "positive",
        [5, 10, 20],
        "np.log(c / c.shift(1)).rolling(window).corr(data['quote_volume'])",
    ),
    (
        "trend_quality",
        "趋势",
        "较少折返的上涨可能反映稳定买盘",
        "Div(Delta($close,W),Sum(Abs(Delta($close,1)),W))",
        "positive",
        [7, 14, 28],
        "c.diff(window) / c.diff(1).abs().rolling(window).sum()",
    ),
    (
        "price_deviation",
        "反转",
        "价格偏离移动均值时套利需求回升",
        "Div($close,Mean($close,W))",
        "negative",
        [5, 10, 20],
        "c / c.rolling(window).mean()",
    ),
    (
        "downside",
        "波动率",
        "下行波动较大时风险承受力受限",
        "Mean(Abs(Sub($close,Max($close,2))),W)",
        "negative",
        [5, 10, 20],
        "(c - c.rolling(2).max()).abs().rolling(window).mean()",
    ),
]


def propose(payload):
    if payload["task"] == "optimize":
        parent = payload["parent"]
        # 只改变平滑方法或加入短窗稳健过滤，绝不读取验证结果或反转方向。
        formula = parent["formula"]
        if formula == "Mean($funding_rate,W)":
            formula = "Med($funding_rate,W)"
            reason = "离线演练，使用滚动中位数降低单次异常结算对拥挤度的影响"
        else:
            formula = f"Med({formula},3)"
            reason = "离线演练，对原始信号增加三期中位数过滤，减少单期扰动"
        return [
            {
                **{
                    key: parent[key]
                    for key in (
                        "name",
                        "category",
                        "logic",
                        "direction",
                        "fields",
                        "windows",
                        "failure_regime",
                    )
                },
                "parent_id": parent["id"],
                "formula": formula,
                "change_reason": reason,
            }
        ]

    pool = []
    for name, category, logic, formula, direction, windows, code in _POOL:
        _, _, fields, _ = inspect_formula(formula)
        if not set(fields).issubset(payload["available_fields"]):
            continue
        prop = {
            "name": name,
            "category": category,
            "logic": logic,
            "formula": formula,
            "direction": direction,
            "fields": fields,
            "windows": windows[: payload.get("max_windows", 3)],
            "failure_regime": "单边行情或市场流动性骤变",
        }
        if payload["task"] == "propose_factors":
            prop["code"] = (
                "def compute(data, window):\n    c = data['close']\n    return " + code
            )
        pool.append(prop)
    start = payload.get("offset", 0)
    return pool[start : start + payload["num_factors"]]
