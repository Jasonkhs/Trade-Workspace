"""因子层公共接口。

固定导出（契约见 ``.agentdocs/architecture.md``）：

- ``register_factor(name, category, direction, **metadata)``：装饰器注册因子。
- ``compute_factors(loader, dates, config) -> dict[str, pd.DataFrame]``：
  ``index=dates``、``columns=symbols`` 的宽表；币池外与数据不足处保留 NaN。
- ``get_factor_metadata`` / ``list_factors`` / ``factor_metadata_frame``：读取元数据。

注意：因子只使用标签 T 收盘及之前已发布的信息；执行价格由下游用 ``open[T+1]``
处理，不得把 ``close[T]`` 当作可无延迟成交的价格。
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import pandas as pd

from data.pit import PITDataLoader, normalize_dates

from . import library  # noqa: F401  导入即注册八个内置因子
from .context import FactorContext, build_context, factor_params
from .registry import (
    FACTOR_REGISTRY,
    FactorSpec,
    factor_metadata_frame,
    get_factor_metadata,
    list_factors,
    register_factor,
)

__all__ = [
    "FACTOR_REGISTRY",
    "FactorContext",
    "FactorSpec",
    "build_context",
    "compute_factors",
    "disabled_factors",
    "factor_metadata_frame",
    "factor_params",
    "get_factor_metadata",
    "list_factors",
    "register_factor",
]


def disabled_factors(config: dict | None) -> list[str]:
    """``config['factors']['disabled']``：数据源不支持的因子必须显式停用，不造代理值。"""

    section = (config or {}).get("factors", {}) or {}
    raw = section.get("disabled", []) or []
    return [str(name) for name in raw]


def _finalize(
    name: str,
    raw: pd.DataFrame,
    ctx: FactorContext,
    config: dict | None,
) -> pd.DataFrame:
    """裁剪到目标标签、按币池掩码，并保证列/索引与契约一致。"""

    if not isinstance(raw, pd.DataFrame):
        raise TypeError(f"因子 {name!r} 必须返回 DataFrame，实际 {type(raw).__name__}")

    frame = raw.reindex(index=ctx.dates, columns=ctx.symbols).astype("float64")
    frame = frame.replace([np.inf, -np.inf], np.nan)
    if bool((config or {}).get("factors", {}).get("mask_to_universe", True)):
        mask = (
            ctx.universe.reindex(index=frame.index, columns=frame.columns)
            .fillna(False)
            .astype(bool)
        )
        frame = frame.where(mask)
    return frame


def compute_factors(
    loader: PITDataLoader, dates: Iterable, config: dict | None
) -> dict[str, pd.DataFrame]:
    """按注册表顺序计算全部因子，返回 ``{因子名: 宽表}``。

    ``config['factors']['disabled']`` 中的因子会被跳过（缺数据源时显式停用，
    而不是用代理变量补值）；跳过的名单记录在 ``compute_factors.last_disabled``。
    """

    date_index = normalize_dates(dates)
    if date_index.empty:
        raise ValueError("compute_factors 需要至少一个决策标签日")

    disabled = set(disabled_factors(config))
    unknown = sorted(disabled - set(FACTOR_REGISTRY))
    if unknown:
        raise KeyError(f"factors.disabled 含未注册因子：{unknown}")

    context = build_context(loader, date_index, config)
    results: dict[str, pd.DataFrame] = {}
    for name, spec in FACTOR_REGISTRY.items():
        if name in disabled:
            continue
        results[name] = _finalize(name, spec.function(context), context, config)
    compute_factors.last_disabled = sorted(disabled)
    return results


compute_factors.last_disabled = []  # type: ignore[attr-defined]
