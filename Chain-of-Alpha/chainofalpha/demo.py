"""可复现的合成日线。故意构造有持续性的趋势，以验证阈值和建模路径。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from .config import Config


def make_demo(path: Path | str) -> Config:
    days = pd.bdate_range("2020-01-01", "2021-06-30")
    count = 48
    generator = np.random.default_rng(20261218)
    previous = generator.uniform(15, 85, count)
    state = generator.normal(size=count)
    benchmark = 1000.0
    rows = []
    for day in days:
        common = generator.normal(0, 0.002)
        state = 0.965 * state + 0.25 * generator.normal(size=count)
        opening = previous * np.exp(generator.normal(0, 0.002, count))
        closing = opening * np.exp(
            common + state * 0.0035 + generator.normal(0, 0.006, count)
        )
        high = np.maximum(opening, closing) * (
            1 + generator.uniform(0.001, 0.012, count)
        )
        low = np.minimum(opening, closing) * (
            1 - generator.uniform(0.001, 0.012, count)
        )
        volume = generator.integers(100_000, 2_000_000, size=count)
        vwap = (opening + closing + high + low) / 4
        benchmark *= 1 + np.mean(closing / previous - 1)
        for index in range(count):
            rows.append(
                (
                    day,
                    f"SIM{index + 1:03d}",
                    opening[index],
                    high[index],
                    low[index],
                    closing[index],
                    volume[index],
                    volume[index] * vwap[index],
                    vwap[index],
                    benchmark,
                )
            )
        previous = closing
    pd.DataFrame(
        rows,
        columns=[
            "date",
            "symbol",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "amount",
            "vwap",
            "benchmark_close",
        ],
    ).to_csv(path, index=False)
    return Config(
        train_start="2020-01-01",
        train_end="2020-12-31",
        valid_end="2021-03-31",
        test_end="2021-06-30",
        budget=24,
        top_k=8,
        max_steps=3,
        patience=2,
        rounds=160,
        early_stopping=30,
    )
