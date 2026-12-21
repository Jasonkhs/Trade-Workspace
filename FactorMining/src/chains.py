"""新假设、定向改进的调度与审查。模型不能指定谱系、试验预算或入库状态。"""

import hashlib

from .expressions import MAX_WINDOW, OPERATOR_SIGNATURES, inspect_formula

TAGS = {
    "turnover": "减少不必要的信号跳动",
    "redundancy": "削弱与已有因子的重合",
    "monotonicity": "改善训练期各分组的有序性",
    "robustness": "降低异常值和单次观测的影响",
    "liquidity": "检查流动性不足时的信号偏差",
}
PROPOSAL_KEYS = (
    "name",
    "category",
    "logic",
    "formula",
    "fields",
    "direction",
    "windows",
    "failure_regime",
    "code",
    "change_reason",
)
IDENTITY_KEYS = (
    "id",
    "root_id",
    "parent_id",
    "version",
    "chain",
    "round",
    "mock",
    "signature",
)


def text_list(value, *, nonempty=False):
    return (
        isinstance(value, list)
        and (bool(value) or not nonempty)
        and all(isinstance(item, str) and item.strip() for item in value)
    )


def proposal_view(record):
    return {key: record[key] for key in PROPOSAL_KEYS + IDENTITY_KEYS if key in record}


def training_view(record):
    """只从可信字段构建提案上下文，不依赖在审计原文中寻找并删除敏感片段。"""
    report = record.get("engine_report") or {}
    return {
        **proposal_view(record),
        "chosen_window": report.get("chosen_window"),
        "train": report.get("train"),
        "windows_tried": report.get("windows_tried", {}),
        "review": feedback(record),
    }


def feedback(record):
    result = record["result"]
    stage = result.split("@")[-1]
    labels = {
        "engine": "未通过硬闸门，停止该分支",
        "deepseek": "审计未通过，停止该分支",
        "glm": "风控拒绝，停止该分支",
        "proposal": "提案无效或结构重复，勿重提",
        "pending": "风控审查不完整，不可入库或改写",
        "budget": "没有可用的试验名额",
        "interrupted": "计算中断，不重试该窗口",
        "improve": "审计通过，可在原假设与方向下改进",
    }
    reasons = [labels.get(stage, "已完成审查")]
    if result == "improve":
        report = record["engine_report"]
        # 引擎 improve 只可能来自训练期单调性或和已有库的相关性。
        if report["code_verdict"]["verdict"] == "improve":
            for reason in report["code_verdict"]["reasons"]:
                if reason.startswith("分层收益单调性"):
                    reasons.append(TAGS["monotonicity"])
                elif reason.startswith("与因子库"):
                    reasons.append(TAGS["redundancy"])
        tag = record["evaluator_report"].get("improvement_tag")
        if isinstance(tag, str) and tag in TAGS:
            reasons.append(TAGS[tag])
    return {
        "factor": record["name"],
        "outcome": result.split("@")[0],
        "stage": "engine/deepseek" if stage == "improve" else stage,
        "reasons": reasons,
    }


def eligible_parents(state, loop: dict) -> list[dict]:
    """每个根只看最后一个已完成的版本。被淘汰的子代不会使上一代重新排队。"""
    latest = {record["root_id"]: record for record in state.chains}
    parents = []
    for record in latest.values():
        if (
            record["round"] <= state.counters["round"]
            and record["result"] == "improve"
            and record.get("stop_reason") in (None, "awaiting_rewrite")
            and record["version"] <= loop.get("max_rewrites", 2)
            and record["chain"] in ("generate", "optimize")
            and not record.get("risk_review")
        ):
            # 续跑不能仅凭一个结果标签恢复改写资格。
            checked = dict(record)
            checked.pop("result")
            audit(checked, record.get("evaluator_report"), loop)
            if checked.get("result") == "improve":
                parents.append(record)
    parents.sort(key=lambda item: (item["round"], item["id"]))
    return parents[: min(loop.get("optimize_per_round", 2), loop["factors_per_round"])]


def _ask(client, prompt, payload):
    response = client.chat_json(prompt, payload)
    factors = response.get("factors") if isinstance(response, dict) else None
    if not isinstance(factors, list):
        raise ValueError("提案响应必须包含 factors 数组")
    return factors[: payload["num_factors"]]


