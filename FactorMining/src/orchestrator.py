"""多因子挖掘入口。GPT 提案、引擎硬闸门、DeepSeek 审计、GLM 风控。

离线演练   python -m src.orchestrator --mock --rounds 3
生成对照   python -m src.orchestrator --mock --strategy generation
正式研究   python -m src.orchestrator --allow-api --rounds 5
一次终审   python -m src.orchestrator --final
"""

import argparse
import json
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from . import chains
from .backtest import Backtester, composite, jsonable
from .data_loader import build_universe, load_panel, restrict
from .factor_engine import FactorEngine, Formula
from .gates import judge
from .llm_clients import get_client
from .research_report import explain_reasons, export_report
from .research_run import (
    STRATEGIES,
    bind_run,
    check_unlocked,
    describe_run,
    exclusive,
    load_yaml,
    run_path,
    validate_config,
)
from .state import State, write_json

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT
STOP_LABELS = {
    "target_accepted": "已达到目标入库数量",
    "budget_exhausted": "累计窗口试验预算已耗尽",
    "patience": "连续无新增轮数达到上限",
    "round_limit": "本次请求轮数已完成，可续跑",
}


def load_config(path=None) -> dict:
    base = ROOT / "config.yaml"
    if not base.exists():
        base = ASSETS / "config.yaml"
    return load_yaml(base, ROOT / path if path else None)


def render(text: str, mapping: dict) -> str:
    for k, v in mapping.items():
        text = text.replace("{" + k + "}", str(v))
    return text


