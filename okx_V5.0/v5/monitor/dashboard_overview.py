"""账户、仓位、保护与历史风险。优先使用同一轮已核对的账户。"""

from __future__ import annotations

from decimal import Decimal

from .dashboard_common import (
    EM_DASH,
    PERP,
    PRODUCT,
    SPOT,
    badge,
    compact,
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
    section,
    table,
    tone,
    tr,
    unit_price,
    when,
)


def _product(model):
    ids = model["manifest"].get("universe", [])
    if not ids:
        ids = sorted(
            {
                x["inputs"]["market"]["instrument_id"]
                for x in model["rounds"]
                if ((x.get("inputs") or {}).get("market") or {}).get("instrument_id")
            }
        )
    return ids[0] if len(ids) == 1 else None


def run_heading(model):
    s = model["summary"]
    health = model["health"]
    product = _product(model)
    name = esc(product) if product else "BTC 组合"
    desc = PRODUCT.get(product, "现货与永续")
    last = when(health.get("last_success_at"), "full")
    warning = ""
    if s.get("fault") not in (None, "none", ""):
        warning = badge(s["fault"], "warn")
    block = ""
    problems = health.get("reasons") or []
    if health.get("status") in ("blocked", "attention") or s.get("locks") or problems:
        block = f'<aside class="attention">{icon("warning")}<span>仅显示历史值 · {phrases(problems, "存在未消除的限制")}</span><button data-go="audit">查看原因 {icon("arrow")}</button></aside>'
    return f"""<section class="context">
      <div class="product"><h1>{name}</h1><span class="meta">{esc(desc)}</span>
      <span class="meta date">{label(s.get("mode"))} · {esc(s.get("account_id"))}</span>{warning}</div>
      <div class="context-facts"><span>运行 {compact(s.get("run_id"), 12)}</span>
      <span>{icon("clock")} 最后成功 <time>{last} UTC</time></span></div></section>{block}"""


def _notionals(account):
    positions = account.get("positions")
    if not isinstance(positions, list):
        return None, None
    vals = [number(item.get("notional")) for item in positions]
    if any(v is None for v in vals):
        return None, None
    return sum(map(abs, vals), Decimal(0)), sum(vals, Decimal(0))


def balance_strip(model):
    s = model["summary"]
    product = _product(model)
    account = matched_account(model)
    metrics = model.get("backtest", {}).get("metrics", {})
    gross, net = _notionals(account)
    raw = metrics.get("total_return")
    funding_pending = product != SPOT and not account
    funding_style = "tentative" if funding_pending else tone(s.get("funding"))
    funding_note = (
        '<span class="tentative">账面待核 · 永续结算</span>'
        if funding_pending
        else "永续结算"
        if product != SPOT
        else "现货不适用"
    )
    net_return = f'<span class="{tone(raw)}">{percent(raw, signed=True)}</span>'

    def _balance_cell(title, value, asset, detail):
        last = when(model["health"].get("last_success_at"), "full")
        note = f"M07 账本对账 · 历史记录 · 最后成功 {last} UTC"
        if not account:
            note += " · 期末账户未核实"
        return f'<div class="metric"><dt><button type="button" class="source-label" data-go="audit" title="{esc(note)}">{esc(title)}</button></dt><dd class="big">{value} <small>{esc(asset) if asset else ""}</small></dd><dd class="note">{detail}</dd></div>'

    cells = [
        _balance_cell(
            "账户净值", fmt(s.get("equity")), "USDT", f"区间收益 {net_return}"
        ),
        _balance_cell(
            "总名义敞口", fmt(gross), "USDT", "净敞口 " + fmt(net, signed=True)
        ),
    ]
    if product in (PERP, SPOT):
        holding = s.get("contracts") if product == PERP else s.get("btc")
        side = (
            "持平"
            if number(holding) == 0
            else "多头"
            if number(holding) and number(holding) > 0
            else "空头"
            if number(holding) is not None
            else "未知"
        )
        cells.append(
            _balance_cell(
                "期末持仓" if account else "账面持仓 · 待核",
                fmt(holding, 8, trim=True),
                "张" if product == PERP else "BTC",
                f'{side} <span class="separator">/</span> 活动委托 {len(s["open_orders"]) if isinstance(s.get("open_orders"), list) else EM_DASH} 笔',
            )
        )
    else:
        cells.append(
            _balance_cell(
                "现货持仓",
                fmt(s.get("btc"), 8, trim=True),
                "BTC",
                f"永续 {quantity(s.get('contracts'), PERP)}",
            )
        )
    cells.extend(
        [
            _balance_cell(
                "手续费支出",
                fmt(s.get("fees")),
                "USDT",
                f"实际成交 {esc(s.get('fill_count'))} 笔",
            ),
            _balance_cell(
                "资金费收支",
                f'<span class="{funding_style}">{fmt(s.get("funding"), signed=True)}</span>',
                "USDT",
                funding_note,
            ),
        ]
    )
    return '<dl class="metrics panel">' + "".join(cells) + "</dl>"