def plan_round(
    state,
    loop,
    strategy,
    client,
    prompts,
    fields,
    rnd,
    mock,
    *,
    empty_optimizations=None,
):
    """先冻结整轮名额，当前轮内任何结果均不能影响本轮提案。"""
    parents = eligible_parents(state, loop) if strategy == "dual" else []
    new_count = loop["factors_per_round"] - len(parents)
    common = {
        "round": rnd,
        "available_fields": sorted(fields),
        "max_windows": loop["max_windows"],
        **state.prompt_summary(),
        "last_review": state.counters["feedback"],
    }
    if strategy != "classic":
        common["operators"] = list(OPERATOR_SIGNATURES)
    queue = []
    if new_count:
        chain = "classic" if strategy == "classic" else "generate"
        payload = {
            **common,
            "task": "propose_factors" if chain == "classic" else "generate",
            "num_factors": new_count,
            "offset": sum(item["chain"] == chain for item in state.chains),
        }
        proposals = _ask(client, prompts[chain], payload)
        queue.extend((chain, None, raw) for raw in proposals)
    for parent in parents:
        history = [
            entry for entry in state.chains if entry["root_id"] == parent["root_id"]
        ]
        payload = {
            **common,
            "task": "optimize",
            "num_factors": 1,
            "seed": proposal_view(history[0]),
            "parent": training_view(parent),
            "history": [training_view(entry) for entry in history],
        }
        proposals = _ask(client, prompts["optimize"], payload)
        if proposals:
            queue.append(("optimize", parent, proposals[0]))
        elif empty_optimizations is not None:
            # 空响应占本轮名额，不产生版本号或窗口试验。耐心上限仍然生效。
            empty_optimizations.append(parent["id"])

    used_names = state.names()
    seen = {entry.get("signature") for entry in state.chains}
    roots = {
        entry["id"]: entry for entry in state.chains if entry["id"] == entry["root_id"]
    }
    records = []
    for index, (chain, parent, raw) in enumerate(queue, start=1):
        candidate_id = f"r{rnd:04d}-{index:03d}"
        raw = raw if isinstance(raw, dict) else {}
        name = raw.get("name")
        name_ok = isinstance(name, str) and bool(name.strip())
        name = state.unique_name(name if name_ok else "invalid", used_names)
        used_names.add(name)
        record = {
            "id": candidate_id,
            "round": rnd,
            "chain": chain,
            "mock": mock,
            "name": name,
            "root_id": parent["root_id"] if parent else candidate_id,
            "parent_id": parent["id"] if parent else None,
            "version": parent["version"] + 1 if parent else 1,
            "formula": None,
            "signature": None,
            "change_reason": None,
            "direction": None,
            "windows": [],
            "engine_report": None,
            "evaluator_report": None,
            "risk_review": None,
            "stop_reason": None,
        }
        try:
            if not name_ok:
                raise ValueError("模型未返回有效名称或缺失提案")
            _normalize(record, raw, fields, loop, parent)
            if parent and not set(record["fields"]).intersection(
                roots[record["root_id"]]["fields"]
            ):
                raise ValueError("改进必须保留根假设的核心输入字段")
            if record["signature"] in seen:
                raise ValueError("结构重复或仅改变窗口、常数、符号")
            seen.add(record["signature"])
        except ValueError as error:
            finish(record, "drop@proposal", [str(error)], loop)
        records.append(record)
    return records


