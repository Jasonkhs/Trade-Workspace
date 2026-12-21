"""F04–F06、F08–F11 运行材料。只写监控区的同一份已核验历史原件。"""

from __future__ import annotations

import os
from pathlib import Path

from ._evidence import (
    MonitorError,
    amount,
    canonical,
    digest,
    identity,
    path_guard,
    public,
    read_bytes,
    require,
    run_path,
)
from ._links import handoffs
from .governance import evaluate_retirement

ISSUES = (
    ("交易场所和账户", "账户模式、保证金共享与外部环境", "T01 T13 T24"),
    ("抵押品和计价", "跨币折算、折扣及净资金流政策", "T13 T19 T38"),
    ("可交易清单", "新品种等待期、流动性、下线退出", "T02 T11 T26"),
    ("信号与预测", "候选策略、校准、期限及失效处置", "T06 T10 T27"),
    ("执行与成交", "真实路由、容量、撤换与保护", "T14 T16 T17 T36"),
    ("账户风险", "正式损失、敞口、尾损与保证金阈值", "T11 T12 T13 T14"),
    ("存储与恢复", "部署、备份、丢失容忍和恢复时间目标", "T17 T22 T25 T38"),
    ("访问权限", "凭据托管、访问源、轮换与撤销", "T21 T24"),
    ("时钟与延迟", "等待、冷却及分段延时上限", "T15 T23"),
    ("人工停止与告警", "值守人、收件人、备用通道和降额观察", "T20 T21 T23"),
    ("记录与导出", "审计留存、访问、备份和地区要求", "T19 T24 T37"),
)


def _parameters(limits):
    rows = []

    def visit(path, value):
        if isinstance(value, dict):
            for k, v in value.items():
                visit((*path, k), v)
            return
        if isinstance(value, list):
            for i, v in enumerate(value):
                visit((*path, str(i)), v)
            return
        root = path[0]
        unit = "配置"
        if root.endswith("_seconds"):
            unit = "秒"
        elif root.endswith("_ms"):
            unit = "毫秒"
        elif root.endswith("_bps"):
            unit = "bp"
        elif root.endswith("_budget") or root in (
            "rolling_loss_limit",
            "margin_buffer",
            "order_notional_limit",
            "max_window_notional",
        ):
            unit = "USDT"
        elif root == "stress_per_btc":
            unit = "USDT 每 BTC"
        elif root == "depth":
            unit = "BTC" if path[-1] == "BTC-USDT" else "张"
        elif root in ("max_orders", "min_effective_samples"):
            unit = "次" if root == "max_orders" else "条"
        elif root in (
            "net_limit",
            "gross_limit",
            "concentration_limit",
            "leverage_setting",
        ):
            unit = "倍"
        elif root in ("max_drawdown", "max_missing_ratio") or root.endswith(
            "_fraction"
        ):
            unit = "比例"
        comparison = "与本次输入完全匹配"
        if root in (
            "max_market_age_seconds",
            "max_heartbeat_age_seconds",
            "max_drawdown",
            "intent_ttl_seconds",
            "review_ttl_seconds",
        ):
            comparison = "小于"
        elif root in ("min_effective_samples", "margin_buffer"):
            comparison = "不小于"
        elif (
            root.startswith("max_")
            or root.endswith(("_limit", "_budget", "_bps"))
            or root == "depth"
            or root == "order_risk_fraction"
        ):
            comparison = "不大于"
        rows.append(
            {
                "field": ".".join(path),
                "value": value,
                "unit": unit,
                "source": "manifest.limits",
                "comparison": comparison if value is not None else "未启用或未批准",
                "trigger": "不满足时禁止新增或重新评估",
                "reset": "恢复完整证据并重新审批",
                "approved": False,
                "approver": None,
                "approval_evidence": None,
            }
        )

    for name, value in limits.items():
        visit((name,), value)
    return rows


