"""研究报告的本机静态视图。外部值只能成为纯文本或经校验的数值。"""

from __future__ import annotations

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from html import escape
from pathlib import Path

from v5.data.contracts import instant

from .charts import chart

VERDICTS = {
    "not_run": "未测",
    "unregistered": "旧对照缺少登记",
    "failed": "对照中断",
    "matched": "同口径一致",
    "mismatch": "存在差异",
    "no_trades": "无成交可核",
}
STATUS = {
    "drop": "淘汰",
    "conditional": "仅供研究",
    "accepted": "已登记",
    "improve": "待改进",
}


def esc(value):
    return escape(str(value), quote=True)


def pct(value):
    return f"{value:+.2%}" if value else "0.00%"


def points(value, digits=2):
    return f"{value * 100:+.{digits}f} 个百分点"


def when(value):
    if value is None:
        return "无记录"
    dt = (
        datetime.fromtimestamp(value / 1000, UTC)
        if isinstance(value, int)
        else instant(value)
    )
    return dt.strftime("%Y-%m-%d %H:%M")


def table(head, rows):
    headers = "".join(f'<th scope="col">{esc(value)}</th>' for value in head)
    body = "".join(
        "<tr>" + "".join(f"<td>{esc(value)}</td>" for value in row) + "</tr>"
        for row in rows
    )
    return f'<div class="scroll"><table><thead><tr>{headers}</tr></thead><tbody>{body}</tbody></table></div>'


def section(name, title, content, suffix=""):
    return (
        f'<section id="{name}"><div class="section-head"><h2>{esc(title)}</h2>'
        f'<span class="hint">{esc(suffix)}</span></div>{content}</section>'
    )


def note(text, *, warning=False):
    return f'<p class="note{" warn" if warning else ""}">{esc(text)}</p>'


def tile(title, value, detail, *, style=""):
    return (
        f'<article><small>{esc(title)}</small><strong class="{style}">{esc(value)}</strong>'
        f'<p class="hint">{esc(detail)}</p></article>'
    )


def metrics(rows):
    return (
        '<div class="metrics">'
        + "".join(
            f"<div><small>{esc(label)}</small><b>{esc(value)}</b></div>"
            for label, value in rows
        )
        + "</div>"
    )


def _headline(model):
    protocol, source, trades = model["protocol"], model["source"], model["trades"]
    s = model["report"]["summary"]
    verdict = model["comparison"]["verdict"]
    label = "合成行情演练" if source["source_kind"] == "synthetic" else "已见开发数据"
    badge = f"Freqtrade · {VERDICTS[verdict]}"
    boxes = [
        tile(
            "策略净收益",
            pct(s["net_return"]),
            f"以 1 起算，期末净值 {s['net_return'] + 1:.4f}",
            style="pos" if s["net_return"] >= 0 else "neg",
        ),
        tile(
            "买入持有",
            pct(s["benchmark_return"]),
            f"策略相对持有 {points(s['excess_return'])}",
        ),
        tile(
            "最大回撤",
            f"{s['max_drawdown']:.2%}",
            f"平均持仓比例 {s['exposure_mean']:.1%}",
            style="neg",
        ),
        tile(
            "完整进出",
            f"{s['trades']:,} 对",
            f"{len(trades):,} 笔模拟成交 · 单边费率 {float(model['frozen']['versions']['fee_rate']):.3%}",
        ),
    ]
    header = f"""<header><div class="wrap">
    <nav aria-label="报告章节"><strong>
     <svg aria-hidden="true" viewBox="0 0 32 32"><rect x="1" y="1" width="30" height="30" fill="#28515a" rx="7"/>
     <path d="M6 23L13 16L17 19L26 8" stroke="#94e6d2" stroke-width="2.4" fill="none"/>
     <circle cx="26" cy="8" r="2" fill="#94e6d2"/></svg>
     现货研究 · OKX v5.0</strong>
     <a href="#trajectory">净值走势</a><a href="#folds">逐折验证</a><a href="#stress">成本压力</a>
     <a href="#compare">独立对照</a><a href="#fills">模拟成交</a><a href="#sources">来源</a>
    </nav>
    <div class="title"><div>
     <div class="eyebrow">{label}　/　BTC-USDT 现金现货　/　1 小时</div>
     <h1>EMA 12 / 48 研究报告</h1>
     <p>{when(protocol["start"])} 至 {when(protocol["end"])} UTC（不含终点） · {s["bars"]:,} 根小时线</p>
    </div><div class="badges"><span>{badge}</span><span class="alert">仅供开发 · 未获终审或账户权限</span></div></div>
    </div></header>"""
    return header + '<main class="wrap"><div class="kpis">' + "".join(boxes) + "</div>"


