"""用独立手算结果核对回放，保留每个分支的订单、账本和证据。"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from v5.replay.runner import resume_run, run_replay

ROOT = Path(__file__).resolve().parents[1]
CASES = {
    "main": "第 08 章主流程",
    "again": "同输入独立重放",
    "resumed": "F1 后恢复",
    "paper": "本地纸面",
    "shadow": "影子观察",
    "reject": "保证金复核拒绝",
    "timeout": "受理响应丢失",
    "duplicate": "重复乱序回报",
    "revision": "收盘后出现修订",
    "changed-account": "登记后账户变化",
    "missing-fill": "外部少一笔成交",
    "no-quote": "缺必需报价",
    "protection-gap": "保护覆盖不足",
    "funding-sign": "资金费方向反记",
    "heartbeat-loss": "告警心跳中断",
    "clock-drift": "时钟漂移",
    "venue-reject": "模拟端明确拒单",
    "multi": "多小时现货与永续",
    "multi-resumed": "跨品种首档成交后恢复",
}
NO_SEND = {
    "shadow",
    "reject",
    "changed-account",
    "no-quote",
    "heartbeat-loss",
    "clock-drift",
}
NORMAL = {"main", "again", "resumed", "paper", "duplicate", "revision"}


def read(directory, name):
    return json.loads((directory / name).read_text(encoding="utf-8"))


def equal(observed, expected, part: str):
    if observed != expected:
        raise ValueError(f"{part} 预期 {expected!r}，实际 {observed!r}")


def check_scope(path, summary, manifest):
    equal(summary["environment"], "offline", "环境")
    equal(summary["strategy_admitted"], False, "策略资格")
    equal(summary["account_authorized"], False, "账户授权")
    equal(summary["status"], "completed", "完成状态")
    calls = read(path, "venue.json")["calls"]
    for action in ("send", "cancel", "query"):
        equal(summary[f"{action}_calls"], calls[action], f"独立模拟端调用 {action}")
    messages = (path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in messages]
    previous = "0" * 64
    for index, event in enumerate(events, start=1):
        equal(event["event_id"], f"R{index:06d}", "事件序号")
        for field in (
            "run_id",
            "account_id",
            "environment",
            "input_fingerprint",
            "version",
        ):
            equal(event[field], manifest[field], f"事件归属 {field}")
            equal(summary[field], manifest[field], f"汇总归属 {field}")
        equal(event["previous_hash"], previous, "前序事件指纹")
        body = {k: v for k, v in event.items() if k != "fingerprint"}
        payload = json.dumps(
            body,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        previous = hashlib.sha256(payload.encode()).hexdigest()
        equal(event["fingerprint"], previous, "本事件指纹")
    equal(summary["last_event_hash"], previous, "最后事件指纹")
    equal(summary["event_count"], len(events), "事件数")
    return events


def check_hand_calculation(path, summary, events):
    expected = read(ROOT / "acceptance", "golden.json")["chapter08"]["expected"]
    one, two = read(path, "rounds.json")
    equal(one["review"]["action"], "allow", "首轮审批")
    equal(one["plan"]["intents"][0]["quantity"], expected["quantity_cap"], "首轮意图")
    equal(two["plan"]["intents"], [], "第二轮新增")
    equal(
        two["plan"]["target"]["targets"][0]["target_quantity"],
        expected["decision2_target"],
        "第二轮目标",
    )
    equal(two["outcome"], "HOLD", "第二轮原因")
    equal(summary["send_calls"], expected["send_calls"], "模拟投递")
    equal(summary["fill_count"], 2, "独立成交数")
    equal(summary["last_outcome"], "HOLD", "末轮处理")
    for key, field in (
        ("collateral", "collateral"),
        ("cash", "spot_cash"),
        ("equity", "equity"),
        ("funding", "signed_funding"),
        ("fees", "total_fee"),
        ("contracts", "held"),
    ):
        equal(Decimal(summary[key]), Decimal(expected[field]), key)
    equal(summary["reconciliation_status"], "matched", "对账")
    equal(summary["open_orders"], [], "活动普通单")
    equal(summary["locks"], [], "健康路径冻结")
    protection = summary["protection"]
    equal(len(protection), 1, "保护单数")
    equal(protection[0]["quantity"], expected["protection"], "有效保护量")
    equal(
        protection[0]["active"] and protection[0]["reduce_only"], True, "有效只减仓保护"
    )
    fills = read(path, "fills.json")
    equal(len(fills), 2, "逐笔数量")
    ledger = read(path, "ledger.json")
    equal(len(ledger), len({row["idempotency_key"] for row in ledger}), "分录幂等键")
    for fill, reference in zip(fills, expected["actual_fills"], strict=True):
        equal(Decimal(fill["quantity"]), Decimal(reference["quantity"]), "逐笔成交量")
        equal(Decimal(fill["fee_amount"]), Decimal(reference["fee"]), "逐笔费用")
        equal(
            sorted(
                x["event_type"] for x in ledger if x["source_id"] == fill["fill_id"]
            ),
            ["fee", "fill"],
            "逐笔分录",
        )
        records = [
            e["body"]
            for e in events
            if e["kind"] == "accounting" and e["at"] == fill["fill_time"]
        ]
        if not records:
            raise ValueError("找不到成交后的账本截面")
        state = records[0]
        equal(
            Decimal(state["collateral"]), Decimal(reference["collateral"]), "分笔余额"
        )
        equal(
            Decimal(state["risk_occupation"]["total"]),
            Decimal(reference["in_use"]),
            "未确认撤单前占用",
        )
        equal(state["protection"][0]["quantity"], reference["protection"], "分笔保护量")
    state = read(path, "state.json")
    equal(state["orders"][0]["status"], expected["final_order_status"], "撤单终态")
    equal(
        Decimal(state["risk_occupation"]["total"]),
        Decimal(expected["in_use"]),
        "撤单终态后占用",
    )
    equal(
        [Decimal(e["amount"]) for e in ledger if e["event_type"] == "funding"],
        [Decimal(expected["signed_funding"])],
        "唯一资金费",
    )
    equal({e["decision_id"] for e in ledger}, {one["decision_id"]}, "A1 分录反查 D1")


def check_case(path, name, summary):
    manifest = read(path, "manifest.json")
    events = check_scope(path, summary, manifest)
    if name in NORMAL:
        check_hand_calculation(path, summary, events)
    if name in ("again", "resumed", "multi-resumed"):
        base = "multi" if name == "multi-resumed" else "main"
        baseline = read(path.parent / base, "economic.json")
        actual = read(path, "economic.json")
        equal(len(actual), len(baseline), "经济事件数量")
        for index, (a, b) in enumerate(zip(actual, baseline, strict=True)):
            equal(a, b, f"经济事件 {index + 1}")
    if name == "revision":
        original = read(path.parent / "main", "rounds.json")[0]
        changed = read(path, "rounds.json")[0]
        equal(
            changed["inputs"]["manifest"]["versions"],
            original["inputs"]["manifest"]["versions"],
            "修订前决策读到的版本",
        )
    if name in NO_SEND:
        equal(summary["send_calls"], 0, "禁止投递")
        equal(summary["fill_count"], 0, "禁止虚构成交")
        equal(read(path, "ledger.json"), [], "禁止虚构流水")
        equal(Decimal(summary["collateral"]), Decimal(1000), "原余额")
    if name == "timeout":
        equal(summary["send_calls"], 1, "禁止盲目重发")
        equal(summary["query_calls"] >= 1, True, "原号补查")
        equal(bool(summary["locks"]), True, "未知单锁")
    if name in ("missing-fill", "funding-sign"):
        equal(summary["reconciliation_status"], "mismatch", "逐项对账差异")
        equal(bool(summary["differences"]) and bool(summary["locks"]), True, "差异禁增")
    if name == "funding-sign":
        external = read(path, "external.json")
        equal(
            Decimal(summary["collateral"]) - Decimal(external["collateral"]),
            Decimal("0.06"),
            "资金费方向差额",
        )
    if name == "protection-gap":
        equal(bool(summary["locks"]), True, "保护缺口冻结")
    if name == "venue-reject":
        equal(
            summary["send_calls"] > 0 and summary["fill_count"] == 0,
            True,
            "真实模拟端拒绝",
        )
        equal(read(path, "ledger.json"), [], "拒单不得记账")
    if name in ("multi", "multi-resumed"):
        equal(summary["round_count"], 5, "多小时连续决策")
        equal(
            {row["instrument_id"] for row in read(path, "fills.json")},
            {"BTC-USDT", "BTC-USDT-SWAP"},
            "两种交易产品",
        )
        equal(summary["reconciliation_status"], "matched", "多轮账实")
        equal(
            (Decimal(summary["btc"]), Decimal(summary["contracts"])), (0, 0), "最终持仓"
        )
        # 直接根据示例盘口计算，含两档现货、完整退出、空头入场及止损跳价。
        amount = Decimal("0.002")
        swap = Decimal("0.003")
        fee = Decimal("0.001")
        buy, sale = (49998 + 50000) * amount, 50600 * 2 * amount
        cash = 1000 - buy * (1 + fee) + sale * (1 - fee)
        pnl = (50200 - 51210) * swap
        swap_fee = (50200 + 51210) * swap * fee
        collateral = 1000 + pnl - swap_fee
        equal(summary["send_calls"], 3, "只投递三笔普通单")
        equal(summary["fill_count"], 5, "两档现货、卖出、开空和保护平仓")
        equal(Decimal(summary["cash"]), cash, "两档现货净现金")
        equal(Decimal(summary["collateral"]), collateral, "止损后抵押品")
        equal(Decimal(summary["fees"]), (buy + sale) * fee + swap_fee, "两类费用")
        equal(Decimal(summary["equity"]), cash + collateral, "平仓后净值")
        equal(summary["last_outcome"], "NO_NEW_DECISION", "没有观点时不补发")


def check_dashboard(path, summary):
    """看板与交班材料必须引用本轮事实。渲染不得改变任何已完成的业务记录。"""
    from v5.monitor import build_dashboard

    def fingerprints():
        return {
            f.name: hashlib.sha256(f.read_bytes()).hexdigest()
            for f in path.iterdir()
            if f.is_file() and f.name != "dashboard.html"
        }

    before = fingerprints()
    build_dashboard(path)
    equal(fingerprints(), before, "生成监控前后业务文件")
    dashboard = (path / "dashboard.html").read_text(encoding="utf-8")
    forms = read(path, "monitor/forms.json")
    equal(set(forms), {"F04", "F05", "F06", "F08", "F09", "F10", "F11"}, "表单")
    for key in ("run_id", "input_fingerprint"):
        equal(summary[key] in dashboard, True, f"看板 {key}")
    for form, record in forms.items():
        for key in ("run_id", "input_fingerprint", "environment", "account_id", "mode"):
            equal(record[key], summary[key], f"{form} 归属 {key}")
        equal(record["execution_authorized"], False, f"{form} 无执行权")
    decisions = [(r["decision_id"], r["outcome"]) for r in read(path, "rounds.json")]
    actual = [(r["decision_id"], r["outcome"]) for r in forms["F04"]["rows"]]
    equal(actual, decisions, "F04 决策次序和结果")
    equal(forms["F05"]["approved"], False, "F05 未签署")
    account = forms["F06"]
    equal(account["handover_confirmed"], False, "F06 无人工接班签名")
    equal(account["status"], summary["reconciliation_status"], "F06 对账")
    equal(account["equity"], summary["equity"], "F06 净值可用性")
    local = account["local"]
    equal(Decimal(local["fees"]["USDT"]), Decimal(summary["fees"]), "F06 费用")
    equal(Decimal(local["funding"]), Decimal(summary["funding"]), "F06 资金费")
    fill_ids = [row["fill_id"] for row in read(path, "fills.json")]
    equal([row["fill_id"] for row in local["fills"]], fill_ids, "F06 成交顺序")
    for fill_id in fill_ids:
        equal(fill_id in dashboard, True, "看板反查成交")
    if summary["locks"] or summary["fault"] in ("heartbeat-loss", "clock-drift"):
        equal(forms["F08"]["unresolved"] > 0, True, "F08 事故未自动关闭")
    pending = forms["F11"]["rows"]
    equal([r["id"] for r in pending], list(range(1, 12)), "F11 独立核决事项")
    equal(all(r["approved_by"] is None for r in pending), True, "F11 保留待批")


def execute(directory: Path, name: str):
    if name in ("resumed", "multi-resumed"):
        scenario = (
            ROOT / "examples/multi_hour.json" if name == "multi-resumed" else None
        )
        run_replay(scenario, output=directory, stop_after_first_fill=True)
        return resume_run(directory)
    if name == "multi":
        return run_replay(ROOT / "examples/multi_hour.json", output=directory)
    if name in ("shadow", "paper"):
        return run_replay(output=directory, mode=name)
    return run_replay(
        output=directory, fault="none" if name in {"main", "again"} else name
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-dashboard", action="store_true", help="只核验业务文件，单列监控未测"
    )
    args = parser.parse_args()
    root = ROOT / "runs" / datetime.now(UTC).strftime("cases-%Y%m%dT%H%M%S%fZ")
    root.mkdir(parents=True, exist_ok=False)
    print(root, flush=True)
    rows = []
    for name, title in CASES.items():
        row = {"case": name, "title": title, "passed": False, "dashboard": False}
        path = root / name
        try:
            execute(path, name)
            summary = read(path, "summary.json")
            row.update(
                {
                    key: summary[key]
                    for key in (
                        "run_id",
                        "input_fingerprint",
                        "send_calls",
                        "query_calls",
                        "fill_count",
                        "cash",
                        "collateral",
                        "fees",
                        "funding",
                        "contracts",
                        "reconciliation_status",
                        "last_outcome",
                    )
                }
            )
            row["locks"] = len(summary["locks"])
            check_case(path, name, summary)
            if not args.no_dashboard:
                check_dashboard(path, summary)
                row["dashboard"] = True
            row["passed"] = True
        except (
            ValueError,
            RuntimeError,
            KeyError,
            IndexError,
            TypeError,
            ImportError,
            OSError,
        ) as exc:
            row["error"] = f"{type(exc).__name__} {exc}"[:600]
        rows.append(row)
        print(title, row.get("error", "核对通过"), flush=True)
    unique = len({r.get("run_id") for r in rows}) == len(rows)
    ok = unique and all(row["passed"] for row in rows)
    (root / "cases.json").write_text(
        json.dumps(
            {"passed": ok, "unique_runs": unique, "cases": rows},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    lines = [
        "# 独立回放核对",
        "",
        "故障用例核对通过表示系统识别了异常并按约定限制动作。所有余额均为本地模拟。",
        "",
        "|场景|与预期一致|模拟投递|补查|成交|永续抵押品 USDT|对账|冻结记录|证据|",
        "|---|---|---:|---:|---:|---:|---|---:|---|",
    ]
    for row in rows:
        name = row["case"]
        refs = (
            f"[汇总]({name}/summary.json)"
            if (root / name / "summary.json").is_file()
            else "[错误](cases.json)"
        )
        if row["dashboard"]:
            refs += (
                f" · [看板]({name}/dashboard.html) · [表单]({name}/monitor/forms.json)"
            )
        cells = (
            [row["title"], "是" if row["passed"] else "否"]
            + [
                str(row.get(k, "—"))
                for k in (
                    "send_calls",
                    "query_calls",
                    "fill_count",
                    "collateral",
                    "reconciliation_status",
                    "locks",
                )
            ]
            + [refs]
        )
        lines.append("|" + "|".join(cells) + "|")
    if args.no_dashboard:
        lines.extend(["", "本批次只核对业务文件，未运行看板与治理表单。"])
    (root / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