def _decisions(model):
    result = []
    for index, row in enumerate(model["rounds"]):
        did = row["decision_id"]
        inputs = row["inputs"]
        plan = row["plan"] or {}
        events = [e for e in model["events"] if e["decision_id"] == did]
        execution = [
            {
                "event_id": e["event_id"],
                "fingerprint": e["fingerprint"],
                "at": e["at"],
                "kind": e["kind"],
                "body": e["body"],
            }
            for e in events
            if e["kind"]
            in (
                "report",
                "cancel",
                "submission",
                "query",
                "accounting",
                "protection_fill",
            )
        ]
        next_account = (
            model["rounds"][index + 1]["account"]
            if index + 1 < len(model["rounds"])
            else model["state"]["last_account"]
        )
        result.append(
            {
                "decision_id": did,
                "cutoff": inputs["cutoff"],
                "source_manifest": inputs["manifest"],
                "signal": inputs["signal"],
                "fee": inputs["fee"],
                "forecast": inputs["forecast"],
                "account": row["account"],
                "snapshot": plan.get("snapshot"),
                "target": plan.get("target"),
                "sizing": plan.get("calculations"),
                "intents": plan.get("intents", []),
                "review": row["review"],
                "submission": row["submission"],
                "outcome": row["outcome"],
                "reasons": row["reasons"],
                "execution": execution,
                "ledger_entries": [
                    r for r in model["ledger"] if r.get("decision_id") == did
                ],
                "next_account": next_account,
                "reconciliation_id": row["reconciliation_id"],
                "reconciliation_status": row["reconciliation_status"],
            }
        )
    return result


def _handover(records, model):
    state = model["state"]
    summary = model["summary"]
    acct = state["last_account"] or {}
    external = public(records["external"])
    check = next(
        e["body"] for e in reversed(model["events"]) if e["kind"] == "reconciliation"
    )
    amounts = []
    for key in ("cash", "collateral", "btc", "contracts", "perp_entry", "spot_entry"):
        local = state[key]
        authority = external[key]
        amounts.append(
            {
                "field": key,
                "local": local,
                "external": authority,
                "delta": format(amount(local) - amount(authority), "f"),
            }
        )
    initial = model["manifest"]["scenario"]["initial"]
    latest_review = next(
        (r["review"] for r in reversed(model["rounds"]) if r["review"]), {}
    )
    exposures = [amount(row["notional"]) for row in acct.get("positions", [])]
    return {
        "initial": initial,
        "external_flow": state["external_flow"],
        "amounts": amounts,
        "local": {
            key: state.get(key)
            for key in (
                "open_orders",
                "orders",
                "protection",
                "fills",
                "fees",
                "funding_bills",
                "funding",
                "transfers",
                "locks",
            )
        },
        "external": external,
        "reconciliation_id": check["reconciliation_id"],
        "status": check["status"],
        "differences": check["differences"],
        "equity": summary.get("equity"),
        "peak_equity": state["peak_equity"],
        "gross_notional": format(sum(abs(n) for n in exposures), "f") if acct else None,
        "net_notional": format(sum(exposures), "f") if acct else None,
        "losses": state.get("losses"),
        "drawdown": acct.get("drawdown"),
        "risk_occupation": state["risk_occupation"],
        "risk_state": latest_review.get("risk_state"),
        "clock_skew_ms": model["health"]["metrics"]["时钟偏差"]["value"],
        "last_market_at": model["sources"]["M02"]["last_success_at"],
        "last_account_at": model["health"]["last_success_at"],
        "writer": "offline_replay",
        "inbox": model["health"]["inbox"],
        "backup_verified": False,
        "receiver": None,
        "received_at": None,
        "handover_confirmed": False,
        "allowed_actions": ["read_history"],
        "next_check": "检查未决订单、保护、费用、冻结、告警与对账证据",
        "conclusion": "恢复核验"
        if model["health"]["status"] == "blocked"
        else "仅观察",
    }