def _normalize(record, raw, fields, loop, parent):
    classic = record["chain"] == "classic"
    for key in ("category", "logic", "failure_regime", "direction"):
        value = raw.get(key)
        if not classic and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"缺少有效的 {key}")
        record[key] = value
    if record["direction"] not in ("positive", "negative"):
        raise ValueError("方向必须预先声明为 positive 或 negative")
    windows = raw.get("windows")
    if (
        not isinstance(windows, list)
        or not windows
        or any(type(w) is not int or not 1 <= w <= MAX_WINDOW for w in windows)
    ):
        raise ValueError(f"窗口必须是 1 至 {MAX_WINDOW} 的正整数")
    if len(windows) > 3 or len(set(windows)) != len(windows):
        raise ValueError("最多声明三个不同的窗口")
    record["windows"] = windows[: loop["max_windows"]]
    if classic:
        code = raw.get("code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("经典提案缺少代码")
        record.update(
            code=code,
            formula=raw.get("formula"),
            fields=raw.get("fields"),
            signature=hashlib.sha256(code.encode("utf-8")).hexdigest(),
        )
        return

    if "code" in raw:
        raise ValueError("公式模式不接受 Python 代码")
    formula = raw.get("formula", raw.get("expression"))
    if raw.get("expression", formula) != formula:
        raise ValueError("表达式与公式声明不一致")
    record["formula"] = formula if isinstance(formula, str) else None
    canonical, signature, referenced, variable = inspect_formula(formula)
    record.update(formula=canonical, fields=referenced, signature=signature)
    if not text_list(raw.get("fields")) or sorted(raw["fields"]) != referenced:
        raise ValueError("声明的字段必须与公式使用的字段一致")
    if not set(referenced).issubset(fields):
        raise ValueError("公式引用了当前行情没有的字段")
    if not variable:
        record["windows"] = windows[:1]
    if parent:
        change = raw.get("change_reason")
        if raw.get("parent_id") != parent["id"]:
            raise ValueError("改进必须指明本次分配的父本")
        if not isinstance(change, str) or not change.strip():
            raise ValueError("改进必须说明修改理由")
        record["change_reason"] = change
        if record["direction"] != parent["direction"]:
            raise ValueError("禁止改写时翻转方向")
        if not set(referenced).intersection(parent["fields"]):
            raise ValueError("改进必须保留父本的核心输入字段")
    elif raw.get("parent_id") is not None:
        raise ValueError("新假设不能冒充已有分支的改进")


def finish(record, result, reasons, loop):
    record.update(result=result, reasons=reasons)
    if result == "improve":
        if record["version"] > loop.get("max_rewrites", 2):
            record["stop_reason"] = "rewrite_limit"
        return
    record["stop_reason"] = result


def audit(record, response, loop):
    """拒绝错配、缺审和未知结论。引擎 improve 即使遇到 keep 也不能晋级。"""
    ds = response if isinstance(response, dict) else {}
    record["evaluator_report"] = ds
    code_audit = ds.get("code_audit")
    verdict = ds.get("verdict")
    engine = record.get("engine_report") or {}
    cv = engine.get("code_verdict", {})
    if (
        cv.get("verdict") not in ("keep", "improve")
        or cv.get("fatal")
        or engine.get("factor", record["name"]) != record["name"]
        or engine.get("lookahead_check", {"passed": True}).get("passed") is not True
    ):
        finish(record, "drop@engine", ["引擎未通过"], loop)
    elif (
        ds.get("factor") != record["name"]
        or not isinstance(code_audit, dict)
        or code_audit.get("passed") is not True
        or not isinstance(code_audit.get("issues", []), list)
        or not text_list(ds.get("improvement_suggestions", []))
        or verdict not in ("keep", "improve", "drop")
        or not text_list(ds.get("reasons"), nonempty=True)
    ):
        finish(record, "drop@deepseek", ["审计失败、结果错配或格式无效"], loop)
    elif verdict == "drop":
        finish(record, "drop@deepseek", ds["reasons"], loop)
    elif cv["verdict"] == "improve" or verdict == "improve":
        finish(record, "improve", cv["reasons"] + ds["reasons"], loop)


def review(record, response, loop):
    # 断点重放时也要求两道前置审查有匹配证据。
    audit(record, record.get("evaluator_report"), loop)
    if record.get("result"):
        return
    gl = response if isinstance(response, dict) else {}
    rows = gl.get("reviews")
    matches = (
        [
            item
            for item in rows
            if isinstance(item, dict) and item.get("factor") == record["name"]
        ]
        if isinstance(rows, list)
        else []
    )
    rv = matches[0] if len(matches) == 1 else {}
    record["risk_review"] = rv
    verdict = rv.get("verdict")
    issues = rv.get("critical_issues")
    changes = rv.get("required_changes", [])
    if (
        verdict not in ("pass", "conditional", "reject")
        or not text_list(issues, nonempty=True)
        or not text_list(changes, nonempty=verdict == "conditional")
        or not text_list(rv.get("disagreements_with_evaluator", []))
        or not isinstance(gl.get("suggested_constraints", {}), dict)
    ):
        finish(record, "pending", ["风控缺审、结论冲突或格式无效"], loop)
    elif verdict == "reject":
        finish(record, "drop@glm", issues, loop)
    else:
        record["constraints"] = gl.get("suggested_constraints", {})
        status = "accepted" if verdict == "pass" else "conditional"
        finish(
            record,
            status,
            [
                "引擎和审计通过，风控"
                + ("通过" if status == "accepted" else "附条件通过"),
                *issues,
            ],
            loop,
        )


def library_entry(record, strategy):
    """入库和恢复共用同一份准入检查，不能只凭状态字段加载因子。"""
    report, rv = record["engine_report"], record["risk_review"]
    verified = dict(record)
    result = verified.pop("result")
    review(
        verified,
        {"reviews": [rv], "suggested_constraints": record.get("constraints")},
        {},
    )
    if (
        result not in ("accepted", "conditional")
        or verified.get("result") != result
        or report.get("lookahead_check", {}).get("passed") is not True
        or report.get("chosen_window") not in record["windows"]
    ):
        raise ValueError("因子库条目缺少有效的引擎、审计或风控证据")
    return {
        **proposal_view(record),
        "code": record.get("code", record["formula"]),
        "source_type": "python" if strategy == "classic" else "formula",
        "sign": 1 if record["direction"] == "positive" else -1,
        "window": report["chosen_window"],
        "status": result,
        "train": report["train"],
        "valid": report["valid"],
        "conditions": rv.get("required_changes", []),
        "constraints": record["constraints"],
    }