def _trajectory(model):
    trace = model["trace"]
    worst = min(trace, key=lambda row: row["drawdown"])
    desc = (
        f"最大回撤发生在 {when(worst['ts'])} UTC。"
        if worst["drawdown"] < 0
        else "该时段没有净值回撤。"
    )
    if len(trace) > 1560:
        desc += "长序列按时段保留高低点，收益和回撤均按全量小时记录计算。"
    return f"""<section id="trajectory">
    <div class="section-head"><h2>净值与回撤</h2>
    <div class="legend"><span>策略净值</span><span class="hold-key">买入持有</span>
    <span class="dd-key">策略回撤</span></div></div>
    <figure>{chart(trace)}<figcaption>期初净值为 1，空仓基准收益为 0%。{desc}</figcaption></figure>
    </section>"""


def _folds(model):
    report = model["report"]
    folds = report["folds"]
    rows = []
    for i, row in enumerate(folds, 1):
        valid, estimate = row["validation"], row["training_estimate"]
        ready = estimate.get("mean_squared_error") is not None
        check = (
            f"{estimate['mean_squared_error']:.3g} / {estimate['zero_baseline_error']:.3g}"
            if ready
            else "可用样本不足"
        )
        rows.append(
            (
                f"第 {i} 折",
                when(row["train_end"]),
                when(row["validation_end"]),
                f"{row['included']:,} / {row['excluded']:,}",
                pct(row["train"]["net_return"]),
                pct(valid["net_return"]),
                pct(valid["benchmark_return"]),
                f"{valid['max_drawdown']:.2%}",
                check,
            )
        )
    body = table(
        [
            "分段",
            "验证开始 UTC",
            "截至 UTC",
            "训练标签 纳入 / 排除",
            "训练净收益",
            "验证净收益",
            "同期持有",
            "验证回撤",
            "均方误差 估计 / 零预测",
        ],
        rows,
    )
    body += note(
        "每折只使用训练截止时已发布的标签。训练集向前扩展，验证段彼此分开。分段各自从空仓开始，不能相加得到完整样本收益。"
    )
    trials = model["trials"]
    labels = "　·　".join(
        f"{esc(row['candidate'].upper())}　{esc(STATUS.get(row['verdict'], '未确认'))}"
        for row in trials
    )
    drops = sum(bool(row["hard_drop"]) for row in trials)
    body += f'<div class="body"><p><b>事前登记的候选</b>　{labels}</p><p class="muted">共登记 {len(trials)} 项，其中 {drops} 项触发淘汰条件。固定使用第一组 12 / 48 检查工程链路，未依据验证收益更换参数。</p></div>'
    return section("folds", "按时间前移的验证", body, f"{len(folds)} 折 · 仅开发样本")


def _stress(report):
    stress = report["stress"]
    rows = []
    ref = report["summary"]
    for name, case in (
        ("原始假设", ref),
        ("单边费率加倍", stress["fee_x2"]),
        ("再延迟一小时", stress["delay_plus_one_hour"]),
        ("每小时最多换手 25%", stress["thin_book"]),
    ):
        rows.append(
            (
                name,
                pct(case["net_return"]),
                points(case["net_return"] - ref["net_return"]),
                f"{case['max_drawdown']:.2%}",
                f"{case['fee_ratio_sum']:.3%}",
                f"{case['turnover']:.2f}",
                case["partial_steps"],
                f"{case['unclosed_position']:.1%}",
            )
        )
    body = table(
        [
            "假设",
            "净收益",
            "相对原始假设",
            "最大回撤",
            "费用率之和",
            "换手倍数",
            "部分成交步数",
            "期末仓位",
        ],
        rows,
    )
    body += note(
        "费用率按每个小时的期初净值计量，加总值不代表复合收益差。现金现货不涉及永续资金费。"
        + "若期末仓位非零，该行包含尚未退出的头寸。",
        warning=any(
            case.get("unclosed_position")
            for case in stress.values()
            if isinstance(case, dict)
        ),
    )
    return section("stress", "成本与执行压力", body, "参数固定 · 分项改变假设")


