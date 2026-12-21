"""由审计记录生成中文报告，不额外检验窗口，不将报告送回生成器。"""

import json
from html import escape

CHAIN = {"generate": "新假设", "optimize": "定向改进", "classic": "经典提案"}
STATUS = {
    "accepted": "接受",
    "conditional": "附条件保留，不参与组合",
    "pending": "缺少有效风控结论",
    "improve": "需要改进",
    "drop@proposal": "提案无效",
    "drop@engine": "引擎淘汰",
    "drop@deepseek": "审计淘汰",
    "drop@glm": "风控拒绝",
    "drop@budget": "预算不足，未计算",
    "drop@interrupted": "中断，保留已用预算",
    "awaiting_rewrite": "等待下一轮分配",
    "rewrite_limit": "已达改写上限",
    "rewritten": "已有下一版本",
    "optimization_disabled": "本策略不启用改进",
}
VALUATION = {
    "ok": "可估值",
    "unpriced": "无法估值",
    "partial_fill": "部分未成交，余款留现金",
    "no_periods": "无完整持有期",
    "no_positions": "无持仓",
}


def _problem(metrics, key, label):
    count = metrics.get(key + "_count")
    if not count:
        return ""
    detail = f"{label} {count} 次"
    first = metrics.get("first_" + key)
    if first:
        detail += f"（首例 {first['symbol']}，信号日 {first['signal_date']}，问题日 {first['date']}）"
    return detail


def explain_reasons(reasons, report):
    """保留闸门原判与指标空值。缺少可交易价格的头寸无法与收益阈值作数值比较。"""
    train, valid = report.get("train", {}), report.get("valid", {})
    substitutions = {}
    for split, metrics in (("训练集", train), ("验证集", valid)):
        if metrics.get("net_ann_return") is None:
            details = [
                _problem(metrics, "missing_exit", "持仓缺少可成交退出价"),
                _problem(metrics, "missing_funding", "持仓缺少资金费"),
            ]
            detail = "，".join(filter(None, details)) or VALUATION.get(
                metrics.get("valuation_status"), "有效样本不足"
            )
            prefix = split + "扣费后多空年化收益"
            substitutions[prefix] = f"{prefix}无法计算，{detail}"
    for prefix, key, metrics in (
        ("训练集方向校正后 RankIC", "rank_ic_mean", train),
        ("训练集 ICIR", "rank_icir", train),
        ("训练集 IC t 值", "rank_ic_t", train),
        ("验证集 RankIC", "rank_ic_mean", valid),
        ("分层收益单调性", "monotonicity", train),
    ):
        if metrics.get(key) is None:
            substitutions[prefix] = f"{prefix}无法计算，缺少有效观测或分组估值"
    return [
        next(
            (
                text
                for prefix, text in substitutions.items()
                if reason.startswith(prefix)
            ),
            reason,
        )
        for reason in reasons
    ]