def _protected(s, product):
    if product not in (PERP, SPOT):
        protections = s.get("protection")
        if not isinstance(protections, list):
            return ("缺少保护证据", "warn", None)
        legs = []
        for ident in (SPOT, PERP):
            records = [p for p in protections if p.get("instrument_id") == ident]
            legs.append(_protected({**s, "protection": records}, ident))
        if any(p.get("instrument_id") not in (PERP, SPOT) for p in protections) or any(
            style in ("warn", "bad") for _, style, _ in legs
        ):
            return ("分品种待核", "bad", None)
        active = [row for row in legs if row[1] == "good"]
        if len(active) == 1:
            return active[0]
        if not active:
            return ("组合空仓", "quiet", None)
        return ("两项均覆盖", "good", None)
    exposure = number(s.get("contracts") if product == PERP else s.get("btc"))
    protections = s.get("protection")
    if exposure is None or not isinstance(protections, list):
        return ("缺少保护证据", "warn", None)
    if exposure == 0 and s.get("reconciliation_status") != "matched":
        return ("账面空仓 · 待核", "warn", None)
    if exposure == 0:
        return (
            "无持仓" if not protections else "空仓仍有保护",
            "quiet" if not protections else "warn",
            None,
        )
    side = "sell" if exposure > 0 else "buy"
    matching = [
        p
        for p in protections
        if p.get("active") is True
        and p.get("reduce_only") is True
        and p.get("instrument_id") == product
        and p.get("side") == side
        and (number(p.get("quantity")) or 0) > 0
        and (number(p.get("trigger_price")) or 0) > 0
        and p.get("trigger_source") == "mark_price"
    ]
    covered = sum((number(p["quantity"]) for p in matching), Decimal(0))
    qty = quantity(covered, product)
    when_valid = (
        covered == abs(exposure)
        and len(matching) == len(protections) == 1
        and s.get("reconciliation_status") == "matched"
        and len({p.get("order_id") for p in matching if p.get("order_id")})
        == len(matching)
    )
    if not when_valid:
        return (f"待复核 · {qty}", "bad", None)
    trigger = matching[0].get("trigger_price") if len(matching) == 1 else None
    return (f"已覆盖 {qty}", "good", trigger)


def _risk_state(model):
    summary = model["summary"]
    if summary.get("locks") or summary.get("reconciliation_status") in (
        "pending",
        "mismatch",
    ):
        return "RECOVERY_REQUIRED"
    for item in reversed(model["rounds"]):
        review = item.get("review") or {}
        target = (item.get("plan") or {}).get("target") or {}
        state = review.get("risk_state") or target.get("risk_state")
        if state:
            return state
    return None


def risk_panel(model):
    s = model["summary"]
    status = s.get("reconciliation_status")
    locks = s.get("locks")
    frozen = (
        "未见冻结"
        if locks == []
        else f"冻结 {len(locks)} 项"
        if isinstance(locks, list)
        else "未接入"
    )
    protection, style, trigger = _protected(s, _product(model))
    account = matched_account(model)
    risk = _risk_state(model)
    health = model["health"].get("status")
    risk_label = (
        badge(risk, "warn" if risk == "RECOVERY_REQUIRED" else None)
        if risk
        else badge("暂无裁决", "quiet")
    )
    body = f"""<dl class="risk-lines">
        {pair("独立对账", badge(status))}
        {pair("风险状态" if health == "historical" or risk == "RECOVERY_REQUIRED" else "最近风控", risk_label)}
        {pair("冻结记录", badge(frozen, "good" if locks == [] else "bad"))}
        {pair("有效保护", badge(protection, style))}
        {pair("保护触发价", unit_price(trigger) + " USDT" if trigger is not None else EM_DASH)}
        {pair("最大回撤", percent(model.get("backtest", {}).get("metrics", {}).get("maximum_drawdown")))}
        {pair("未实现盈亏", fmt(account.get("unrealized_pnl"), signed=True) + " USDT" if account.get("unrealized_pnl") is not None else EM_DASH)}
        </dl>
        <button class="risk-foot" data-go="audit">{icon("lock")} 外部交易关闭 · 账户未授权 {icon("arrow")}</button>"""
    status_badge = (
        badge("历史已核验", "quiet") if health == "historical" else badge(health)
    )
    return section("风控与保护", body, status_badge, kind="risk-panel")


