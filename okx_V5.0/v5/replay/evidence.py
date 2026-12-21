"""只追加审计流和可独立复查的末期报告。读方可逐条验证运行身份和来源。"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path

from .common import (
    ZERO,
    canonical,
    fingerprint,
    header,
    instant,
    number,
    wire,
    write_once,
)
from .manifest import file_hash

IDENTITY = ("environment", "account_id", "run_id", "input_fingerprint", "version")
EMPTY_HASH = "0" * 64


def scope(manifest: dict) -> dict:
    return {key: manifest[key] for key in IDENTITY}


def verify_trace(path: Path, manifest: dict) -> tuple[int, str]:
    """核对完整身份、编号、时间和摘要链。篡改检查不替代账户授权。"""
    previous_hash = EMPTY_HASH
    count = 0
    previous_at = None
    with path.open("r", encoding="utf-8") as stream:
        for count, line in enumerate(stream, 1):
            event = json.loads(line)
            digest = event.pop("fingerprint")
            if scope(event) != scope(manifest) or event["event_id"] != f"R{count:06d}":
                raise ValueError("事件身份或序号不匹配")
            at = instant(event["at"])
            if previous_at and at < previous_at:
                raise ValueError("事件时钟倒退")
            if event["previous_hash"] != previous_hash or digest != fingerprint(event):
                raise ValueError("事件内容指纹或前序引用不匹配")
            previous_at = at
            previous_hash = digest
    return count, previous_hash


class Trace:
    """按接收顺序落盘。写入失败向上报告，禁止后续新增委托。"""

    def __init__(self, directory: Path, manifest: dict, *, resume: bool = False):
        self.identity = scope(manifest)
        self.path = directory / "events.jsonl"
        self.count, self.digest = (
            verify_trace(self.path, manifest) if resume else (0, EMPTY_HASH)
        )
        self.stream = self.path.open(
            "a" if resume else "x", encoding="utf-8", newline="\n"
        )
        self.at = None

    def record(
        self,
        source: str,
        kind: str,
        at: str,
        body: dict,
        decision_id: str | None = None,
    ):
        if self.at and instant(at) < instant(self.at):
            raise ValueError("审计事件不能倒序写入")
        event = {
            **self.identity,
            "source": source,
            "event_id": f"R{self.count + 1:06d}",
            "at": at,
            "kind": kind,
            "decision_id": decision_id,
            "body": body,
            "previous_hash": self.digest,
        }
        digest = fingerprint(event)
        self.stream.write(canonical({**event, "fingerprint": digest}) + "\n")
        self.stream.flush()
        self.at = at
        self.count += 1
        self.digest = digest

    def close(self):
        if not self.stream.closed:
            try:
                self.stream.flush()
                os.fsync(self.stream.fileno())
            finally:
                self.stream.close()


def add_equity(points: list[dict], at: str, check: dict) -> None:
    account = check["account"] if check["status"] == "matched" else None
    points.append(
        {
            "at": at,
            "equity": account["equity"] if account else None,
            "drawdown": account["drawdown"] if account else None,
            "reconciliation_status": check["status"],
            "reconciliation_id": check["reconciliation_id"],
        }
    )


def summary_of(
    manifest: dict, venue, state: dict, check: dict, rounds: list, trace: Trace
) -> dict:
    verified = check["account"] if check["status"] == "matched" else None
    return {
        **scope(manifest),
        "mode": manifest["mode"],
        "fault": manifest["fault"],
        "status": "completed",
        "at": trace.at,
        "last_event_hash": trace.digest,
        "round_count": len(rounds),
        "event_count": trace.count,
        "send_calls": venue.calls["send"],
        "query_calls": venue.calls["query"],
        "cancel_calls": venue.calls["cancel"],
        "fill_count": len(state["fills"]),
        "fees": state["fees"]["USDT"],
        **{
            key: state[key]
            for key in (
                "cash",
                "collateral",
                "btc",
                "contracts",
                "funding",
                "protection",
                "open_orders",
                "locks",
            )
        },
        "equity": verified["equity"] if verified else None,
        "reconciliation_status": check["status"],
        "differences": check["differences"],
        "last_decision": rounds[-1]["decision_id"],
        "last_outcome": rounds[-1]["outcome"],
        "last_reasons": rounds[-1]["reasons"],
        "strategy_admitted": False,
        "account_authorized": False,
    }


def _backtest(
    manifest: dict, summary: dict, rounds: list, points: list, costs: dict
) -> dict:
    initial = manifest["scenario"]["initial"]
    beginning = number(initial["cash"]) + number(initial["collateral"])
    verified = all(row["equity"] is not None for row in points)
    result = summary["equity"] if verified else None
    metrics = {
        "initial_equity": wire(beginning),
        "final_equity": result,
        "total_return": float(number(result) / beginning - 1) if result else None,
        "maximum_drawdown": float(
            max((number(row["drawdown"]) for row in points), default=ZERO)
        )
        if verified
        else None,
        "fill_count": summary["fill_count"],
        "send_calls": summary["send_calls"],
        "round_count": len(rounds),
        "fully_reconciled": verified,
        "liquidation_verified": False,
    }
    at = summary["at"]
    return {
        **header(at),
        "source_versions": {
            "code": manifest["code_commit"],
            "config": manifest["config_hash"],
        },
        "quality_status": "valid" if verified else "invalid",
        "run_id": manifest["run_id"],
        "code_commit": manifest["code_commit"],
        "config_hash": manifest["config_hash"],
        "data_version": fingerprint(
            [item["inputs"]["manifest"]["fingerprint"] for item in rounds]
        ),
        "universe_version": fingerprint(manifest["universe"]),
        "equity_curve_ref": "equity.json",
        "trades_ref": "fills.json",
        "cost_attribution": costs,
        "metrics": metrics,
        "created_at": at,
    }


def economic_rows(rounds: list[dict], state: dict, points: list[dict]) -> list[dict]:
    """剔除仅用于区分运行的编号，保留目标量、意图约束、裁决、分录、仓位和原因。"""
    result = []
    for item in rounds:
        plan = item["plan"] or {}
        review = item["review"] or {}
        result.append(
            {
                "decision_id": item["decision_id"],
                "at": item["close_time"],
                "input_versions": item["inputs"]["manifest"]["versions"],
                "target": (plan.get("target") or {}).get("targets", []),
                "intents": [
                    {
                        k: v
                        for k, v in intent.items()
                        if k not in ("client_order_id", "order_intent_id")
                    }
                    for intent in plan.get("intents", [])
                ],
                "action": review.get("action"),
                "outcome": item["outcome"],
                "reasons": item["reasons"],
            }
        )
    result.extend({"fill": fill} for fill in state["fills"])
    result.extend(
        {
            "entry": {
                k: v
                for k, v in entry.items()
                if k not in ("ledger_entry_id", "idempotency_key")
            }
        }
        for entry in state["entries"]
    )
    result.extend(
        {"point": {k: v for k, v in point.items() if k != "reconciliation_id"}}
        for point in points
    )
    result.append(
        {
            "final": {
                key: state[key]
                for key in (
                    "cash",
                    "collateral",
                    "contracts",
                    "btc",
                    "fees",
                    "funding",
                    "protection",
                    "open_orders",
                )
            },
            "frozen": [lock["reason"] for lock in state["locks"]],
        }
    )
    return result


def export(
    directory: Path,
    manifest: dict,
    *,
    venue,
    rounds: list,
    points: list,
    state: dict,
    audit: list,
    external: dict,
    check: dict,
    trace: Trace,
) -> dict:
    summary = summary_of(manifest, venue, state, check, rounds, trace)
    costs = venue.cost_attribution()
    outputs = {
        "rounds": rounds,
        "state": state,
        "external": external,
        "equity": points,
        "fills": state["fills"],
        "ledger": state["entries"],
        "backtest": _backtest(manifest, summary, rounds, points, costs),
        "summary": summary,
        "audit": audit,
        "costs": costs,
        "economic": economic_rows(rounds, state, points),
        "venue": {
            "original_account": venue.read_account(summary["at"]),
            "orders": venue.orders,
            "requests": venue.requests,
            "calls": venue.calls,
            "timeline": venue.timeline,
            "remaining": venue.book.remaining,
            "history": venue.book.history,
        },
    }
    for name, payload in outputs.items():
        write_once(directory / f"{name}.json", payload)
    return summary


def complete(directory: Path, manifest: dict, summary: dict) -> None:
    events, digest = verify_trace(directory / "events.jsonl", manifest)
    if (events, digest) != (summary["event_count"], summary["last_event_hash"]):
        raise ValueError("末期事件摘要与审计流不一致")
    files = sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and not path.name.startswith(".")
    )
    checksums = {path.name: file_hash(path) for path in files}
    write_once(
        directory / "integrity.json",
        {
            **scope(manifest),
            "files": checksums,
            "last_event_hash": digest,
            "status": "completed",
        },
    )


def accounting(state: dict, result: dict) -> dict:
    return {
        "result": deepcopy(result),
        **{
            key: state[key]
            for key in (
                "contracts",
                "btc",
                "cash",
                "collateral",
                "protection",
                "open_orders",
                "locks",
                "risk_occupation",
                "fees",
                "funding",
                "cursor",
            )
        },
    }