def _cell(value):
    return (
        escape(" ".join(str(value or "—").splitlines()))
        .replace("|", "&#124;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
        .replace("`", "&#96;")
    )


def export_report(pipeline, stop_labels):
    state, meta = pipeline.state, pipeline.metadata
    fmt = pipeline.format_metric
    counters = state.counters
    stop = counters.get("stop_reason")
    source = {"crypto_pilot": "公开永续合约样例", "synthetic": "合成行情"}.get(
        meta["kind"], "自备行情"
    )
    strategy = {"dual": "双链", "generation": "仅生成", "classic": "经典代码"}[
        meta["strategy"]
    ]
    lines = ["# 因子库与链历史", ""]
    if meta["mock"]:
        lines += [
            "> **Mock 离线演练**，模型均为固定替身，未通过真实模型审计。结果只供流程核验。",
            "",
        ]
    if meta["research_only"]:
        lines += ["> 本数据仅供研究，不能终审。所有数字只涉及训练及验证期。", ""]
    lines += [
        f"{strategy} · {source} · {meta['instruments']} 个币种 · {meta['bars']} 根行情（含预热）",
        "",
        f"训练期 {' 至 '.join(meta['train'])}，验证期 {' 至 '.join(meta['valid'])}。",
        f"完成 {counters['round']} 轮，共 {len(state.chains)} 个提案，"
        f"窗口试验 {counters['n_tried']}/{meta['loop']['max_total_trials']} 次。"
        f"{stop_labels.get(stop, '等待后续处理')}。",
        "",
        "## 候选总览",
        "",
        "RankIC 衡量因子排序与未来收益排序的一致程度。净年化用小数表示，已扣除模型中的成本。缺少退出价或资金费时，净收益无法计算。",
        "",
    ]
    if state.chains:
        lines += [
            "| 编号 | 假设 | 链 | 结论 | 训练 RankIC | 验证 RankIC | 验证净年化 | 验证估值 |",
            "|---|---|---|---|---:|---:|---:|---|",
        ]
    for item in state.chains:
        engine = item["engine_report"] or {}
        train, valid = engine.get("train", {}), engine.get("valid", {})
        lines.append(
            f"| {item['id']} | {_cell(item['name'])} | {CHAIN[item['chain']]} | "
            f"{STATUS[item['result']]} | {fmt(train.get('rank_ic_mean'))} | "
            f"{fmt(valid.get('rank_ic_mean'))} | {fmt(valid.get('net_ann_return'))} | "
            f"{VALUATION.get(valid.get('valuation_status'), '未评价')} |"
        )
    if state.library:
        lines += [
            "",
            "## 因子库",
            "",
            "| 因子 | 类别 | 方向 | 窗口 | 状态 | 训练 RankIC | 训练 ICIR | 验证 RankIC | 验证净年化 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    for entry in state.library:
        train, valid = entry["train"], entry["valid"]
        lines.append(
            f"| {_cell(entry['name'])} | {_cell(entry.get('category'))} | {entry['direction']} | "
            f"{entry['window']} | {STATUS[entry['status']]} | {fmt(train.get('rank_ic_mean'))} | "
            f"{fmt(train.get('rank_icir'))} | {fmt(valid.get('rank_ic_mean'))} | "
            f"{fmt(valid.get('net_ann_return'))} |"
        )
    if not state.library:
        lines += ["", "暂无通过全部审查的入库候选。"]
    portfolio = pipeline.portfolio_report()
    if portfolio:
        lines += [
            "",
            "## 已接受因子的等权组合",
            "",
            "```json",
            json.dumps(portfolio, ensure_ascii=False, indent=2),
            "```",
        ]

    if state.chains:
        lines += ["", "## 逐项审查与谱系"]
    for item in state.chains:
        engine = item["engine_report"] or {}
        train, valid = engine.get("train", {}), engine.get("valid", {})
        ds, glm = item["evaluator_report"] or {}, item["risk_review"] or {}
        stopping = item["stop_reason"]
        reasons = item["reasons"]
        if item["result"] == "drop@engine":
            reasons = explain_reasons(reasons, engine)
        lines += [
            "",
            f"### {item['id']} · {_cell(item['name'])} · {CHAIN[item['chain']]}",
            "",
            f"- 第 {item['round']} 轮，根假设 {item['root_id']}，父本 {item['parent_id'] or '无'}，版本 {item['version']}。",
            f"- 经济逻辑为{_cell(item.get('logic'))}。方向 {_cell(item['direction'])}，修改理由 {_cell(item['change_reason'])}。",
            f"- 公式 {_cell(item['formula'])}。声明窗口 {item['windows']}，实际计数 {engine.get('attempted_windows', [])}，选中 {_cell(engine.get('chosen_window'))}。",
            f"- 训练 RankIC {fmt(train.get('rank_ic_mean'))}、净年化 {fmt(train.get('net_ann_return'))}，"
            f"验证 RankIC {fmt(valid.get('rank_ic_mean'))}、净年化 {fmt(valid.get('net_ann_return'))}。",
            f"- 引擎 {_cell(engine.get('code_verdict', {}).get('verdict'))}，"
            f"DeepSeek {_cell(ds.get('verdict'))}，GLM {_cell(glm.get('verdict'))}。",
            f"- {STATUS[item['result']]}。{_cell('。'.join(reasons))}。",
            f"- 分支状态为{STATUS.get(stopping, stop_labels.get(stopping, '等待后续处理'))}。",
        ]
        for split, metrics in (("训练期", train), ("验证期", valid)):
            unfilled = _problem(metrics, "unfilled_entry", "入场未成交")
            if unfilled:
                lines.append(f"- {split}{_cell(unfilled)}，未成交份额留作现金。")
        if item["result"] == "conditional":
            lines.append(f"- 保留条件为{_cell('。'.join(glm['required_changes']))}。")
    lines += [
        "",
        "完整指标和审查原文见 state/chains.json，研究协议与行情指纹见 state/run.json。",
    ]
    reports = pipeline.run_dir / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "factor_library.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