class Pipeline:
    def __init__(
        self,
        cfg: dict,
        mock: bool = False,
        include_test: bool = False,
        need_llm: bool = True,
        *,
        strategy: str = "dual",
        run_dir=None,
        allow_api: bool = False,
        _existing_only: bool = False,
    ):
        if include_test:
            raise SystemExit("禁止在迭代接口加载测试集，请使用一次性 --final")
        self.cfg, self.mock, self.strategy = deepcopy(cfg), mock, strategy
        self.run_dir = run_path(ROOT, run_dir, mock, strategy)
        check_unlocked(ROOT, self.run_dir)
        if need_llm and not mock and not allow_api:
            raise SystemExit("正式模型需要显式 --allow-api，离线演练请使用 --mock")
        validate_config(cfg, strategy)
        self.tr, self.va = self.cfg["splits"]["train"], self.cfg["splits"]["valid"]
        self._prepare_data(
            load_panel(self.cfg, ROOT, include_test=False), include_test=False
        )
        self.metadata = describe_run(ROOT, cfg, strategy, mock, self.data)
        if self.metadata["kind"] == "synthetic" and not mock:
            raise SystemExit("合成行情只能用于 --mock 离线演练")
        if self.metadata["research_only"] and not mock:
            if run_dir is None:
                self.run_dir = (ROOT / "runs" / f"research-{strategy}").resolve()
            if self.run_dir == ROOT.resolve():
                raise ValueError("研究样例须使用独立输出目录，不能覆盖正式库")
            check_unlocked(ROOT, self.run_dir)
        if self.run_dir.is_relative_to((ROOT / cfg["data"]["dir"]).resolve()):
            raise ValueError("研究输出不得存入行情目录")
        with exclusive(self.run_dir):
            self.state = bind_run(
                ROOT, self.run_dir, self.metadata, existing_only=_existing_only
            )
        self._rebuild_panels()
        self._active_writer = False
        self.clients, self.prompts = {}, {}
        if need_llm:
            self.clients = {
                role: get_client(role, cfg, mock, self.run_dir)
                for role in ("gpt", "deepseek", "glm")
            }
            self._load_prompts()

    def _prepare_data(self, full, *, include_test):
        uni_full = build_universe(full, self.cfg)
        self.data, self.universe = restrict(full, uni_full, self.cfg, include_test)
        self.engine = FactorEngine(self.data, self.universe, self.cfg)
        self.bt = Backtester(self.data, self.cfg)

    @contextmanager
    def _writing(self):
        """防止两个先后构造的实例用同一份旧计数发起新试验。"""
        with exclusive(self.run_dir):
            check_unlocked(ROOT, self.run_dir)
            if (
                describe_run(ROOT, self.cfg, self.strategy, self.mock, self.data)
                != self.metadata
            ):
                raise ValueError("研究输入或配置已改变，请使用原始协议恢复")
            current = bind_run(ROOT, self.run_dir, self.metadata)
            if (
                current.counters != self.state.counters
                or current.chains != self.state.chains
                or current.library != self.state.library
                or current.dropped != self.state.dropped
            ):
                raise ValueError("状态已被其他实例更新，请重新加载")
            self._active_writer = True
            try:
                yield
            finally:
                self._active_writer = False

    def _load_prompts(self):
        c, b = self.cfg, self.cfg["backtest"]
        folder = ASSETS / "prompts"
        shared = (folder / "00_shared_context.md").read_text(encoding="utf-8")
        shared = render(
            shared,
            {
                "N": c["data"]["universe_top_n"],
                "freq": c["data"]["freq"],
                "fields": ", ".join(self.data.keys()),
                "train": f"{self.tr[0]} ~ {self.tr[1]}",
                "rebalance_bars": b["rebalance_bars"],
                "fee_bps": b["fee_bps"],
                "slippage_bps": b["slippage_bps"],
            },
        )
        files = {
            "classic": "01_factor_researcher",
            "generate": "01_generate",
            "optimize": "01_optimize",
            "deepseek": "02_backtest_evaluator",
            "glm": "03_risk_reviewer",
        }
        for role, filename in files.items():
            body = (folder / f"{filename}.md").read_text(encoding="utf-8")
            period = (
                f"{self.va[0]} ~ {self.va[1]}"
                if role in ("deepseek", "glm")
                else "仅供独立复核"
            )
            self.prompts[role] = (
                render(shared, {"valid": period}) + "\n\n---\n\n" + body
            )
        self.prompts["gpt"] = self.prompts[
            "classic" if self.strategy == "classic" else "generate"
        ]

    def _source(self, prop):
        # 由运行协议决定求值路径，模型提交的任何字符串均不能切换到经典模式。
        return prop["code"] if self.strategy == "classic" else Formula(prop["formula"])

    def _rebuild_panels(self):
        self.panels = {
            e["name"]: self.engine.build(self._source(e), e["window"], e["sign"])
            for e in self.state.library
        }

    def evaluate(self, prop: dict):
        """每个窗口先持久化试验次数。只按训练 ICIR 选一个窗口送入验证。"""
        check_unlocked(ROOT, self.run_dir)
        if self._active_writer:
            return self._evaluate(prop)
        # 保留单因子接口，但不能用旧实例覆盖已提交的预算或打断未完成轮次。
        with self._writing():
            if self.state.counters.get("pending") or self._stop_reason():
                raise ValueError("存在未完成轮次或本研究已停止")
            result = self._evaluate(prop)
            self.state.counters.pop("in_flight", None)
            self.state.save_progress()
            return result

    def _evaluate(self, prop):
        loop = self.cfg["loop"]
        sign = 1 if prop["direction"] == "positive" else -1
        remaining = loop["max_total_trials"] - self.state.counters["n_tried"]
        windows = prop["windows"][: min(loop["max_windows"], max(remaining, 0))]
        report = {
            "factor": prop["name"],
            "category": prop.get("category"),
            "direction": prop["direction"],
            "windows_tried": {},
            "attempted_windows": [],
        }

        def failed(reason):
            report["code_verdict"] = {
                "verdict": "drop",
                "fatal": True,
                "reasons": [reason],
            }
            return report, None

        if not windows:
            return failed("累计试验预算已耗尽或窗口无效")
        source = self._source(prop)
        cands = {}
        for w in windows:
            self.state.reserve(
                prop.get("id", prop["name"]), w, loop["max_total_trials"]
            )
            report["attempted_windows"].append(w)
            try:
                check = self.engine.lookahead_check(source, w)
                if not check["passed"]:
                    report["lookahead_check"] = {**check, "window": w}
                    return failed(
                        f"未来函数检测失败，窗口 {w} 的截断结果与全量结果不一致"
                    )
                panel = self.engine.build(source, w, sign)
                metrics = self.bt.metrics(panel, *self.tr)
                cands[w] = (panel, metrics)
                report["windows_tried"][str(w)] = {
                    "train_rank_ic": metrics["rank_ic_mean"],
                    "train_icir": metrics["rank_icir"],
                }
            except Exception as error:
                return failed(
                    f"窗口 {w} 执行失败，{type(error).__name__} {str(error)[:200]}"
                )
        report["lookahead_check"] = {"passed": True}

        def training_score(window):
            value = cands[window][1]["rank_icir"]
            return value if value is not None else float("-inf")

        best_w = max(cands, key=training_score)
        f, train_m = cands[best_w]
        valid_m = self.bt.metrics(f, *self.va)
        corrs = {n: abs(self.bt.corr(f, p, *self.tr)) for n, p in self.panels.items()}
        corrs = {n: c for n, c in corrs.items() if c == c}
        most = max(corrs, key=corrs.get) if corrs else None
        info = {
            "train": train_m,
            "valid": valid_m,
            "coverage": self.engine.coverage(f),
            "max_abs_corr_with_library": corrs[most] if most else None,
            "most_correlated": most,
        }
        cv = judge(info, self.cfg, self.state.counters["n_tried"])
        cv["reasons"] = explain_reasons(cv["reasons"], info)
        report.update(
            {
                **info,
                "chosen_window": best_w,
                "ic_decay_train": self.bt.ic_decay(f, *self.tr),
                "code_verdict": {**cv, "fatal": False},
            }
        )
        return jsonable(report), f

    def portfolio_report(self, extra: dict = None):
        panels = [
            self.panels[e["name"]]
            for e in self.state.library
            if e["status"] == "accepted"
        ]
        panels += list((extra or {}).values())
        if not panels:
            return None
        comp = composite(panels)
        return {
            "n_factors": len(panels),
            "train": self._brief(self.bt.metrics(comp, *self.tr)),
            "valid": self._brief(self.bt.metrics(comp, *self.va)),
        }

    @staticmethod
    def _brief(m: dict) -> dict:
        keys = (
            "rank_ic_mean",
            "rank_icir",
            "rank_ic_t",
            "monotonicity",
            "net_ann_return",
            "net_sharpe",
            "max_drawdown",
            "avg_turnover",
        )
        return {k: m.get(k) for k in keys}

    def _screen(self, record):
        """计算结果先于审计落盘。审计或风控中断后可重建已选面板，无需再试窗口。"""
        st, loop = self.state, self.cfg["loop"]
        panel = None
        if record.get("result"):
            return None
        in_flight = st.counters.get("in_flight", {})
        if in_flight.get("id") == record["id"]:
            count = st.counters["n_tried"] - record["trial_start"]
            record["engine_report"] = {
                "attempted_windows": record["windows"][:count],
                "code_verdict": {
                    "verdict": "drop",
                    "fatal": True,
                    "reasons": ["上次运算中断"],
                },
            }
            chains.finish(
                record, "drop@interrupted", ["运算中断，已保留消耗的窗口预算"], loop
            )
            st.counters.pop("in_flight")
            st.save_progress()
            return None
        if not record["engine_report"]:
            if st.counters["n_tried"] >= loop["max_total_trials"]:
                chains.finish(record, "drop@budget", ["试验名额耗尽，未计算"], loop)
                return None
            record["trial_start"] = st.counters["n_tried"]
            report, panel = self.evaluate(record)
            record["engine_report"] = report
            st.counters.pop("in_flight", None)
            st.save_progress()
        report = record["engine_report"]
        cv = report["code_verdict"]
        print(f"  [{record['name']}] 引擎 {cv['verdict']}")
        if cv["verdict"] not in ("keep", "improve"):
            chains.finish(record, "drop@engine", cv["reasons"], loop)
            return None
        ds = record["evaluator_report"]
        if ds is None:
            payload = {
                "task": "evaluate_factor",
                "factor_proposal": chains.proposal_view(record),
                "engine_report": report,
            }
            if self.mock:
                payload["simulation_case"] = self.metadata["kind"]
            ds = self.clients["deepseek"].chat_json(self.prompts["deepseek"], payload)
        chains.audit(record, ds, loop)
        st.save_progress()
        if record.get("result"):
            return None
        if panel is None:
            sign = 1 if record["direction"] == "positive" else -1
            panel = self.engine.build(
                self._source(record), report["chosen_window"], sign
            )
        return panel

    def _review_batch(self, records, extra):
        candidates = [record for record in records if record["name"] in extra]
        if not candidates:
            return
        payload = {
            "task": "review_candidates",
            "candidates": [
                {
                    "factor_proposal": chains.proposal_view(record),
                    "engine_report": record["engine_report"],
                    "evaluator_report": record["evaluator_report"],
                }
                for record in candidates
            ],
            "library": self.state.prompt_summary()["existing_factors"],
            "portfolio_current": self.portfolio_report(),
            "portfolio_with_candidates": self.portfolio_report(extra),
            "iteration_log": self.state.recent_rounds(5),
            "n_tried_total": self.state.counters["n_tried"],
        }
        response = self.clients["glm"].chat_json(self.prompts["glm"], payload)
        for record in candidates:
            chains.review(record, response, self.cfg["loop"])

    def _commit_round(self, pending, extra, *, last):
        st, rnd = self.state, pending["round"]
        records = pending["records"]
        accepted, feedback, outcomes = [], [], []
        previous = {record["id"]: record for record in st.chains}
        for record in records:
            name, result = record["name"], record["result"]
            if record["parent_id"]:
                previous[record["parent_id"]]["stop_reason"] = "rewritten"
            if result in ("accepted", "conditional"):
                entry = chains.library_entry(record, self.strategy)
                st.library.append(entry)
                self.panels[name] = extra[name]
                accepted.append(name)
            else:
                feedback.append(chains.feedback(record))
                if result.startswith("drop@"):
                    st.add_dropped(record, result.split("@")[1], record["reasons"], rnd)
                    st.dropped[-1]["feedback_label"] = feedback[-1]["reasons"][0]
                if result == "improve" and self.strategy != "dual":
                    record["stop_reason"] = "optimization_disabled"
            outcomes.append({"id": record["id"], "factor": name, "result": result})

        st.counters.pop("pending")
        st.counters.update(
            round=rnd,
            feedback=feedback,
            no_progress=0 if accepted else st.counters["no_progress"] + 1,
        )
        stop = self._stop_reason()
        st.counters["stop_reason"] = stop or ("round_limit" if last else None)
        for record in records:
            if not record.get("stop_reason"):
                record["stop_reason"] = stop or "awaiting_rewrite"
        st.chains.extend(records)
        if stop:
            for record in st.chains:
                if record["stop_reason"] == "awaiting_rewrite":
                    record["stop_reason"] = stop
        st.save(
            {
                "round": rnd,
                "proposed": len(records),
                "empty_optimizations": pending.get("empty_optimizations", []),
                "accepted": accepted,
                "outcomes": outcomes,
                "mock": self.mock,
                "strategy": self.strategy,
                "n_tried_total": st.counters["n_tried"],
                "trials": st.counters["n_tried"] - pending["n_start"],
                "library_size": len(st.library),
                "stop_reason": st.counters["stop_reason"],
            }
        )
        return {"accepted": accepted}

    def _round(self, rnd, *, last):
        st, loop = self.state, self.cfg["loop"]
        if rnd != st.counters["round"] + 1:
            raise ValueError("只能按顺序续跑下一轮")
        pending = st.counters.get("pending")
        if pending is None:
            if self._stop_reason():
                raise ValueError("本研究已达到停止条件")
            empty_optimizations = []
            records = chains.plan_round(
                st,
                loop,
                self.strategy,
                self.clients["gpt"],
                self.prompts,
                self.data.keys(),
                rnd,
                self.mock,
                empty_optimizations=empty_optimizations,
            )
            pending = {
                "round": rnd,
                "records": records,
                "n_start": st.counters["n_tried"],
                "empty_optimizations": empty_optimizations,
            }
            st.counters.pop("in_flight", None)
            st.counters.update(pending=pending, stop_reason=None)
            st.save_progress()
        elif pending["round"] != rnd:
            raise ValueError("未完成的提案与当前轮次不一致")
        records = pending["records"]
        extra = {}
        for record in records:
            panel = self._screen(record)
            if panel is not None:
                extra[record["name"]] = panel
        self._review_batch(records, extra)
        return self._commit_round(pending, extra, last=last)

    def _stop_reason(self):
        st, loop = self.state, self.cfg["loop"]
        if st.accepted_count() >= loop["target_accepted"]:
            return "target_accepted"
        if st.counters["n_tried"] >= loop["max_total_trials"]:
            return "budget_exhausted"
        if st.counters["no_progress"] >= loop["patience"]:
            return "patience"
        return None

    def run_round(self, rnd: int) -> dict:
        with self._writing():
            return self._round(rnd, last=True)

    def run(self, rounds: int):
        if type(rounds) is not int or rounds < 1:
            raise ValueError("轮数必须为正整数")
        with self._writing():
            for i in range(rounds):
                check_unlocked(ROOT, self.run_dir)
                if not self.state.counters.get("pending") and self._stop_reason():
                    break
                rnd = self.state.counters["round"] + 1
                print(f"\n===== 第 {rnd} 轮 · {self.strategy} =====")
                result = self._round(rnd, last=i + 1 == rounds)
                print(
                    f"本轮入库 {result['accepted']}，累计试验 {self.state.counters['n_tried']}"
                )
            stop = self._stop_reason() or "round_limit"
            print(f"{STOP_LABELS[stop]}，结果在 {self.run_dir}")
            self.export_library_report()

    @staticmethod
    def format_metric(value):
        return "-" if value is None else f"{value:.4f}"

    def export_library_report(self):
        export_report(self, STOP_LABELS)


