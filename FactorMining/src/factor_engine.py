"""因子计算、清洗、标准化与截断一致性检查。"""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .expressions import evaluate
from .sandbox import load_compute, time_limit


@dataclass(frozen=True)
class Formula:
    """双链只传这个对象，只有经典模式接受沙箱源代码字符串。"""

    expression: str


class FactorEngine:
    def __init__(self, data: dict, universe: pd.DataFrame, cfg: dict):
        self.data, self.universe, self.cfg = data, universe, cfg
        self.timeout = cfg["loop"]["exec_timeout_sec"]
        self.q = cfg["backtest"]["winsor_q"]

    def compute_raw(
        self, code: str | Formula, window: int, data: dict = None
    ) -> pd.DataFrame:
        d = self.data if data is None else data
        with time_limit(self.timeout):
            if isinstance(code, Formula):
                return evaluate(code.expression, d, window)
            fn = load_compute(code)
            out = fn({k: v.copy() for k, v in d.items()}, window)
        if not isinstance(out, pd.DataFrame):
            raise TypeError("compute 必须返回 DataFrame")
        close = d["close"]
        return out.reindex(index=close.index, columns=close.columns).astype(float)

    def process(self, raw: pd.DataFrame) -> pd.DataFrame:
        f = raw.replace([np.inf, -np.inf], np.nan).where(self.universe)
        lo, hi = f.quantile(self.q, axis=1), f.quantile(1 - self.q, axis=1)
        f = f.clip(lower=lo, upper=hi, axis=0)
        mu, sd = f.mean(axis=1), f.std(axis=1).replace(0, np.nan)
        return f.sub(mu, axis=0).div(sd, axis=0)

    def build(self, code: str | Formula, window: int, sign: int) -> pd.DataFrame:
        return self.process(self.compute_raw(code, window)) * sign

    def coverage(self, f: pd.DataFrame) -> float:
        denom = float(self.universe.values.sum())
        return float(f.notna().values.sum() / denom) if denom else 0.0

    def lookahead_check(
        self, code: str | Formula, window: int, cut_frac: float = 0.7
    ) -> dict:
        """截断一致性：只给模型 cut 之前的数据，cut 之前的因子值必须与用全量数据算出的完全一致。
        若因子用了未来数据（如 shift(-1)），两者必然不一致。"""
        idx = self.data["close"].index
        cut = idx[int(len(idx) * cut_frac)]
        full = self.compute_raw(code, window).loc[:cut]
        part = self.compute_raw(
            code, window, {k: v.loc[:cut] for k, v in self.data.items()}
        )
        part = part.reindex(index=full.index, columns=full.columns)
        nan_cells = int((full.isna() != part.isna()).values.sum())
        nan_mismatch = nan_cells / max(full.size, 1)
        both = full.notna() & part.notna()
        diff = (full - part).abs().where(both).values
        scale = (
            max(float(np.nanmax(np.abs(full.where(both).values))), 1e-12)
            if both.values.any()
            else 1.0
        )
        max_rel = float(np.nanmax(diff) / scale) if both.values.any() else 0.0
        # 零容忍：合法因子在截断数据上的 NaN 形态必须与全量数据完全一致；
        # shift(-1) 这类泄漏只会在截断点附近产生极少量差异，任何容忍比例都会漏检
        ok = nan_cells == 0 and max_rel < 1e-6
        return {
            "passed": bool(ok),
            "nan_mismatch_cells": nan_cells,
            "nan_mismatch_ratio": nan_mismatch,
            "max_rel_diff": max_rel,
        }