def _incidents(model):
    summary = model["summary"]
    health = model["health"]
    rows = []
    for alert in model["alerts"]:
        previous = [
            e
            for e in model["events"]
            if e["kind"] == "reconciliation"
            and e["body"]["status"] == "matched"
            and e["at"] <= alert["at"]
        ]
        rows.append(
            {
                "incident_id": alert["incident_id"],
                "alert": alert,
                "reason": alert["reason"],
                "last_success_at": previous[-1]["at"] if previous else None,
                "positions": {"btc": summary["btc"], "contracts": summary["contracts"]},
                "protection": summary["protection"],
                "orders": summary["open_orders"],
                "locks": summary["locks"],
                "evidence": model["evidence"],
                "differences": summary["differences"],
                "reconciliation": "F06",
                "manual_required": True,
                "approved": False,
                "owner": None,
                "observation": None,
                "known_cause": None,
                "first_natural_fill": "not_observed",
                "remediation": None,
                "reviewed_by": None,
                "resolved_at": None,
                "next_check": "核实事故、外部干预、旧锁、全量对账与当次批准",
                "status": "待人工核验",
                "backup_proposal": health["backup_proposal"],
                "blocked_actions": ["new_risk", "unlock", "old_intents"],
            }
        )
    return rows


def build_forms(records, model):
    summary = model["summary"]
    manifest = model["manifest"]
    scope = {
        **identity(summary),
        "mode": summary["mode"],
        "at": summary["at"],
        "execution_authorized": False,
        "evidence": model["evidence"],
    }
    obligations = {
        **summary,
        "reconciliation_id": model["equity"][-1]["reconciliation_id"],
    }
    result = {
        "F04": {"rows": _decisions(model)},
        "F05": {
            "approved": False,
            "applicability": "offline_synthetic_only",
            "owner": None,
            "valid_from": None,
            "valid_until": None,
            "excluded": ["demo", "live", "external_notifications"],
            "rows": _parameters(manifest["limits"]),
        },
        "F06": _handover(records, model),
        "F08": {"rows": _incidents(model), "unresolved": len(model["alerts"])},
        "F09": {
            "from": model["events"][0]["at"],
            "through": summary["at"],
            "baseline": "本次隔离回放期初",
            "metrics": model["backtest"]["metrics"],
            "costs": model["costs"],
            "external_flow": model["state"]["external_flow"],
            "open_orders": summary["open_orders"],
            "protection": summary["protection"],
            "alerts": model["alerts"],
            "restarts": sum(e["kind"] == "restart" for e in model["events"]),
            "admission": "not_authorized",
            "retirement": evaluate_retirement(obligations),
            "review": "仅限离线再核验",
            "archive_retention": None,
        },
        "F10": {"rows": handoffs(records, model), "independently_verified": False},
        "F11": {
            "rows": [
                {
                    "id": index,
                    "subject": subject,
                    "decision_needed": decision,
                    "rerun": tests.split(),
                    "owner": None,
                    "status": "pending_approval",
                    "basis": "R3 9.5",
                    "approved_by": None,
                    "allowed": "离线整理、测试与对照",
                    "blocked": "账户接入、执行与自动恢复",
                    "reassess": "范围、数据或版本改变后，重核 F07 与 F10",
                    "effective_at": None,
                    "expires_at": None,
                }
                for index, (subject, decision, tests) in enumerate(ISSUES, 1)
            ]
        },
    }
    return {key: {**scope, **value} for key, value in result.items()}


def write_forms(directory: Path, model: dict) -> Path:
    """再次只读核对来源。历史原件不随页面刷新、断线或时间改变而变化。任何写入失败都不放行。"""
    from .audit import load_monitor

    try:
        base = run_path(directory)
        fresh = load_monitor(base)
        require(
            identity(model["summary"]) == identity(fresh["summary"])
            and digest(model["forms"]) == digest(fresh["forms"]),
            "forms.binding",
        )
        payload = canonical(fresh["forms"]) + b"\n"
        target = base / "monitor" / "forms.json"
        path_guard(target)
        target.parent.mkdir(exist_ok=True)
        path_guard(target)
        try:
            with target.open("xb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        except FileExistsError:
            require(read_bytes(target) == payload, "forms.conflict")
        require(read_bytes(target) == payload, "forms.incomplete")
        return target
    except MonitorError:
        raise
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise MonitorError("forms.audit_unavailable") from None
