"""离线看板格式化。所有来自证据的可变文本均须转义。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html import escape
import json

EM_DASH = "—"
PERP = "BTC-USDT-SWAP"
SPOT = "BTC-USDT"
PRODUCT = {PERP: "USDT 线性永续", SPOT: "现金现货"}
SOURCES = {
    "M01": "外部适配",
    "M02": "数据引擎",
    "M03": "策略预测",
    "M04": "仓位规划",
    "M05": "独立风控",
    "M06": "订单执行",
    "M07": "账本对账",
    "M08": "执行模拟",
    "M09": "监控治理",
}
NAMES = {
    "replay": "离线回放",
    "paper": "纸面模拟",
    "shadow": "影子观察",
    "matched": "账实相符",
    "pending": "等待核对",
    "mismatch": "账实不符",
    "NORMAL": "正常",
    "CAUTION": "警戒",
    "DELEVERAGING": "主动降杠杆",
    "HALT": "暂停",
    "RECOVERY": "恢复核验",
    "allow": "允许",
    "reject": "拒绝",
    "reduce_only": "仅减仓",
    "halt": "暂停",
    "SENT": "已投递",
    "HOLD": "保持",
    "TARGET": "目标已生成",
    "NO_NEW_DECISION": "无新决策",
    "NO_INTENT": "无新意图",
    "NOT_SENT": "未发送",
    "REJECTED": "拒绝投递",
    "REJECT": "拒绝",
    "flat": "空仓",
    "AccountSnapshot.not_current": "账户快照未通过当前核验",
    "context.margin": "保证金限制",
    "context.heartbeat_ok": "心跳检查失败",
    "context.clock_skew": "时钟偏差超限",
    "context.account.changed": "审批后账户变化",
    "shadow.no_send": "影子模式不投递",
    "quality_status 不合格": "行情质量不合格",
    "BTC-USDT-SWAP:bid_price:MISSING": "永续买一缺失",
    "BTC-USDT-SWAP:ask_price:MISSING": "永续卖一缺失",
    "BTC-USDT:bid_price:MISSING": "现货买一缺失",
    "BTC-USDT:ask_price:MISSING": "现货卖一缺失",
    "no_submitted_order": "未找到已投递委托",
    "skipped_action": "跳过模拟动作",
    "skipped_event": "跳过模拟事件",
    "skipped": "已跳过",
    "BLOCKED": "已阻断",
    "UNKNOWN": "状态未知",
    "PLANNED": "已规划",
    "SHADOW": "影子观察",
    "FROZEN": "已冻结",
    "new": "已受理",
    "partially_filled": "部分成交",
    "filled": "全部成交",
    "canceled": "已撤销",
    "rejected": "已拒绝",
    "expired": "已过期",
    "unknown": "状态未知",
    "maker": "挂单",
    "taker": "主动成交",
    "buy": "买入",
    "sell": "卖出",
    "start": "开始回放",
    "restart": "检查点恢复",
    "finish": "结束回放",
    "source": "原始来源",
    "market": "市场快照",
    "signal": "策略观点",
    "plan": "目标与意图",
    "heartbeat": "监督心跳",
    "review": "整批审批",
    "submission": "投递记录",
    "report": "委托回报",
    "market_event": "模拟市场事件",
    "cancel": "申请撤单",
    "query": "按原号补查",
    "protection_fill": "保护触发",
    "accounting": "账本更新",
    "reconciliation": "独立对账",
    "fill": "成交",
    "fee": "手续费",
    "funding": "资金费",
    "realized_pnl": "已实现盈亏",
    "adjustment": "账目调整",
    "transfer": "转账",
    "warning": "警告",
    "critical": "严重",
    "historical": "历史记录",
    "attention": "需关注",
    "blocked": "已阻断",
    "disconnected": "未接入",
    "closed": "关闭",
    "unapproved": "未批准",
    "not_tested": "未测",
    "pending_approval": "待批",
    "passed": "通过",
    "simulated": "模拟",
    "not_applicable": "不适用",
    "not_authorized": "未授权",
    "development_only": "仅开发",
    "offline_only": "仅离线",
    "synthetic": "合成输入",
    "risk_budget": "受风险预算约束",
    "already_at_target": "已达到目标",
    "hold_existing_protection": "保留已有保护",
    "KEEP_POSITION": "维持现有仓位",
    "MISSING_VIEW": "缺少策略观点",
    "missing_signal": "缺少观点",
    "no_quote": "报价缺失",
    "timeout": "受理回执丢失",
    "duplicate": "重复回报",
    "revision": "迟发修订",
    "changed-account": "审批后账户变化",
    "missing-fill": "成交明细缺失",
    "no-quote": "报价缺失",
    "protection-gap": "保护缺口",
    "funding-sign": "资金费方向异常",
    "heartbeat-loss": "心跳中断",
    "clock-drift": "时钟偏移",
    "venue-reject": "模拟端拒绝",
    "unknown_order": "未知订单",
    "protection_gap": "保护不足",
    "account_changed": "账户发生变化",
    "heartbeat_lost": "心跳失效",
    "heartbeat_expired": "心跳已过期",
    "heartbeat_unverified": "缺少有效心跳",
    "persistent_freeze": "仍有冻结记录",
    "clock_unverified": "时钟未通过核验",
    "clock_drift": "时钟偏差超限",
    "writer_unverified": "写入者待核",
    "audit_unverified": "审计未通过核验",
    "protection_unverified": "保护信息待核",
    "protection_pending": "保护仍待确认",
    "risk_reject": "独立风控拒绝",
    "risk_halt": "独立风控暂停",
    "venue_rejected": "模拟端拒单",
    "missing_view": "未形成新观点",
    "plan_blocked": "规划受阻",
    "preflight_blocked": "投递前核验未通过",
    "margin_unverified": "保证金待核",
    "reconciliation_pending": "账户待核",
    "request_approved_backup": "提议核实已批准的备用通道",
    "restrict_new_risk": "限制新增风险",
    "manual_review": "需当次人工核验",
    "reconciliation_mismatch": "账实不符",
    "insufficient_margin": "保证金不足",
    "INSUFFICIENT_MARGIN": "保证金不足",
    "target_gap": "目标差额",
    "history": "均线历史",
    "HISTORY_GAP_OR_WARMUP": "历史缺口或预热不足",
    "HISTORY_REVOKED": "历史版本已作废",
    "mark_price": "标记价",
    "last_price": "最新价",
    "index_price": "指数价",
    "offline": "离线",
    "completed": "已完成",
    "RECOVERY_REQUIRED": "受限待核",
    "unavailable": "未接入",
    "unverified": "待核",
    "not_observed": "未观察",
    "not_assessed": "无法评估",
    "not_approved": "未批准",
    "observed": "有观测",
    "verified": "已核验",
    "order_rtt_ms": "订单往返时间",
    "cash": "现货现金",
    "collateral": "永续抵押品",
    "btc": "现货 BTC",
    "contracts": "永续张数",
    "perp_entry": "永续建仓价",
    "spot_entry": "现货建仓价",
}
ICONS = {
    "overview": "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
    "decisions": "M4 19V5m0 14h16M7 14l4-5 4 3 6-8m-5 0h5v5",
    "ledger": "M5 3h14v18l-3-2-4 2-4-2-3 2z M8 8h8m-8 4h8m-8 4h4",
    "events": "M8 5h12M8 12h12M8 19h12 M3 5h.5M3 12h.5M3 19h.5",
    "audit": "M12 3l8 3v6q0 6-8 10-8-4-8-10V6z M8.8 12l2.3 2.3 4.3-4.3",
    "clock": "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
    "lock": "M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3 M12 14v3",
    "arrow": "M4 12h16m-6-6 6 6-6 6",
    "chevron": "M6 9l6 6 6-6",
    "warning": "M12 3l10 18H2z M12 9v5m0 3v.2",
    "filter": "M4 6h16M7 12h10m-7 6h4",
    "check": "M4 12l5 5L20 6",
    "menu": "M3 6h18M3 12h18M3 18h18",
}


def esc(value):
    return escape(EM_DASH if value is None or value == "" else str(value), quote=True)


def icon(name):
    return f'<svg aria-hidden="true" class="ico" viewBox="0 0 24 24"><path d="{ICONS[name]}"/></svg>'


def label(value):
    return esc(NAMES.get(str(value), value))


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = Decimal(str(value))
    except (ValueError, InvalidOperation):
        return None
    return result if result.is_finite() and abs(result.adjusted()) <= 100 else None


def fmt(value, places=2, *, signed=False, trim=False):
    raw = number(value)
    if raw is None:
        return EM_DASH
    if raw != 0 and abs(raw) < Decimal(1).scaleb(-places):
        places = min(12, max(places, 1 - raw.adjusted()))
        trim = True
    if raw != 0 and abs(raw) < Decimal("1e-12"):
        return f"{raw:+.3E}" if signed else f"{raw:.3E}"
    out = f"{raw:,.{places}f}"
    if trim and "." in out:
        out = out.rstrip("0").rstrip(".")
    return ("+" if signed and raw > 0 else "") + out


def percent(value, *, signed=False, places=3):
    amount = number(value)
    if amount is None:
        return EM_DASH
    return fmt(amount * 100, places, signed=signed) + "%"


def tone(value):
    numeric = number(value)
    return (
        "gain"
        if numeric and numeric > 0
        else "loss"
        if numeric and numeric < 0
        else "neutral"
    )


def quantity(value, ident, *, signed=False):
    if ident not in (SPOT, PERP):
        return EM_DASH
    return (
        fmt(value, 8, signed=signed, trim=True) + (" 张" if ident == PERP else " BTC")
        if number(value) is not None
        else EM_DASH
    )


def when(value, mode="short"):
    if not value:
        return EM_DASH
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return EM_DASH
        dt = dt.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return EM_DASH
    output = dt.strftime(
        {"short": "%H:%M:%S", "day": "%m-%d %H:%M", "full": "%Y-%m-%d %H:%M:%S"}[mode]
    )
    if dt.microsecond and mode != "day":
        output += f".{dt.microsecond:06d}".rstrip("0")
    return output


def matched_account(model):
    """只展示与运行末次对账时点一致的账户，不把旧持仓当成期末持仓。"""
    summary = model["summary"]
    account = model.get("state", {}).get("last_account") or {}
    as_of = when(account.get("as_of"), "full")
    if (
        summary.get("reconciliation_status")
        == account.get("reconciliation_status")
        == "matched"
        and as_of != EM_DASH
        and as_of == when(summary.get("at"), "full")
    ):
        return account
    return {}


def badge(value, style=None):
    if style is None:
        if value in {"matched", "allow", "SENT", "NORMAL", "filled", "passed"}:
            style = "good"
        elif value in {
            "reject",
            "rejected",
            "REJECTED",
            "REJECT",
            "HALT",
            "mismatch",
            "blocked",
            "BLOCKED",
            "critical",
        }:
            style = "bad"
        elif value in {
            "partial",
            "pending",
            "unknown",
            "UNKNOWN",
            "CAUTION",
            "RECOVERY",
            "warning",
            "attention",
            "reduce_only",
        }:
            style = "warn"
        else:
            style = "quiet"
    return f'<span class="badge {style}">{label(value)}</span>'


def phrases(values, default=EM_DASH):
    if not isinstance(values, list):
        return label(values) if values else esc(default)
    return " · ".join(label(item) for item in values if item is not None) or esc(
        default
    )


def compact(value, chars=10):
    if not value:
        return EM_DASH
    code = str(value)
    visible = code if len(code) <= chars else code[:chars] + "…"
    return f'<code title="{esc(code)}">{esc(visible)}</code>'


def pair(name, value):
    """value 只接受经本模块处理的安全 HTML。"""
    return f'<div class="pair"><dt>{esc(name)}</dt><dd>{value}</dd></div>'


def raw_block(title, body):
    contents = esc(
        json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
    )
    return f'<details class="raw"><summary>{icon("chevron")}{esc(title)}</summary><pre>{contents}</pre></details>'


def table(headings, rows, empty="本次没有记录", *, kind=""):
    cells = "".join(f'<th scope="col">{esc(item)}</th>' for item in headings)
    content = "".join(rows)
    if not content:
        return f'<div class="empty">{esc(empty)}</div>'
    return f'<div class="scroll"><table class="{kind}"><thead><tr>{cells}</tr></thead><tbody>{content}</tbody></table></div>'


def tr(*values, attrs=""):
    return f"<tr{attrs}>" + "".join(f"<td>{item}</td>" for item in values) + "</tr>"


def section(title, body, meta="", *, kind=""):
    return f'<section class="panel {kind}"><div class="section-head"><h2>{esc(title)}</h2>{meta}</div>{body}</section>'


def decision_link(value):
    if not value:
        return EM_DASH
    return f'<button class="code-link" data-decision="{esc(value)}" type="button">{esc(value)}{icon("arrow")}</button>'


def decision_filters(rounds):
    return '<option value="">全部决策</option>' + "".join(
        f'<option value="{esc(row.get("decision_id"))}">{esc(row.get("decision_id"))}</option>'
        for row in rounds
    )


def unit_price(value):
    return fmt(value, 8, trim=True)
