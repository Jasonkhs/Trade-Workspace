"""看板的跨模块反查、逐笔证据、告警和阶段页面。"""

from __future__ import annotations

from .dashboard_common import (
    EM_DASH,
    PERP,
    SOURCES,
    badge,
    compact,
    decision_filters,
    decision_link,
    esc,
    fmt,
    icon,
    label,
    matched_account,
    number,
    pair,
    percent,
    phrases,
    quantity,
    raw_block,
    section,
    table,
    tone,
    tr,
    unit_price,
    when,
)


def _options(values, empty):
    return f'<option value="">{esc(empty)}</option>' + "".join(
        f'<option value="{esc(v)}">{label(v)}</option>'
        for v in dict.fromkeys(values)
        if v
    )


def _controls(choices, *, search=None):
    filters = "".join(
        f'<label><span>{esc(title)}</span><select data-filter="{field}" aria-label="{esc(title)}">{options}</select></label>'
        for field, title, options in choices
    )
    if search:
        filters += f'<label class="search"><span>查找</span><input type="search" placeholder="{esc(search)}" aria-label="查找关联编号" maxlength="120"></label>'
    return f'<div class="filterbar">{icon("filter")}{filters}<button class="reset" type="button">清空筛选</button><output></output></div>'


def _decision_card(item):
    source = item.get("inputs") or {}
    decision_id = item.get("decision_id")
    ident = (source.get("market") or {}).get("instrument_id")
    plan = item.get("plan") or {}
    review = item.get("review") or {}
    account = item.get("account") or {}
    snap = plan.get("snapshot") or {}
    target = plan.get("target") or {}
    signal = source.get("signal") or {}
    forecast = source.get("forecast") or {}
    summary_action = badge(review.get("action")) if review else badge("未进入审批")
    description = phrases(
        item.get("reasons")
        or source.get("reasons")
        or plan.get("reasons")
        or review.get("reasons")
    )
    price = (source.get("market") or {}).get("mark_price")
    proposal = plan.get("calculations") or {}
    calc = proposal.get(ident) or {}
    status = item.get("outcome")
    direction = signal.get("direction")
    if direction is None:
        view = "保持" if source.get("status") == "HOLD" else "未形成"
    else:
        view = {1: "看多", 0: "退出评估", -1: "看空"}.get(direction, EM_DASH)
    mean = (forecast.get("expected_return") or [None])[0]
    error = (forecast.get("expected_return_se") or [None])[0]
    rows = []
    for intent in plan.get("intents") or []:
        instrument = intent.get("instrument_id")
        rows.append(
            tr(
                compact(intent.get("order_intent_id")),
                compact(intent.get("client_order_id")),
                esc(instrument),
                label(intent.get("side")),
                quantity(intent.get("quantity"), instrument),
                unit_price(intent.get("price_limit")),
                "是" if intent.get("reduce_only") else "否",
                when(intent.get("valid_until")),
            )
        )
    targets = (
        " · ".join(
            quantity(x.get("target_quantity"), x.get("instrument_id"), signed=True)
            for x in target.get("targets", [])
        )
        or EM_DASH
    )
    intents = table(
        ["意图", "客户号", "产品", "方向", "数量", "限价", "仅减仓", "到期 · UTC"],
        rows,
        "本轮没有待投递的意图",
    )
    timing = when(snap.get("decision_at") or item.get("close_time"), "full")
    group1 = (
        pair("标记价", unit_price(price))
        + pair("观点", view)
        + pair("预测均值 / 误差", f"{percent(mean)} / {percent(error)}")
        + pair("信息截止", when(source.get("cutoff")))
    )
    group2 = (
        pair("已持有", quantity(calc.get("held"), ident))
        + pair("活动单", quantity(calc.get("pending"), ident))
        + pair("目标", targets)
        + pair("本次拟调", quantity(calc.get("proposed"), ident))
    )
    group3 = (
        pair("账户净值", fmt(account.get("equity")))
        + pair("独立风控", summary_action)
        + pair("账户核对", badge(item.get("reconciliation_status")))
        + pair("投递次数", esc((item.get("submission") or {}).get("sent")))
    )
    details = raw_block("输入版本与时点", source) + raw_block(
        "决策快照、计算与目标", plan
    )
    if item.get("history"):
        details += raw_block("均线窗口与历史修订", item["history"])
    if account:
        details += raw_block(
            "决策时账户与对账编号",
            {"reconciliation_id": item.get("reconciliation_id"), "account": account},
        )
    if review:
        details += raw_block("整批风控记录", review)
    if item.get("submission"):
        details += raw_block("投递及受理回报", item["submission"])
    return f"""<details class="decision-item filter-row" data-decision-id="{esc(decision_id)}" data-state="{esc(status)}">
    <summary><span class="token">{esc(decision_id)}</span><time>{timing}</time><span>{esc(ident)}</span>
    <span class="mono">目标 {targets}</span>{badge(status)}{icon("chevron")}</summary>
    <div class="detail-content">
    <div class="decision-cards"><div><h3>行情与预测</h3><dl>{group1}</dl></div>
    <div><h3>仓位规划</h3><dl>{group2}</dl></div><div><h3>审批与执行</h3><dl>{group3}</dl></div></div>
    <div class="reason-line"><span>本轮依据　{description}</span><button class="link" data-events-for="{esc(decision_id)}">关联事件 {icon("arrow")}</button></div>
    {intents}{details}</div></details>"""