def balances(model):
    account = matched_account(model)
    s = model["summary"]
    pairs = [
        ("现货现金", s.get("cash")),
        ("永续抵押品", s.get("collateral")),
        ("可用余额", account.get("available_balance")),
        ("保证金占用", account.get("used_margin")),
        ("维持保证金", account.get("maintenance_margin")),
        (
            "风险占用",
            (model.get("state", {}).get("risk_occupation") or {}).get("total"),
        ),
    ]
    items = "".join(
        f"<div><dt>{name}</dt><dd>{fmt(value)}</dd></div>" for name, value in pairs
    )
    title = "账户明细" if account else '<span class="tentative">账面待核</span>'
    return f'<dl class="breakdown panel"><div class="unit"><dt>{title}</dt><dd>USDT</dd></div>{items}</dl>'


def _cash_curve(model, side):
    ledger = []
    for event in model.get("events", []):
        kind = event.get("kind")
        body = event.get("body") or {}
        if kind == "start":
            value = (body.get("initial") or {}).get(side)
            name = "期初"
        elif kind == "accounting":
            value = body.get(side)
            name = "记账"
        else:
            continue
        if event.get("at") and number(value) is not None:
            ledger.append({"at": event["at"], "values": [str(value)], "name": name})
    return ledger


def chart_data(model):
    """净值只使用真实对账点。抵押品和现金来自独立的记账时刻。"""
    product = _product(model)
    area = []
    for row in model.get("equity", []):
        if row.get("at"):
            equity = row.get("equity")
            valid = (
                row.get("reconciliation_status") == "matched"
                and number(equity) is not None
            )
            area.append(
                {
                    "at": row["at"],
                    "values": [str(equity) if valid else None],
                    "name": label(row.get("reconciliation_status")),
                }
            )
    series = [{"name": "账户净值", "labels": ["净值"], "points": area, "source": "M07"}]
    pending = not matched_account(model)
    for instrument, side, title in (
        (SPOT, "cash", "现货现金"),
        (PERP, "collateral", "永续抵押品"),
    ):
        if product and product != instrument:
            continue
        points = _cash_curve(model, side)
        if points:
            key = (
                0
                if product == PERP and len({p["values"][0] for p in points}) > 1
                else len(series)
            )
            series.insert(
                key,
                {
                    "name": title,
                    "labels": [title + " · 账面待核" if pending else title],
                    "points": points,
                    "source": "M07",
                    "pending": pending,
                },
            )
    spots = {}
    for row in model["rounds"]:
        market = (row.get("inputs") or {}).get("market") or {}
        ident = market.get("instrument_id")
        if not ident or not row.get("close_time"):
            continue
        vals = [market.get(key) for key in ("bid_price", "ask_price", "mark_price")]
        points = spots.setdefault(ident, [])
        points.append(
            {
                "at": market.get("available_at") or row["close_time"],
                "values": [str(v) if number(v) is not None else None for v in vals],
                "name": str(row.get("decision_id", "")),
            }
        )
    for ident, points in spots.items():
        series.append(
            {
                "name": "盘口"
                if len(spots) == 1
                else "现货盘口"
                if ident == SPOT
                else "永续盘口",
                "labels": ["买一", "卖一", "标记价"],
                "points": points,
                "source": "M02",
            }
        )
    return series


def chart_panel(series):
    switches = "".join(
        f'<button type="button" data-chart="{i}" aria-pressed="{"true" if i == 0 else "false"}">{esc(tab["name"])}</button>'
        for i, tab in enumerate(series)
    )
    return section(
        "资金与行情",
        '<div class="chart-info" id="chart-info" aria-live="polite"></div>'
        '<div id="chart-host"><svg id="chart" role="img" aria-label="历史记录变化图"></svg></div>'
        '<div class="chart-note"><span id="chart-caption">按记录顺序 · UTC</span><span>单位 USDT</span></div>',
        f'<div class="segments" aria-label="切换指标">{switches}</div>',
        kind="chart-panel",
    )


def overview(model, series):
    items = []
    for row in model["rounds"][-5:]:
        targets = ((row.get("plan") or {}).get("target") or {}).get("targets") or []
        target = (
            " · ".join(
                quantity(t.get("target_quantity"), t.get("instrument_id"), signed=True)
                for t in targets
            )
            or EM_DASH
        )
        approval = (row.get("review") or {}).get("action")
        items.append(
            tr(
                decision_link(row.get("decision_id")),
                when(row.get("close_time"), "day"),
                target,
                badge(approval) if approval else EM_DASH,
                badge(row.get("outcome")),
                phrases(row.get("reasons")),
            )
        )
    decisions = section(
        "决策轨迹",
        table(
            ["决策", "时刻 · UTC", "目标数量", "独立风控", "结果", "依据"],
            items,
            "本次无决策记录",
            kind="overview-table",
        ),
        f'<button data-go="decisions" class="link">全部 {len(model["rounds"])} 轮 {icon("arrow")}</button>',
    )
    return (
        balance_strip(model)
        + '<div class="primary-grid">'
        + chart_panel(series)
        + risk_panel(model)
        + "</div>"
        + balances(model)
        + decisions
    )
