"""续跑前交叉核对各文件。不得用缺省空列表覆盖有记录的研究。"""

from collections import Counter

from . import chains


def _require(condition, message):
    if not condition:
        raise ValueError(f"研究状态不一致，{message}")


def _window_count(row, start, active=None):
    """返回有证据的实际窗口数。中断时最后一笔预记可能尚未生成报告。"""
    report = row.get("engine_report")
    windows = row["windows"]
    if active is not None:
        _require(not report and row["trial_start"] == start, "中断窗口起点无效")
        _require(active["window"] in windows, "中断窗口不属于本次提案")
        return windows.index(active["window"]) + 1
    if report is None:
        _require(
            row.get("result") in (None, "drop@budget", "drop@proposal"), "缺少引擎报告"
        )
        _require("trial_start" not in row, "已消耗窗口但缺少计算证据")
        return 0
    actual = report["attempted_windows"]
    _require(row["trial_start"] == start, "累计试验起点错误")
    _require(
        actual and actual == windows[: len(actual)], "实际试验与预先声明的窗口不一致"
    )
    if not report["code_verdict"].get("fatal"):
        _require(
            list(report["windows_tried"]) == list(map(str, actual)),
            "训练窗口记录不一致",
        )
        _require(report["chosen_window"] in actual, "选中的窗口没有试验凭据")
    return len(actual)


def _check_batch(records, info, metadata, start, *, pending=False, active=None):
    empty = info.get("empty_optimizations", [])
    _require(
        len(records) + len(empty) <= metadata["loop"]["factors_per_round"],
        "超出本轮名额",
    )
    _require(len(set(empty)) == len(empty), "空改进记录重复")
    charged = 0
    found = False
    for i, row in enumerate(records, start=1):
        expected_id = f"r{info['round']:04d}-{i:03d}"
        _require(
            row["round"] == info["round"] and row["id"] == expected_id,
            "候选编号或轮次错误",
        )
        _require(row["mock"] is metadata["mock"], "候选模型模式错误")
        _require(row["parent_id"] not in empty, "空响应不能产生子代")
        current = active if active and row["id"] == active["id"] else None
        if current:
            found = True
        elif found:
            _require(row["engine_report"] is None, "中断点后出现未记账的计算")
        if pending:
            _require(
                row.get("result") not in ("accepted", "conditional"),
                "未完成轮次不得入库",
            )
        else:
            _require(bool(row.get("result")), "已完成轮次缺少审查结论")
        charged += _window_count(row, start + charged, current)
    _require(not active or found, "中断记录没有对应提案")
    return charged


def _validate(state, metadata):
    counters = state.counters
    rounds, tried = counters["round"], counters["n_tried"]
    _require(type(rounds) is int and rounds >= 0, "轮次无效")
    _require(
        type(tried) is int and 0 <= tried <= metadata["loop"]["max_total_trials"],
        "累计试验计数无效",
    )
    committed = (state.lib_p, state.drop_p, state.chain_p, state.log_p)
    if rounds:
        _require(all(file.is_file() for file in committed), "已提交的轮次缺少状态文件")
    if any(file.exists() for file in committed):
        _require(state.cnt_p.is_file(), "缺少累计计数器")

    history = state.recent_rounds(rounds + 1)
    _require(len(history) == rounds, "迭代日志与轮次不符")
    standalone = counters.get("standalone_trials", [])
    between = Counter(entry["round"] for entry in standalone)
    _require(all(0 <= n <= rounds for n in between), "单独试验轮次错误")
    cursor, total, no_progress = 0, 0, 0
    library, dropped, feedback = [], [], []
    for rnd, log in enumerate(history, start=1):
        _require(
            log["round"] == rnd
            and log["mock"] is metadata["mock"]
            and log["strategy"] == metadata["strategy"],
            "轮次或运行方式不符",
        )
        batch = state.chains[cursor : cursor + log["proposed"]]
        _require(len(batch) == log["proposed"], "链历史缺少已提交提案")
        cursor += len(batch)
        total += between[rnd - 1]
        charged = _check_batch(batch, log, metadata, total)
        total += charged
        _require(
            log["trials"] == charged and log["n_tried_total"] == total,
            "轮次试验数与窗口证据不符",
        )
        accepted, outcomes, feedback = [], [], []
        for row in batch:
            result = row["result"]
            outcomes.append({"id": row["id"], "factor": row["name"], "result": result})
            if result in ("accepted", "conditional"):
                library.append(chains.library_entry(row, metadata["strategy"]))
                accepted.append(row["name"])
            else:
                feedback.append(chains.feedback(row))
                if result.startswith("drop@"):
                    entry = state.dropped_entry(
                        row, result.split("@")[1], row["reasons"], rnd
                    )
                    entry["feedback_label"] = feedback[-1]["reasons"][0]
                    dropped.append(entry)
        _require(
            accepted == log["accepted"] and outcomes == log["outcomes"],
            "审查结论与轮次日志不符",
        )
        _require(len(library) == log["library_size"], "入库数量与日志不一致")
        no_progress = 0 if accepted else no_progress + 1
    _require(cursor == len(state.chains), "存在未登记的链历史，禁止回滚预算")
    _require(
        library == state.library and dropped == state.dropped,
        "因子库或淘汰清单与链历史不符",
    )
    _require(
        feedback == counters["feedback"] and no_progress == counters["no_progress"],
        "研究反馈或无进展轮次与历史不符",
    )

    total += between[rounds]
    pending, active = counters.get("pending"), counters.get("in_flight")
    if pending is not None:
        _require(
            pending["round"] == rounds + 1 and pending["n_start"] == total,
            "未完成的轮次或起始预算错误",
        )
        total += _check_batch(
            pending["records"], pending, metadata, total, pending=True, active=active
        )
    elif active:
        _require(
            standalone and {**active, "round": rounds} == standalone[-1],
            "中断的独立试验没有对应凭证",
        )
    _require(total == tried, "累计试验数与已完成和未完成的窗口证据不符")


def validate_ledger(state, metadata):
    try:
        _validate(state, metadata)
    except (KeyError, TypeError, IndexError, AttributeError) as error:
        raise ValueError("研究状态格式损坏或关键证据缺失，无法续跑") from error