def decision_view(model):
    rounds = model["rounds"]
    controls = _controls(
        [
            ("decisionId", "决策", decision_filters(rounds)),
            ("state", "结果", _options([r.get("outcome") for r in rounds], "全部结果")),
        ]
    )
    return section(
        "逐轮决策",
        controls
        + "".join(_decision_card(x) for x in rounds)
        + '<div class="empty filtered-empty" hidden>没有符合条件的决策</div>',
        '<span class="muted">点击任意一轮查看证据 · UTC</span>',
        kind="filterable",
    )


def _ledger(model):
    rows = []
    pending = not matched_account(model)
    for row in model["ledger"]:
        amount = row.get("amount")
        asset = row.get("asset")
        kind = row.get("event_type")
        tag = esc(row.get("decision_id") or "unassigned")
        attrs = f' class="filter-row" data-decision-id="{tag}" data-state="{esc(kind)}"'
        rows.append(
            tr(
                when(row.get("event_time"), "full"),
                decision_link(row.get("decision_id")),
                label(kind) + (" · 账面待核" if pending and kind == "funding" else ""),
                esc(row.get("source_id")),
                esc("张" if asset == PERP else asset),
                f'<span class="{"tentative" if pending else tone(amount)}">{fmt(amount, 8, signed=True, trim=True)}</span>',
                compact(row.get("ledger_entry_id")),
                attrs=attrs,
            )
        )
    filters = (
        _controls(
            [
                ("decisionId", "决策", decision_filters(model["rounds"])),
                (
                    "state",
                    "分录",
                    _options(
                        [r.get("event_type") for r in model["ledger"]], "全部类型"
                    ),
                ),
            ]
        )
        if rows
        else ""
    )
    contents = table(
        ["入账时刻 · UTC", "决策", "分类", "来源", "单位", "变动", "分录编号"],
        rows,
        "无分录，不把申请金额计入余额",
    )
    if rows:
        contents += '<div class="empty filtered-empty" hidden>没有符合条件的分录</div>'
    return section(
        "逐项分录",
        filters + contents,
        '<span class="muted">按资产分别记账，正值表示增加</span>',
        kind="filterable" if rows else "",
    )


def _positions(model):
    snapshot = matched_account(model)
    records = []
    for row in snapshot.get("positions") or []:
        ident = row.get("instrument_id")
        records.append(
            tr(
                esc(ident),
                quantity(row.get("quantity"), ident, signed=True),
                unit_price(row.get("entry_price")),
                unit_price(row.get("mark_price")),
                fmt(row.get("notional"), signed=True),
                fmt(row.get("margin_used")),
                fmt(row.get("unrealized_pnl"), signed=True),
            )
        )
    return section(
        "期末持仓",
        table(
            [
                "品种",
                "持仓",
                "建仓均价",
                "标记价",
                "名义价值",
                "占用保证金",
                "未实现盈亏",
            ],
            records,
            "已核实空仓"
            if snapshot.get("positions") == []
            and snapshot.get("reconciliation_status") == "matched"
            else "持仓依据不完整",
        ),
        '<span class="muted">金额以 USDT 计</span>',
    )


def _protection(model):
    rows = []
    for item in model["summary"].get("protection") or []:
        ident = item.get("instrument_id")
        rows.append(
            tr(
                esc(item.get("order_id")),
                esc(ident),
                label(item.get("side")),
                quantity(item.get("quantity"), ident),
                unit_price(item.get("trigger_price")),
                label(item.get("trigger_source")),
                badge("生效", "good")
                if item.get("active")
                else badge("未生效", "warn"),
                "是" if item.get("reduce_only") else "否",
            )
        )
    return section(
        "保护委托",
        table(
            [
                "委托号",
                "品种",
                "方向",
                "覆盖数量",
                "触发价",
                "触发依据",
                "状态",
                "仅减仓",
            ],
            rows,
            "无有效保护记录",
        ),
    )


