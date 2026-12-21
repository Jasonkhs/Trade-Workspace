"""运行配置。日期、模型和候选预算是实验定义，拒绝静默忽略拼写错误。"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, fields
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class Config:
    """默认日期和数值取自第 5 节及附录 D。联网推理和三次重复在论文配置中启用。"""

    train_start: str = "2010-01-01"
    train_end: str = "2019-12-31"
    valid_end: str = "2021-12-31"
    test_end: str = "2025-06-30"
    horizon: int = 10

    budget: int = 1000
    top_k: int = 100
    max_steps: int = 5
    patience: int = 3
    diversity_k: int = 1
    min_rank_ic: float = 0.015
    min_rank_icir: float = 0.2
    max_turnover: float = 1.5
    min_diversity: float = 0.2

    top_fraction: float = 0.1
    open_cost: float = 0.0003
    close_cost: float = 0.001
    execution_lag: int = 0
    annual_days: int = 252

    seed: int = 42
    rounds: int = 2000
    early_stopping: int = 200
    runs: int = 1
    strategy: str = "dual"
    provider: str = "offline"
    model: str = "gpt-4o-2024-11-20"
    temperature: float = 1.0

    def __post_init__(self):
        dates = [self.train_start, self.train_end, self.valid_end, self.test_end]
        for value in dates:
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            except (ValueError, TypeError):
                raise ValueError("日期必须采用 YYYY-MM-DD 格式并且真实存在") from None
        if not self.train_start < self.train_end < self.valid_end < self.test_end:
            raise ValueError("要求 train_start < train_end < valid_end < test_end")

        for name in (
            "horizon",
            "budget",
            "top_k",
            "patience",
            "diversity_k",
            "annual_days",
            "rounds",
            "early_stopping",
            "runs",
            "max_steps",
            "seed",
            "execution_lag",
        ):
            value = getattr(self, name)
            minimum = 0 if name in ("max_steps", "seed", "execution_lag") else 1
            if type(value) is not int or value < minimum:
                raise ValueError(f"{name} 必须是 ≥ {minimum} 的整数")
        if self.execution_lag not in (0, 1):
            raise ValueError("execution_lag 只支持 0 或 1 个交易日")
        if self.seed + self.runs > 2**31:
            raise ValueError("随机种子加重复次数超出有符号 32 位整数范围")

        for name in (
            "min_rank_ic",
            "min_rank_icir",
            "max_turnover",
            "min_diversity",
            "top_fraction",
            "open_cost",
            "close_cost",
            "temperature",
        ):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{name} 必须是有限实数")
        if not 0 < self.top_fraction <= 1:
            raise ValueError("top_fraction 应在 (0, 1] 范围内")
        if not -1 <= self.min_rank_ic <= 1 or not 0 <= self.min_diversity <= 1:
            raise ValueError("min_rank_ic 应在 [-1, 1]，min_diversity 应在 [0, 1]")
        if not 0 <= self.max_turnover <= 2 or not 0 <= self.temperature <= 2:
            raise ValueError("max_turnover 与 temperature 应在 [0, 2] 范围内")
        if not 0 <= self.open_cost < 1 or not 0 <= self.close_cost < 1:
            raise ValueError("费用用小数表示，必须非负并小于 1")
        if self.strategy not in ("dual", "generation", "optimization"):
            raise ValueError("strategy 应为 dual、generation 或 optimization")
        if self.provider not in ("offline", "openai", "replay"):
            raise ValueError("provider 应为 offline、openai 或 replay")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("model 必须是非空字符串")


def load_config(path: Path | str) -> Config:
    values = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(values, dict) or not values:
        raise ValueError("配置应为 JSON 对象")
    unknown = set(values) - {field.name for field in fields(Config)}
    if unknown:
        raise ValueError(f"无法识别的配置项：{', '.join(sorted(unknown))}")
    return Config(**values)
