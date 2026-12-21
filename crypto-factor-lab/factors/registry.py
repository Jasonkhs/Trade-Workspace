"""因子注册表：统一接口、方向与必填元数据。

新增因子只需一个装饰器：

```python
@register_factor("my_factor", category="momentum", direction=1, dependencies=("prices",),
                 lookback=20, economic_rationale="...", leakage_risk="...", version="1.0.0")
def my_factor(ctx: FactorContext) -> pd.DataFrame:
    ...
```

``direction`` 是**原始值**的经济方向（+1 越大越看多、-1 越大越看空、0 无先验），
统一乘方向只允许在 preprocess 里做一次，不得根据评估表现事后翻转。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import pandas as pd

#: 必填元数据；缺任一字段直接拒绝注册，避免因子来历不明。
REQUIRED_METADATA: tuple[str, ...] = (
    "dependencies",
    "lookback",
    "economic_rationale",
    "leakage_risk",
    "version",
)

VALID_DIRECTIONS: tuple[int, ...] = (-1, 0, 1)


@dataclass(frozen=True)
class FactorSpec:
    """单个因子的函数与元数据。"""

    name: str
    category: str
    direction: int
    function: Callable[..., pd.DataFrame]
    metadata: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """展开成便于写报告/配置的普通字典。"""

        payload = {
            "name": self.name,
            "category": self.category,
            "direction": self.direction,
        }
        payload.update(dict(self.metadata))
        return payload


#: 注册顺序即 ``compute_factors`` 的输出顺序，保持稳定以利复现。
FACTOR_REGISTRY: dict[str, FactorSpec] = {}


def _validate_metadata(name: str, metadata: Mapping[str, Any]) -> None:
    missing = [key for key in REQUIRED_METADATA if key not in metadata]
    if missing:
        raise ValueError(f"因子 {name!r} 缺少元数据字段 {missing}")
    if not list(metadata["dependencies"]):
        raise ValueError(f"因子 {name!r} 的 dependencies 不能为空")
    if int(metadata["lookback"]) <= 0:
        raise ValueError(f"因子 {name!r} 的 lookback 必须为正")
    for key in ("economic_rationale", "leakage_risk", "version"):
        if not str(metadata[key]).strip():
            raise ValueError(f"因子 {name!r} 的 {key} 不能为空字符串")


def register_factor(
    name: str, category: str, direction: int, **metadata: Any
) -> Callable[[Callable[..., pd.DataFrame]], Callable[..., pd.DataFrame]]:
    """注册因子装饰器；重复注册同一名称会立即报错。"""

    if not str(name).strip():
        raise ValueError("因子名不能为空")
    if not str(category).strip():
        raise ValueError(f"因子 {name!r} 的 category 不能为空")
    if direction not in VALID_DIRECTIONS:
        raise ValueError(
            f"因子 {name!r} 的 direction 必须是 {VALID_DIRECTIONS}，实际 {direction}"
        )
    _validate_metadata(name, metadata)
    if name in FACTOR_REGISTRY:
        raise ValueError(f"因子 {name!r} 已注册，禁止静默覆盖")

    def decorator(function: Callable[..., pd.DataFrame]) -> Callable[..., pd.DataFrame]:
        FACTOR_REGISTRY[name] = FactorSpec(
            name=name,
            category=str(category),
            direction=int(direction),
            function=function,
            metadata=dict(metadata),
        )
        return function

    return decorator


def list_factors() -> list[str]:
    """按注册顺序返回因子名。"""

    return list(FACTOR_REGISTRY)


def get_factor_metadata(name: str) -> dict[str, Any]:
    """返回单个因子的完整元数据（含 direction），供 preprocess/报告读取。"""

    if name not in FACTOR_REGISTRY:
        raise KeyError(f"未注册因子 {name!r}，现有：{list(FACTOR_REGISTRY)}")
    return FACTOR_REGISTRY[name].to_dict()


def factor_metadata_frame() -> pd.DataFrame:
    """全部因子元数据的表格视图（一行一个因子）。"""

    rows = [spec.to_dict() for spec in FACTOR_REGISTRY.values()]
    frame = pd.DataFrame(rows)
    if not frame.empty and "dependencies" in frame.columns:
        frame["dependencies"] = frame["dependencies"].apply(
            lambda value: ",".join(map(str, value))
        )
    return frame