def _fills(model):
    orders = model.get("state", {}).get("orders") or []
    decisions = {
        intent.get("order_intent_id"): x.get("decision_id")
        for x in model["rounds"]
        for intent in (x.get("plan") or {}).get("intents", [])
    }
    linked = {
        o.get("order_id"): decisions.get(o.get("order_intent_id")) for o in orders
    }
    by_fill = {
        entry.get("source_id"): entry.get("decision_id")
        for entry in model["ledger"]
        if entry.get("event_type") == "fill"
    }
    rows = []
    for fill in model["fills"]:
        ident = fill.get("instrument_id")
        side = fill.get("side")
        rows.append(
            tr(
                when(fill.get("fill_time"), "full"),
                esc(fill.get("fill_id")),
                decision_link(
                    linked.get(fill.get("order_id")) or by_fill.get(fill.get("fill_id"))
                ),
                esc(fill.get("order_id")),
                esc(ident),
                badge(side, "good" if side == "buy" else "bad"),
                quantity(fill.get("quantity"), ident),
                unit_price(fill.get("price")),
                fmt(fill.get("fee_amount"), 8, trim=True)
                + " "
                + esc(fill.get("fee_asset")),
            )
        )
    fills = section(
        "逐笔成交",
        table(
            [
                "成交时刻 · UTC",
                "成交号",
                "决策",
                "委托号",
                "品种",
                "方向",
                "本次数量",
                "价格",
                "手续费",
            ],
            rows,
            "本次未成交",
        ),
        f'<span class="muted">共 {len(rows)} 笔 · 数量为单笔成交量</span>',
    )
    rows = []
    for order in orders:
        rows.append(
            tr(
                esc(order.get("order_id")),
                compact(order.get("client_order_id"), 15),
                decision_link(decisions.get(order.get("order_intent_id"))),
                badge(order.get("status")),
                fmt(order.get("filled_quantity"), 8, trim=True),
                unit_price(order.get("avg_fill_price")),
                when(order.get("event_time"), "full"),
            )
        )
    order_table = table(
        [
            "委托号",
            "客户号",
            "决策",
            "状态",
            "累计成交量",
            "成交均价",
            "末次回报 · UTC",
        ],
        rows,
        "本次没有已登记的订单回报",
    )
    return fills + section(
        "委托进度", order_table, '<span class="muted">累计数量不重复入账</span>'
    )


def _costs(model):
    costs = model.get("costs") or {}
    totals = costs.get("totals") or {}
    names = (
        ("fee", "手续费"),
        ("spread", "买卖点差"),
        ("slippage", "成交滑点"),
        ("delay", "延迟成本"),
        ("execution_difference", "执行价差"),
        ("funding_cashflow", "资金费收支"),
    )
    cells = "".join(
        f"<div><dt>{name}</dt><dd>{fmt(totals[key], 8, trim=True) if number(totals.get(key)) is not None else '未覆盖'}</dd></div>"
        for key, name in names
    )
    rows = []
    for bill in costs.get("by_bill") or []:
        amount = bill.get("amount")
        rows.append(
            tr(
                when(bill.get("funding_time"), "full"),
                esc(bill.get("bill_id")),
                esc(bill.get("instrument_id")),
                f'<span class="{tone(amount)}">{fmt(amount, 8, signed=True, trim=True)}</span>',
                esc(bill.get("asset")),
            )
        )
    return section(
        "成本分解与资金费",
        f'<dl class="costs">{cells}</dl>'
        + table(
            ["结算时刻 · UTC", "账单", "品种", "收支", "币种"], rows, "本次没有结算账单"
        )
        + raw_block("查看逐笔成本依据", costs),
        '<span class="muted">金额以 USDT 计 · 价差归因不再扣费</span>',
    )


def _handover(model):
    handover = (model.get("forms") or {}).get("F06") or {}
    rows = []
    for item in handover.get("amounts") or []:
        delta = item.get("delta")
        rows.append(
            tr(
                label(item.get("field")),
                unit_price(item.get("local")),
                unit_price(item.get("external")),
                f'<span class="{"tentative" if number(delta) else "neutral"}">{fmt(delta, 8, signed=True, trim=True)}</span>',
            )
        )
    if not rows:
        return ""
    return section(
        "账面与模拟端核对",
        table(["核对项目", "本地账本", "模拟端独立读数", "本地减模拟端"], rows)
        + raw_block(
            "对账差异与交班待核项",
            {
                k: handover.get(k)
                for k in (
                    "reconciliation_id",
                    "differences",
                    "last_account_at",
                    "last_market_at",
                    "handover_confirmed",
                    "receiver",
                    "received_at",
                    "next_check",
                    "conclusion",
                )
            },
        ),
        badge(handover.get("status")),
    )