def final_test(cfg: dict, *, strategy="dual", run_dir=None, mock=False):
    directory = run_path(ROOT, run_dir, mock, strategy)
    check_unlocked(ROOT, directory)
    metadata = State._load(directory / "state" / "run.json", {})
    if (
        mock
        or metadata.get("mock")
        or cfg.get("research_only")
        or metadata.get("research_only")
    ):
        raise SystemExit("离线演练、合成数据及研究样例禁止终审")
    if not metadata:
        raise SystemExit("没有已登记的正式因子库，不能终审")
    # 先用训练与验证面板重建，检查身份、完整性和可评价性。此处尚未加载测试集。
    pipeline = Pipeline(
        cfg, strategy=strategy, run_dir=directory, need_llm=False, _existing_only=True
    )
    with pipeline._writing():
        if not pipeline.state.library or pipeline.state.counters.get("pending"):
            raise SystemExit("因子库为空或仍有未完成轮次，不能终审")
        lock = ROOT / "state" / "test_used.lock"
        try:
            with lock.open("x", encoding="utf-8") as handle:
                handle.write("used")
        except FileExistsError:
            raise SystemExit("测试集已使用过一次（state/test_used.lock）。") from None
        pipeline._prepare_data(
            load_panel(cfg, ROOT, include_test=True), include_test=True
        )
        pipeline._rebuild_panels()
        te = cfg["splits"]["test"]
        out = {
            "factors": {},
            "note": "测试集只用于最终评估，不得据此回头调整因子或参数。",
        }
        accepted = []
        for entry in pipeline.state.library:
            panel = pipeline.panels[entry["name"]]
            out["factors"][entry["name"]] = {
                "status": entry["status"],
                "test": pipeline._brief(pipeline.bt.metrics(panel, *te)),
                "valid": pipeline._brief(pipeline.bt.metrics(panel, *pipeline.va)),
            }
            if entry["status"] == "accepted":
                accepted.append(panel)
        out["composite_equal_weight"] = None
        if accepted:
            comp = composite(accepted)
            out["composite_equal_weight"] = {
                key: pipeline._brief(pipeline.bt.metrics(comp, *cfg["splits"][key]))
                for key in ("train", "valid", "test")
            }
        reports = directory / "reports"
        reports.mkdir(exist_ok=True)
        write_json(reports / "final_test_report.json", out)
        print(json.dumps(out["composite_equal_weight"], ensure_ascii=False, indent=2))
        print("已写入终审报告并锁定测试集。")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--mock", action="store_true", help="使用固定的离线模型替身")
    modes.add_argument("--allow-api", action="store_true", help="显式允许正式模型调用")
    modes.add_argument(
        "--final", action="store_true", help="正式库一次性终审，不调用模型"
    )
    ap.add_argument("--strategy", choices=STRATEGIES, default="dual")
    ap.add_argument("--rounds", type=int, default=None)
    ap.add_argument("--config", type=Path, help="覆盖根配置中的指定键")
    ap.add_argument("--run-dir", type=Path, help="独立研究输出目录，相对项目根目录解析")
    args = ap.parse_args()
    try:
        cfg = load_config(args.config)
        if args.final:
            final_test(cfg, strategy=args.strategy, run_dir=args.run_dir)
            return
        rounds = cfg["loop"]["max_rounds"] if args.rounds is None else args.rounds
        if rounds < 1:
            ap.error("轮数必须为正整数")
        Pipeline(
            cfg,
            mock=args.mock,
            strategy=args.strategy,
            run_dir=args.run_dir,
            allow_api=args.allow_api,
        ).run(rounds)
    except (ValueError, FileNotFoundError, RuntimeError) as error:
        ap.error(str(error))


if __name__ == "__main__":
    main()
