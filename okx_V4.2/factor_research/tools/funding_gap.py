"""资金费率非 8h 事件缺口审计（不重跑回测）。

回答两个问题：
1. 实际删除了多少个非 8h 结算事件、涉及哪些合约与时段；
2. 这些缺失事件是否影响样本持仓的资金费现金流（用已保存 positions 估算缺口金额，
   而不是把缺失当成 0 费率）。

口径：engine 的 ``funding_pnl = -Σ units·price·rate``（正费率多头支付）。
缺失事件用其所在 bar 的 close 作价格近似，仅用于量级估计，不进入账本。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd
import yaml

from data.archive import read_funding_zip
from data.ingest import _month_range


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="资金费率非 8h 缺口审计")
    parser.add_argument("--config", default="configs/real_binance.yaml")
    args = parser.parse_args(argv)

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    bcfg = cfg["data"]["binance"]
    out_dir = Path(cfg["paths"]["reports_dir"])
    raw = Path(bcfg["raw_dir"]) / "um" / "fundingRate"
    months = _month_range(bcfg["warmup_start"], bcfg["data_end"])

    rows = []
    for symbol_dir in sorted(raw.iterdir()):
        if not symbol_dir.is_dir():
            continue
        symbol = symbol_dir.name
        frames = []
        for month in months:
            path = symbol_dir / f"{symbol}-fundingRate-{month}.zip"
            if not path.is_file():
                continue
            frame = read_funding_zip(path)
            if not frame.empty:
                frames.append(frame)
        if not frames:
            continue
        events = pd.concat(frames, ignore_index=True).drop_duplicates(
            "calc_time", keep="last"
        )
        interval = pd.to_numeric(events["funding_interval_hours"], errors="coerce")
        dropped = events.loc[~interval.eq(8)].copy()
        if dropped.empty:
            continue
        rows.append(
            {
                "symbol": symbol,
                "n_events_total": len(events),
                "n_dropped": len(dropped),
                "dropped_share": float(len(dropped) / len(events)),
                "first_dropped": str(dropped["calc_time"].min()),
                "last_dropped": str(dropped["calc_time"].max()),
                "intervals": sorted(
                    {
                        float(v)
                        for v in pd.to_numeric(
                            dropped["funding_interval_hours"]
                        ).unique()
                    }
                ),
                "sum_rate_dropped": float(dropped["last_funding_rate"].sum()),
            }
        )

    gaps = pd.DataFrame(rows).sort_values("n_dropped", ascending=False)
    out_dir.mkdir(parents=True, exist_ok=True)
    gaps.to_csv(out_dir / "funding_interval_gaps.csv", index=False)

    # 用已保存的 positions 估计缺口现金流
    positions_path = out_dir / "data" / "backtest__optimized__equal__positions.csv"
    impact = {}
    if positions_path.is_file():
        positions = pd.read_csv(
            positions_path, index_col=0, parse_dates=True
        ).sort_index()
        # 逐 symbol 用磁盘缓存的月档 K 线取事件所在 bar 的 close 近似
        from data.archive import read_klines_zip

        klines = Path(bcfg["raw_dir"]) / "um" / "klines"
        estimates = []
        for symbol in gaps["symbol"]:
            symbol_klines = sorted(klines.glob(f"{symbol}/{symbol}-1d-*.zip"))
            if not symbol_klines:
                continue
            frames = [read_klines_zip(path) for path in symbol_klines]
            bars = pd.concat(frames, ignore_index=True).drop_duplicates(
                "open_time", keep="last"
            )
            bars["date"] = bars["open_time"].dt.floor("D") + pd.Timedelta(days=1)
            close = bars.set_index("date")["close"].astype(float)
            events = []
            for month in months:
                path = raw / symbol / f"{symbol}-fundingRate-{month}.zip"
                if path.is_file():
                    events.append(read_funding_zip(path))
            if not events:
                continue
            ev = pd.concat(events, ignore_index=True)
            ev = ev.loc[
                ~pd.to_numeric(ev["funding_interval_hours"], errors="coerce").eq(8)
            ]
            if ev.empty:
                continue
            label = ev["calc_time"].dt.floor("D") + pd.Timedelta(days=1)
            ev = ev.assign(label=label).sort_values("label")
            if symbol not in positions.columns:
                continue
            units = positions[symbol].reindex(ev["label"].values).to_numpy(dtype=float)
            price = close.reindex(ev["label"].values).to_numpy(dtype=float)
            rate = ev["last_funding_rate"].to_numpy(dtype=float)
            valid = np.isfinite(units) & np.isfinite(price) & np.isfinite(rate)
            missing_pnl = float(-np.nansum(units[valid] * price[valid] * rate[valid]))
            estimates.append(
                {
                    "symbol": symbol,
                    "n_dropped_matched": int(valid.sum()),
                    "missing_funding_pnl_usd": missing_pnl,
                    "last_dropped": str(ev["calc_time"].max()),
                }
            )
        if estimates:
            est = pd.DataFrame(estimates).sort_values(
                "missing_funding_pnl_usd", key=lambda s: s.abs(), ascending=False
            )
            est.to_csv(out_dir / "funding_gap_impact.csv", index=False)
            impact = {
                "symbols": est["symbol"].tolist(),
                "missing_funding_pnl_usd_total": float(
                    est["missing_funding_pnl_usd"].sum()
                ),
                "n_dropped_matched": int(est["n_dropped_matched"].sum()),
            }

    payload = {
        "n_symbols_affected": len(gaps),
        "n_events_dropped": int(gaps["n_dropped"].sum()) if len(gaps) else 0,
        "symbols": gaps.to_dict("records") if len(gaps) else [],
        "impact": impact,
        "note": (
            "缺失事件不等于 0 费率：账本里这些时段没有资金费现金流，"
            "缺口金额为按持仓与收盘价的量级估计，不进入账本"
        ),
    }
    (out_dir / "funding_gap.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {k: v for k, v in payload.items() if k != "symbols"},
            ensure_ascii=False,
            indent=2,
        )
    )
    if len(gaps):
        print(gaps.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
