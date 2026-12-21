"""Compare original and versioned strategy signals and per-bar backtest results."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parent
DEFAULT_ORIGINAL = ROOT.parent / "okx"
SAMPLE = Path("data/2026-11-16/okx_1H/BTC-USDT-SWAP_1H.csv")
WORKER = """
import sys
import pandas as pd
from strategies.trend_following import generate_signals
from strategies.signal_engine import generate_factor_signals
from backtest.backtest_engine import run_signal_backtest

frame = pd.read_csv(sys.argv[1]).head(int(sys.argv[3])).copy()
if sys.argv[4] == 'ema':
    signals = generate_signals(frame, fast=12, slow=48)
else:
    signals = generate_factor_signals(frame, horizon=6, lookback=720, min_obs=120)
run_signal_backtest(signals).to_pickle(sys.argv[2])
"""


def _run(project: Path, strategy: str, bars: int, output: Path) -> pd.DataFrame:
    nested = project / "okx_quant_v2_refactor"
    research = nested if nested.is_dir() else project
    sample = research / SAMPLE
    if not sample.is_file():
        raise FileNotFoundError(sample)
    subprocess.run(
        [sys.executable, "-B", "-c", WORKER, str(sample), str(output), str(bars), strategy],
        cwd=research, check=True,
    )
    return pd.read_pickle(output)


def _compare(original: pd.DataFrame, versioned: pd.DataFrame, strategy: str) -> dict:
    if list(original.columns) != list(versioned.columns) or len(original) != len(versioned):
        raise AssertionError(f"{strategy}: result shape or columns differ")
    for column in original.columns:
        old, new = original[column], versioned[column]
        if pd.api.types.is_numeric_dtype(old) and pd.api.types.is_numeric_dtype(new):
            if not np.allclose(old.to_numpy(dtype=float), new.to_numpy(dtype=float),
                               rtol=1e-8, atol=1e-8, equal_nan=True):
                raise AssertionError(f"{strategy}: {column} differs")
        elif not old.equals(new):
            raise AssertionError(f"{strategy}: {column} differs")
    fills = original.loc[original["position"].diff().fillna(original["position"]).ne(0)]
    return {
        "strategy": strategy,
        "bars": len(original),
        "fills": len(fills),
        "final_equity": float(original["equity_curve"].iloc[-1]),
        "total_return": float(original["equity_curve"].iloc[-1] - 1),
        "max_drawdown": float((original["equity_curve"] / original["equity_curve"].cummax() - 1).min()),
        "all_columns_equal_within_1e-8": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original", type=Path, help="optional original project directory")
    parser.add_argument("--bars", type=int, default=600)
    args = parser.parse_args(argv)
    if args.bars < 200:
        parser.error("--bars must be at least 200 to cover factor warmup")
    summaries = []
    source = args.original or (DEFAULT_ORIGINAL if DEFAULT_ORIGINAL.is_dir() else None)
    with tempfile.TemporaryDirectory() as temp:
        for strategy in ("ema", "factor"):
            if source is None:
                if args.bars != 600:
                    parser.error("fixture baseline supports exactly 600 bars; pass --original for other sizes")
                fixture = ROOT / "tests" / "fixtures" / f"baseline_{strategy}_600.csv"
                old = pd.read_csv(fixture)
            else:
                old = _run(source, strategy, args.bars, Path(temp) / f"old_{strategy}.pkl")
            new = _run(ROOT, strategy, args.bars, Path(temp) / f"new_{strategy}.pkl")
            summaries.append(_compare(old, new, strategy))
    results = ROOT / "backtest" / "results"
    results.mkdir(parents=True, exist_ok=True)
    report = {"source": str(source.resolve()) if source else "tests/fixtures/baseline_*_600.csv",
              "version": str(ROOT), "results": summaries}
    (results / "equivalence.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
