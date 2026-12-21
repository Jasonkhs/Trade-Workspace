"""按冻结划分切分已保存的净值曲线：train 2023 / validation 2024 / OOS 2025。

口径（与 ``backtest.metrics.segment_performance`` 一致）：
- ``r(T) = nav(T)/nav(T-1)-1`` 属于 bar ``T-1`` 的持有区间；
- 段用 **bar 日期区间** 表示，取 ``r.index > bar_start`` 且 ``r.index <= bar_end+1天``；
- 2025 OOS = 2025-01-02..2026-01-01 共 **365** 个日收益；2024 = **366**。

不重跑回测，直接读 ledger；BTC 用同一收益日区间，成本口径注明为买入持有（无交易成本）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd
import yaml

from backtest.metrics import segment_performance


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="分段业绩（冻结划分）")
    parser.add_argument("--config", default="configs/real_binance_v2.yaml")
    parser.add_argument("--ledger", default=None)
    args = parser.parse_args(argv)

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    out_dir = Path(cfg["paths"]["reports_dir"])
    ledger_path = Path(
        args.ledger or out_dir / "data" / "backtest__optimized__equal__ledger.csv"
    )
    ledger = pd.read_csv(ledger_path, index_col=0, parse_dates=True).sort_index()
    nav = ledger["nav"].astype(float)

    segments = {
        "train_2023": (str(nav.index.min().date()), "2023-12-31"),
        "validation_2024": ("2024-01-01", "2024-12-31"),
        "oos_2025": ("2025-01-01", "2025-12-31"),
    }
    strategy = segment_performance(nav, segments)
    strategy.index = pd.MultiIndex.from_product(
        [strategy.index, ["strategy_equal"]], names=["segment", "series"]
    )

    # BTC 同期：同一收益日区间；buy&hold 无交易成本（仅作市场对照）
    from data.archive import BinanceVisionArchive
    from data.ingest import build_bundle, load_cohort

    bcfg = cfg["data"]["binance"]
    archive = BinanceVisionArchive(bcfg["raw_dir"], min_interval=0.01)
    cohort = load_cohort(bcfg["cohort_path"])
    bundle, _ = build_bundle(
        archive,
        cohort,
        start=bcfg["warmup_start"],
        end=bcfg["data_end"],
        execution_delay_days=int(cfg["labels"]["execution_delay_days"]),
    )
    btc = (
        bundle.prices.loc[bundle.prices["symbol"] == "BTCUSDT"]
        .set_index("date")["close"]
        .astype(float)
        .sort_index()
    )
    btc_nav = btc / float(btc.iloc[0])
    benchmark = segment_performance(btc_nav, segments)
    benchmark.index = pd.MultiIndex.from_product(
        [benchmark.index, ["btc_buy_hold"]], names=["segment", "series"]
    )

    table = pd.concat([strategy, benchmark]).round(6)
    out_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(out_dir / "segment_performance.csv")
    (out_dir / "segment_performance.json").write_text(
        json.dumps(
            {
                "ledger": str(ledger_path),
                "segments_bar_range": {k: list(v) for k, v in segments.items()},
                "note": (
                    "段内收益按 bar 所属区间切片并保留段前锚点；"
                    "sharpe=mean(daily)/std(daily)*sqrt(365)，annualized_return 另列；"
                    "BTC 为同期 buy&hold，无交易成本"
                ),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(table.to_string())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