def _difference(value):
    if isinstance(value, dict):
        return (
            " / ".join(
                f"{k} {value[k]}"
                for k in ("ts", "side", "quantity", "price", "fee_rate")
                if k in value
            )
            or "记录结构不同"
        )
    return "无记录" if value is None else str(value)[:125]


def _compare(model):
    row = model["comparison"]
    verdict = row["verdict"]
    pending = {
        "not_run": "Freqtrade 未测。本次仅完成冻结的自研回放，尚无独立成交或收益对照。",
        "unregistered": "早期对照文件缺少中央登记副本，无法核验，隐藏对照数值和结论。",
        "failed": "独立对照中断。已冻结研究仍可查看，尚未验证原生成交。",
    }
    if verdict in pending:
        return section(
            "compare",
            "独立工程对照",
            note(pending[verdict], warning=True),
            VERDICTS[verdict],
        )
    body = metrics(
        [
            ("自研净收益", f"{row['reference_return']:+.6%}"),
            ("Freqtrade 原生净收益", f"{row['native_return']:+.6%}"),
            ("按自研费率口径复算", f"{row['normalized_return']:+.6%}"),
            ("原生与自研之差", points(row["raw_return_gap"], 6)),
            ("同口径最大净值误差", f"{row['max_normalized_equity_error']:.5g}"),
            ("钱包余额误差", f"{float(row['wallet_error_usdt']):.5g} USDT"),
        ]
    )
    details = f"Freqtrade {row['version']} 记录 {row['freqtrade_trades']} 对，基线记录 {row['reference_trades']} 对。"
    body += f'<div class="body"><p>{esc(details)}{esc(row["fee_basis"])}</p></div>'
    diff = row["first_difference"]
    if diff:
        detail = (
            f"首处差异在 {when(diff['ts'])} UTC，字段 {diff['field']}。"
            f"期望值 {_difference(diff['expected'])}，实际值 {_difference(diff['actual'])}。"
            f"前一个一致时刻为 {when(diff['last_agreed_ts'])} UTC。"
        )
        body += note(detail, warning=True)
    elif verdict == "no_trades":
        body += note("本次没有成交，无法校验进出、手续费和钱包变化。", warning=True)
    else:
        body += note(
            "已登记的逐笔对照未报告首处差异。工程一致仅适用于这份冻结输入和已列出的计量口径。"
        )
    return section("compare", "独立工程对照", body, VERDICTS[verdict])


def _fills(model):
    trades = model["trades"]
    raw = model["comparison"].get("fills", [])
    headers = ["序号", "自研时刻 UTC", "方向", "执行价 USDT", "本步费率", "自研净值"]
    if raw:
        headers += [
            "原生时刻 UTC",
            "原生方向",
            "原生数量 BTC",
            "原生价 USDT",
            "原生费用 USDT",
        ]
    total = max(len(trades), len(raw))
    if total == 0:
        return section("fills", "模拟成交", note("样本内没有发生开仓或平仓。"))
    blocks = []
    for start in range(0, total, 48):
        rows = []
        for i in range(start, min(total, start + 48)):
            item = trades[i] if i < len(trades) else None
            row = [i + 1]
            row += (
                [
                    when(item["ts"]),
                    "买入" if item["side"] == "buy" else "卖出",
                    item["price"],
                    f"{item['cost']:.3%}",
                    f"{item['equity']:.6f}",
                ]
                if item
                else ["—"] * 5
            )
            if raw:
                native = raw[i] if i < len(raw) else None
                row += (
                    [
                        when(native["ts"]),
                        "买入" if native["side"] == "buy" else "卖出",
                        native["quantity"],
                        native["price"],
                        f"{float(native['fee_usdt']):.8f}",
                    ]
                    if native
                    else ["—"] * 5
                )
            rows.append(row)
        label = f"第 {start + 1}–{start + len(rows)} 笔　·　{rows[0][1]} 至 {rows[-1][1]} UTC"
        blocks.append(
            f"<details{' open' if start == 0 else ''}><summary>{esc(label)}</summary>{table(headers, rows)}</details>"
        )
    return section(
        "fills", "模拟成交", "".join(blocks), f"基线 {len(trades):,} 笔 · 按序号核对"
    )