def ledger_view(model):
    return (
        _positions(model)
        + _protection(model)
        + _fills(model)
        + _ledger(model)
        + _costs(model)
        + _handover(model)
    )


def _event_state(item):
    body = item.get("body") or {}
    if (
        body.get("locks")
        or body.get("frozen")
        or body.get("audit_ok") is False
        or body.get("heartbeat_ok") is False
    ):
        return "blocked"
    if body.get("duplicate"):
        return "重复回报"
    # 跳过的模拟动作包含原始提议对象，并非风控结论字符串。
    if item.get("kind") in ("skipped_action", "skipped_event"):
        return "skipped"
    for value in (
        body.get("action"),
        body.get("status"),
        (body.get("update") or {}).get("status"),
        body.get("reconciliation_status"),
    ):
        if isinstance(value, str) and value:
            return value
    if body.get("sent") is not None:
        return "SENT" if body["sent"] else "NOT_SENT"
    return "已记录"


def _event_entry(item):
    name = item.get("kind")
    source = item.get("source")
    state = _event_state(item)
    decision = item.get("decision_id")
    body = item.get("body") or {}
    reference = item.get("event_id")
    return f"""<details class="event-item filter-row" data-decision-id="{esc(decision or "unassigned")}"
    data-source="{esc(source)}" data-state="{esc(state)}" data-kind="{esc(name)}">
    <summary><span class="dot"></span><code>{esc(reference)}</code><time>{when(item.get("at"), "full")}</time>
      <span class="module">{esc(source)} {esc(SOURCES.get(source, ""))}</span><span>{label(name)}</span>
      <span class="mono">{esc(decision)}</span>{badge(state)}{icon("chevron")}</summary>
    <div class="detail-content">
       <div class="event-hashes">指纹 <code>{esc(item.get("fingerprint"))}</code>
       上一事件 <code>{esc(item.get("previous_hash"))}</code></div>
       {raw_block("查看脱敏事件正文", body)}{decision_link(decision)}
    </div></details>"""


def events_view(model):
    events = model.get("events", [])
    sources = dict.fromkeys(e.get("source") for e in events)
    source_options = '<option value="">全部模块</option>' + "".join(
        f'<option value="{esc(k)}">{esc(k)} {esc(SOURCES.get(k))}</option>'
        for k in sources
    )
    filters = _controls(
        [
            (
                "decisionId",
                "决策",
                decision_filters(model["rounds"])
                + '<option value="unassigned">无决策归属</option>',
            ),
            ("source", "模块", source_options),
            ("state", "状态", _options([_event_state(e) for e in events], "全部状态")),
            ("kind", "事件", _options([e.get("kind") for e in events], "全部事件")),
        ],
        search="事件号、成交号或客户号",
    )
    rows = "".join(_event_entry(item) for item in events)
    return section(
        "事件时间线",
        filters
        + '<div class="event-list">'
        + rows
        + '</div><div class="empty filtered-empty" hidden>没有匹配事件</div>',
        '<span class="muted">按本次审计顺序排列 · UTC</span>',
        kind="filterable",
    )


def _metrics(health):
    metrics = health.get("metrics") or {}
    rows = []
    for name, point in metrics.items():
        if not isinstance(point, dict):
            continue
        value = point.get("value")
        measured = esc(value) if value is not None else "未接入"
        status = point.get("status") or "not_assessed"
        rows.append(
            tr(
                label(name),
                measured,
                esc(point.get("unit")),
                esc(point.get("source")),
                label(point.get("window")),
                badge(status, "warn" if status == "not_assessed" else None),
                esc(point.get("threshold")),
                label(point.get("owner")),
            )
        )
    return section(
        "运行指标与阈值",
        table(
            ["项目", "观测值", "单位", "来源", "窗口", "判断", "阈值", "处置人"],
            rows,
            "本次未接入监控指标",
        )
        + (raw_block("查看触发与复位条件", metrics) if metrics else ""),
        '<span class="muted">无适用限额时不判断正常</span>',
    )


