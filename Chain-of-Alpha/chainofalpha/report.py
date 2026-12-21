"""单次研究的本地报告。只使用内嵌 CSS 和 SVG，不执行脚本，不请求外部资源。"""

from __future__ import annotations

import math
from collections import Counter
from html import escape
from pathlib import Path

import pandas as pd

from .config import Config

_STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f3f6f5;color:#163231;font:15px/1.65 system-ui,'Microsoft YaHei',sans-serif}
main{max-width:1120px;margin:auto;padding:44px 28px 70px}
h1,h2,p{margin:0} h1{font-size:clamp(27px,4vw,38px);letter-spacing:-.035em}
h2{font-size:20px;letter-spacing:-.02em;margin-bottom:6px}
header{padding-bottom:24px;border-bottom:2px solid #163231}
small,.note,footer{color:#526a69;font-size:14px} small{display:block;font-weight:600}
.tag{color:#096b65;font-size:13px;font-weight:700;letter-spacing:.12em}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin:20px 0}
.tile,section{padding:20px;background:#fff;border:1px solid #d6e2df;border-radius:13px}
.tile b{font-size:26px;font-weight:650;line-height:1.5;font-variant-numeric:tabular-nums}
section{margin-top:18px;padding:24px}
.warning{margin-top:16px;background:#fff4df;color:#714400;border-left:4px solid #d69a37;padding:10px 14px}
.figure{margin:18px -6px 5px;overflow:auto}
svg{display:block;width:100%;min-width:530px;font:14px system-ui,sans-serif;fill:#4d6664;font-variant-numeric:tabular-nums}
.legend{display:flex;flex-wrap:wrap;gap:18px;margin:10px 0;font-size:14px;font-weight:600}
.legend span:before{content:'';display:inline-block;margin:0 7px 4px 0;width:21px;border-top:3px solid #04776e}
.legend span:nth-child(2):before{border-top:3px dashed #a36912}
.scroll{overflow:auto;margin-top:15px} table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
td,th{border-bottom:1px solid #dbe6e4;text-align:right;padding:12px 10px;vertical-align:top}
td:first-child,th:first-child{text-align:left}
th{background:#edf4f2;white-space:nowrap;font-weight:600}
code{display:block;overflow-wrap:anywhere;color:#1b5352;font-size:13px;margin-top:4px}
td:first-child{min-width:245px;max-width:480px;overflow-wrap:anywhere}
.reasons{display:flex;flex-wrap:wrap;gap:10px;margin:12px 0}
.reasons span{background:#edf3f2;padding:5px 10px;border-radius:5px;font-size:14px}
footer{margin-top:20px;overflow-wrap:anywhere}
@media(max-width:740px){main{padding:22px 14px}.tiles{grid-template-columns:repeat(2,1fr);gap:8px}
.tile{padding:13px}.tile b{font-size:22px}section{padding:16px}}
@media print{body{background:#fff}main{padding:0}section,.tile,tr{break-inside:avoid}
.scroll{overflow:visible}td:first-child{min-width:170px}td,th{padding:8px;font-size:11px}}
"""

_PROVIDERS = {"openai": "兼容模型接口", "replay": "本地提案回放", "offline": "离线模板"}
_CHAINS = {
    "dual": "生成和优化双链",
    "generation": "仅生成",
    "optimization": "单种子连续优化",
}
_REASONS = {
    "rank_ic": "RankIC 不足或不可算",
    "rank_icir": "RankICIR 不足或不可算",
    "turnover": "换手过高或不可算",
    "diversity": "多样性不足或不可算",
    "duplicate": "重复公式",
    "invalid_expression": "公式无效",
    "invalid_response": "提案格式不符",
}


def _number(number, spec=".4f") -> str:
    return format(number, spec) if number is not None and math.isfinite(number) else "—"


def _tile(label, value, note) -> str:
    return f'<div class="tile"><small>{label}</small><b>{value}</b><div class="note">{note}</div></div>'


def _chart(dates: list, curves: list[list[float]], title: str, *, percent: bool) -> str:
    """以交易日等距绘图，包含首笔交易前的起始净值或零超额。"""
    low, high = min(map(min, curves)), max(map(max, curves))
    padding = (high - low) * 0.1 if high != low else 0.01
    low, high = low - padding, high + padding

    def x(index):
        return 96 + 830 * index / (len(dates) - 1)

    def y(value):
        return 19 + 203 * (high - value) / (high - low)

    parts = [
        f'<div class="figure"><svg viewBox="0 0 960 264" role="img" aria-label="{title}"><title>{title}</title>'
    ]
    for i in range(5):
        value = low + i * (high - low) / 4
        label = _number(value, ".2%" if percent else ".4f")
        parts.append(
            f'<path d="M96,{y(value):.2f}H926" stroke="#deebe7"/>'
            f'<text x="85" y="{y(value) + 5:.2f}" text-anchor="end">{label}</text>'
        )
    ticks = {round(i * (len(dates) - 1) / 4) for i in range(5)}
    for index in sorted(ticks):
        anchor = "end" if index == len(dates) - 1 else "middle"
        parts.append(
            f'<text x="{x(index):.2f}" y="251" text-anchor="{anchor}">{dates[index]:%Y-%m-%d}</text>'
        )
    baseline = y(0 if percent else 1)
    parts.append(
        f'<path d="M96,{baseline:.2f}H926" stroke="#899f9b" stroke-dasharray="3 4"/>'
    )
    for index in reversed(range(len(curves))):
        curve = curves[index]
        points = " ".join(f"{x(i):.2f},{y(value):.2f}" for i, value in enumerate(curve))
        color = "#a36912" if index else "#04776e"
        dash = ' stroke-dasharray="7 4"' if index else ""
        parts.append(
            f'<polyline fill="none" points="{points}" stroke="{color}"{dash} stroke-width="2.6" stroke-linejoin="round"/>'
            f'<circle cx="926" cy="{y(curve[-1]):.2f}" r="4" fill="{color}"/>'
        )
    return "".join(parts) + "</svg></div>"


def _performance(ledger, start, test, config):
    dates = [start, *ledger.index]
    portfolio = [1, *ledger["nav"]]
    curves = [portfolio]
    legend = f"<span>组合 {_number(portfolio[-1])}</span>"
    excess_chart = ""
    if "benchmark_nav" in ledger:
        curves.append([1, *ledger["benchmark_nav"]])
        legend += f"<span>基准 {_number(curves[-1][-1])}</span>"
        excess = [0, *(ledger["excess_nav"] - 1)]
        excess_chart = (
            "<section><h2>累计超额收益</h2>"
            '<p class="note">先以每天的组合净收益率减去同日指数收益率，再将 1 加上每日差值连乘并减 1。</p>'
            f'<div class="legend"><span>期末 {_number(excess[-1], ".2%")}</span></div>'
            + _chart(dates, [excess], "累计超额收益", percent=True)
            + "</section>"
        )
    trade = (
        "按当日收盘价交易，假定收盘信号可即时成交，可能偏乐观。"
        if config.execution_lag == 0
        else "信号在下一交易日收盘时执行。"
    )
    stats = (
        _tile(
            "测试期 RankIC",
            _number(test["rank_ic"]),
            f"{test['valid_days']} 个有效截面",
        )
        + _tile("组合期末净值", _number(test["final_nav"]), "起始净值 1，已扣买卖费用")
        + _tile(
            "年化超额收益",
            _number(test["excess_annualized_return"], ".2%"),
            "日均超额收益乘年交易日数",
        )
        + _tile(
            "超额信息比率 IR",
            _number(test["excess_ir"], ".3f"),
            "年化超额收益除以年化波动",
        )
    )
    return (
        f'<div class="tiles">{stats}</div><section><h2>测试期净值</h2>'
        f'<p class="note">{start:%Y-%m-%d} 至 {dates[-1]:%Y-%m-%d}，共 {len(ledger)} 个持有区间。{trade}</p>'
        f'<div class="legend">{legend}</div>'
        + _chart(dates, curves, "组合与可用基准的净值", percent=False)
        + f'<p class="note">买入费率 {config.open_cost:.3%}，卖出费率 {config.close_cost:.3%}。'
        f"组合净收益按日算术年化为 {_number(test['annualized_return'], '.2%')}，"
        f"对应比率为 {_number(test['ir'], '.3f')}。末日持仓按收盘价估值，未强制平仓。</p></section>"
        + excess_chart
    )


def _selection(selected, config):
    if not selected:
        return "<section><h2>没有因子通过筛选</h2><p>本轮没有可训练的因子，未生成模型或测试结果。</p></section>"
    rows = []
    for row in selected:
        metrics = "".join(
            f"<td>{_number(row['metrics'][key])}</td>"
            for key in (
                "rank_ic",
                "rank_icir",
                "turnover",
                "diversity",
            )
        )
        rows.append(
            f"<tr><td><b>#{row['id']} · {escape(row['factor_name'])}</b>"
            f"<code>{escape(row['factor_expression'])}</code>"
            f'<div class="note">{escape(row["description"])}</div></td>{metrics}</tr>'
        )
    return (
        '<section><h2>入选因子</h2><p class="note">使用训练和验证数据筛选。RankIC 衡量因子排名与未来收益排名的相关程度，'
        "RankICIR 是每日 RankIC 的均值除以样本标准差。两项越高越好。</p>"
        '<div class="scroll"><table><thead><tr><th>名称和公式</th>'
        f"<th>RankIC ≥ {config.min_rank_ic:g}</th><th>RankICIR ≥ {config.min_rank_icir:g}</th>"
        f"<th>换手 ≤ {config.max_turnover:g}</th><th>多样性 ≥ {config.min_diversity:g}</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></section>"
    )


def write_report(
    output: Path,
    config: Config,
    summary: dict,
    history: list[dict],
    selected: list[dict],
    *,
    ledger: pd.DataFrame | None = None,
    start=None,
) -> None:
    """所有外部提供的描述、名称和公式仅作为转义后的文本展示。"""
    synthetic = summary["data_source"] == "synthetic_demo"
    source = "合成行情" if synthetic else "导入的本地 CSV"
    notes = []
    if synthetic:
        notes.append("合成行情刻意设置了延续性趋势，仅用于验证程序，不能代表真实收益。")
    if config.provider == "offline":
        notes.append("离线模板按反馈调整表达式，本次未调用大语言模型。")
    if not summary["benchmark"]:
        notes.append("未提供基准指数，无法计算超额收益与超额信息比率。")
    if summary["status"] == "mined":
        notes.append("本次仅挖掘因子，未训练模型或查看测试期表现。")
    if ledger is not None and summary["test"]["unpriced_days"]:
        notes.append(
            f"持仓有 {summary['test']['unpriced_days']} 天缺少报价，期间以最近报价冻结估值。"
        )
    if ledger is not None and summary["test"]["cash_exit_days"]:
        notes.append(
            f"有 {summary['test']['cash_exit_days']} 天没有可排名的股票，已卖出可交易持仓并计入费用。"
        )
    banner = '<div class="warning">' + "<br>".join(notes) + "</div>" if notes else ""
    rejections = Counter(key for row in history for key in row["rejected_by"])
    reasons = [
        f"<span>{_REASONS[key]} · {count}</span>"
        for key, count in rejections.most_common()
    ]
    excluded = summary["accepted"] - len(selected)
    if excluded:
        reasons.append(f"<span>通过但排名在前 {config.top_k} 之外 · {excluded}</span>")
    seeds = sum(row["stage"] == "generation" for row in history)
    performance = (
        _performance(ledger, start, summary["test"], config)
        if ledger is not None
        else ""
    )
    document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Chain-of-Alpha · 因子研究</title><style>{_STYLE}</style></head><body><main>
<header><p class="tag">CHAIN-OF-ALPHA · {source}</p>
<h1>从 {len(history)} 次提案中选出 {len(selected)} 个因子</h1>
<p>{_PROVIDERS[config.provider]} · {_CHAINS[config.strategy]} · 预测未来 {config.horizon} 个交易日</p>
<p class="note">训练期 {config.train_start} 至 {config.train_end}，验证截至 {config.valid_end}，随机种子 {config.seed}。</p>
{banner}</header>
{performance}
<section><h2>筛选过程</h2><p>生成 {seeds} 个种子，尝试优化 {len(history) - seeds} 次。{summary["accepted"]} 个因子满足四项条件，按 RankIC 从高到低最多取 {config.top_k} 个。</p>
<div class="reasons">{"".join(reasons) or "全部入选"}</div>
<p class="note">一条提案可能同时触发多个拒绝原因。逐轮反馈保存在 history.jsonl。</p></section>
{_selection(selected, config)}
<footer>数值不可定义时显示长横线。历史检验不能保证未来表现。详细运行参数见 config.json，统计值见 summary.json。</footer>
</main></body></html>"""
    (output / "report.html").write_text(document, encoding="utf-8")