def _availability(source):
    item = source.get("availability")
    if not item:
        return note(
            "旧版切片未记录各来源的延迟分布与估计占比，无法从报告复核。", warning=True
        )
    ratios = item["ratios"]
    body = metrics(
        [
            ("记录可见时间", f"{ratios['observed']:.2%}"),
            ("估计可见时间", f"{ratios['estimated']:.2%}"),
            ("可见时间未知", f"{ratios['unknown']:.2%}"),
        ]
    )
    records = []
    for record in item["sources"]:
        low = record["min_delay_seconds"]
        high = record["max_delay_seconds"]
        delay = "未知" if low is None or high is None else f"{low:g} 至 {high:g}"
        records.append(
            [
                record["source_id"],
                f"{record['total']:,}",
                record["counts"]["observed"],
                record["counts"]["estimated"],
                record["counts"]["unknown"],
                delay,
            ]
        )
    body += table(
        ["来源", "记录数", "记录时点", "估计时点", "时点未知", "收盘至可得的秒数"],
        records,
    )
    body += f"""<div class="body"><p><b>时点模型</b>　{esc(item["model"])}</p>
        <p>本次统计包含切片内的修订记录。决策延迟参数为 {int(item["decision_delay_seconds"])} 秒。{esc(item["limitation"])}</p></div>"""
    return body


def _sources(model):
    report, source, protocol, freeze = (
        model[k] for k in ("report", "source", "protocol", "frozen")
    )
    labels = {
        "estimated": "估计可见时间",
        "observed": "记录可见时间",
        "unknown": "可见时间未知",
    }
    basis = "、".join(labels.get(x, "未核实") for x in source["availability_basis"])
    fmt = {
        "synthetic": "合成序列",
        "csv": "小时 CSV 归档",
        "sqlite3": "已发布 SQLite 切片",
        "db": "已发布 SQLite 切片",
        "sqlite": "已发布 SQLite 切片",
    }
    data = fmt.get(source["source_kind"], "归档切片")
    cut = report["causality"]["checks"]
    body = note(
        "已见开发样本。未见终审样本尚未测试，策略未获准入。未授权账户交易或外部通知。未核实实盘盘口、真实冲击、排队与费用，未完成正式三方审查。",
        warning=True,
    )
    body += _availability(source)
    body += f"""<div class="body">
      <p><b>时点与来源</b>　{data}，{esc(basis)}。{esc(report["execution"])}</p>
      <p><b>因果检查</b>　核对了 {len(cut)} 个截断窗口的已登记信号指纹，截断长度为 {", ".join(str(int(c["prefix"])) for c in cut)} 根。此检查只涵盖抽取的时段和已观测方向。</p>
      <p><b>研究边界</b>　{esc(report["scope"])}{esc(protocol["failure_condition"])}</p>
      </div><details><summary>查看研究身份与冻结指纹</summary>
      <p>研究编号　<code>{esc(freeze["run_id"])}</code><br>
      冻结指纹　<code>{esc(freeze["fingerprint"])}</code><br>
      切片指纹　<code>{esc(source["slice_hash"])}</code></p>
      {table(["已核验文件", "SHA-256"], sorted(freeze["versions"]["files"].items()))}</details>"""
    return section("sources", "研究来源与未验证项", body, "本地只读 · 已核对冻结输入")


def render_study(model):
    css = Path(__file__).with_name("style.css").read_text(encoding="utf-8")
    digest = b64encode(sha256(css.encode("utf8")).digest()).decode("ascii")
    head = f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'sha256-{digest}'; base-uri 'none'; form-action 'none'; connect-src 'none'; object-src 'none'">
<meta name="referrer" content="no-referrer">
<title>BTC 现货研究报告 · OKX v5.0</title><style>{css}</style></head><body>"""
    footer = "<footer><span>OKX v5.0 · 已见开发样本</span><span>本地静态研究快照 · UTC</span></footer></main></body></html>"
    return "".join(
        (
            head,
            _headline(model),
            _trajectory(model),
            _folds(model),
            _stress(model["report"]),
            _compare(model),
            _fills(model),
            _sources(model),
            footer,
        )
    )