def audit_view(model, generated):
    health = model.get("health", {})
    summary = model["summary"]
    manifest = model["manifest"]
    alerts = model.get("alerts") or []
    rows = [
        tr(
            esc(item.get("incident_id")),
            when(item.get("at"), "full"),
            badge(item.get("severity")),
            label(item.get("reason")),
            esc(item.get("count")),
            when(item.get("sent_at")),
            when(item.get("delivered_at")),
            when(item.get("acknowledged_at")),
        )
        for item in alerts
    ]
    intro = (
        pair("最后成功", when(health.get("last_success_at"), "full"))
        + pair("最后心跳", when(health.get("last_heartbeat_at"), "full"))
        + pair("本次核验时点", when(health.get("as_of"), "full"))
        + pair("页面生成", when(generated, "full"))
        + pair("阻断依据", phrases(health.get("reasons"), "未记录额外异常"))
        + pair("处置建议", phrases(health.get("incident_actions"), "仅观察"))
        + pair(
            "备用通知",
            label(health.get("backup_proposal"))
            if health.get("backup_proposal")
            else "未提议",
        )
    )
    details = "".join(
        raw_block(title, content)
        for title, content in (
            ("现场冻结记录", summary.get("locks")),
            ("账实差异", summary.get("differences")),
            ("模拟收件箱与通知记录", health.get("inbox")),
            ("事故与恢复待核项", (model.get("forms") or {}).get("F08")),
            (
                "退役核查与未完成事项",
                ((model.get("forms") or {}).get("F09") or {}).get("retirement"),
            ),
        )
        if content
    )
    alert_section = section(
        "告警与恢复核验",
        '<dl class="audit-facts">'
        + intro
        + "</dl>"
        + table(
            [
                "事故号",
                "记录时点 · UTC",
                "级别",
                "原因",
                "次数",
                "模拟发送",
                "模拟送达",
                "接收确认",
            ],
            rows,
            "本轮没有告警记录",
        )
        + '<p class="restricted">仅供离线观察。告警已读、恢复行情或对账相符不会解除冻结，未知单须按原客户号核查。通知仅在模拟收件箱中记录。</p>'
        + details,
        badge(health.get("status")),
    )
    sources = []
    for name, item in (model.get("sources") or {}).items():
        sources.append(
            tr(
                esc(name),
                esc(SOURCES.get(name)),
                badge(item.get("status")),
                when(item.get("last_success_at"), "full"),
                esc(item.get("event_count")),
                compact(item.get("fingerprint"), 18),
            )
        )
    trace = section(
        "模块来源",
        table(
            ["编号", "职责", "连接", "最后成功 · UTC", "记录数", "末项指纹"],
            sources,
            "未接入运行证据",
        ),
        '<button class="link" data-go="events">查看事件 ' + icon("arrow") + "</button>",
    )
    fields = [
        ("运行编号", "run_id"),
        ("账户代号", "account_id"),
        ("运行环境", "environment"),
        ("系统版本", "version"),
        ("输入指纹", "input_fingerprint"),
        ("配置指纹", "config_hash"),
        ("代码版本", "code_commit"),
        ("交易模拟端", "venue_manifest_id"),
    ]
    version_info = "".join(
        pair(title, f"<code>{esc(manifest.get(key))}</code>") for title, key in fields
    )
    version_info += pair(
        "末项事件", f"<code>{esc(summary.get('last_event_hash'))}</code>"
    )
    for key, name in (
        ("integrity_fingerprint", "文件清单指纹"),
        ("economic_fingerprint", "经济结果指纹"),
        ("audit_fingerprint", "末项审计指纹"),
    ):
        version_info += pair(
            name, f"<code>{esc((model.get('evidence') or {}).get(key))}</code>"
        )
    files = [
        "summary.json",
        "manifest.json",
        "events.jsonl",
        "integrity.json",
        "rounds.json",
        "fills.json",
        "ledger.json",
        "equity.json",
        "costs.json",
        "state.json",
        "backtest.json",
        "audit.json",
        "economic.json",
    ]
    if (manifest.get("scenario") or {}).get("archive"):
        files.extend(["archive-source.json", "archive-signals.json"])
    references = "".join(f"<code>{entry}</code>" for entry in files)
    versions = section(
        "版本与证据",
        f'<dl class="audit-facts">{version_info}</dl>'
        + f'<div class="references">{references}'
        '<a href="monitor/forms.json">核验表单 monitor/forms.json '
        + icon("arrow")
        + "</a></div>",
    )
    gates = [
        tr(esc(k), badge(g.get("status")), label(g.get("reason")))
        for k, g in (model.get("gates") or {}).items()
    ]
    return (
        alert_section
        + _metrics(health)
        + trace
        + section("阶段准入", table(["阶段", "结论", "依据"], gates, "未提供阶段结论"))
        + versions
    )
