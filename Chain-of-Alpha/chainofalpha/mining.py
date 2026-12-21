"""第 4 节的两条链。只从训练和验证期提案与评分，所有判定均由本地代码作出。"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from pathlib import Path

import pandas as pd

from .artifacts import clean
from .config import Config
from .expressions import canonical, evaluate
from .metrics import score_factor

# 大股票池的计算不能把每次尝试的完整面板都常驻内存。
CACHE_BYTES = 512 * 1024 * 1024
# 例如 D = 1 - 0.8 在二进制浮点中约为 0.19999999999999996。
THRESHOLD_ATOL = 1e-14


def _proposal(reply: dict, *, optimizing: bool) -> dict[str, str]:
    """只接受论文约定的文本字段，不采信模型或回放记录中的评分与状态。"""
    if not isinstance(reply, dict) or not reply:
        raise ValueError("提案必须是 JSON 对象")
    proposal = {}
    for key, limit in (
        ("factor_name", 128),
        ("factor_expression", 1024),
        ("description", 1000),
        ("reason", 1000),
    ):
        value = reply.get(key, "")
        if not isinstance(value, str) or len(value) > limit or not value.isprintable():
            raise ValueError(f"{key} 应为不超过 {limit} 字符的单行字符串")
        if not value.strip() and (key != "reason" or optimizing):
            raise ValueError(f"提案缺少 {key}")
        proposal[key] = value.strip()
    return proposal


def rejection_reasons(metrics: dict, config: Config) -> list[str]:
    """附录 D 为含边界的四条件同时成立。不可定义的统计量不能入池。"""
    reasons = []
    for name, bound, maximize in (
        ("rank_ic", config.min_rank_ic, True),
        ("rank_icir", config.min_rank_icir, True),
        ("turnover", config.max_turnover, False),
        ("diversity", config.min_diversity, True),
    ):
        value = metrics.get(name)
        if value is None or not math.isfinite(value):
            reasons.append(name)
            continue
        outside = value < bound if maximize else value > bound
        if outside and not math.isclose(
            value, bound, abs_tol=THRESHOLD_ATOL, rel_tol=0
        ):
            reasons.append(name)
    return reasons


def select(history: list[dict], config: Config) -> list[dict]:
    """同分时保留更早的提案，按原方向 RankIC 排序。"""
    accepted = [row for row in history if row["accepted"]]
    return sorted(accepted, key=lambda row: -row["metrics"]["rank_ic"])[: config.top_k]


class _Pools:
    def __init__(self, fields, returns, universe, config):
        self.fields = fields
        self.returns = returns
        self.universe = universe
        self.config = config
        self.effective: list[dict] = []
        self.deprecated: list[dict] = []
        self.seen: set[str] = set()
        self.cache: dict[int, pd.DataFrame] = {}
        self.size = 0

    def _signal(self, record):
        return evaluate(record["factor_expression"], self.fields).where(self.universe)

    def _references(self):
        for previous in self.effective:
            signal = self.cache.get(previous["id"])
            yield signal if signal is not None else self._signal(previous)

    def evaluate(self, row):
        try:
            key = canonical(row["factor_expression"])
            if key in self.seen:
                row.update(rejected_by=["duplicate"], error="重复公式")
                return
            self.seen.add(key)
            signal = self._signal(row)
        except ValueError as error:
            row.update(rejected_by=["invalid_expression"], error=str(error))
            return
        metrics = score_factor(
            signal,
            self.returns,
            self._references(),
            top_fraction=self.config.top_fraction,
            diversity_k=self.config.diversity_k,
        )
        rejected = rejection_reasons(metrics, self.config)
        row.update(metrics=clean(metrics), rejected_by=rejected, accepted=not rejected)
        if row["accepted"]:
            size = signal.size * 8
            if self.size + size <= CACHE_BYTES:
                self.cache[row["id"]] = signal
                self.size += size


def _stop(
    row: dict,
    failures: int,
    config: Config,
) -> str | None:
    if row["id"] == config.budget:
        return "budget"
    if config.strategy == "generation":
        return "generation_only"
    if row["step"] == 0 and not row["metrics"]:
        return "invalid_seed"
    if config.strategy == "optimization":
        # 表 2 的优化链消融使用单个根节点，只更新当前分支。
        return None
    if row["step"] >= config.max_steps:
        return "max_steps"
    if failures >= config.patience:
        return "patience"
    return None


def mine(
    fields: dict[str, pd.DataFrame],
    returns: pd.DataFrame,
    config: Config,
    provider: Callable[[dict], dict],
    output: Path | str,
    universe: pd.DataFrame | None = None,
) -> list[dict]:
    """给定分段内已成熟的回报标签；逐条落盘，单次提案（含无效输出）计一个预算。"""
    close = fields["close"]
    if close.index.empty or close.index.max() > pd.Timestamp(config.valid_end):
        raise ValueError("挖掘行情必须非空且不能包含测试日期")
    if not close.index.equals(returns.index) or not close.columns.equals(
        returns.columns
    ):
        raise ValueError("挖掘期标签与行情未对齐")
    if universe is None:
        universe = close.notna()
    pools = _Pools(fields, returns, universe, config)
    history = []
    branch = []
    failures = 0
    seed_number = 0
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with (output / "history.jsonl").open("x", encoding="utf-8") as log:
        for number in range(1, config.budget + 1):
            if not branch:
                seed_number += 1
                failures = 0
            identity = {
                "id": number,
                "stage": "optimization" if branch else "generation",
                "seed_id": branch[0]["id"] if branch else number,
                "step": len(branch),
                "seed_number": seed_number,
            }
            context = {
                **identity,
                "fields": list(fields),
                "history": branch.copy(),
                "effective": pools.effective.copy(),
                "deprecated": pools.deprecated.copy(),
            }
            row = {
                **identity,
                "factor_name": "",
                "factor_expression": "",
                "description": "",
                "reason": "",
                "metrics": {},
                "accepted": False,
                "error": "",
            }
            try:
                proposal = _proposal(provider(context), optimizing=bool(branch))
            except StopIteration:
                raise ValueError(
                    f"回放仅有 {number - 1} 条，未达到预算 {config.budget}，请核对 --budget 和文件"
                ) from None
            except ValueError as error:
                row.update(rejected_by=["invalid_response"], error=str(error))
            else:
                row.update(proposal)
                pools.evaluate(row)

            if row["accepted"]:
                pools.effective.append(row)
                failures = 0
            else:
                pools.deprecated.append(row)
                if branch:
                    failures += 1
            row["stop_reason"] = _stop(row, failures, config)
            history.append(row)
            log.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
            log.flush()
            if row["stop_reason"]:
                branch.clear()
            else:
                branch.append(row)
    return history
