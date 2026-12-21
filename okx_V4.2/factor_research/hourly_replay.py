"""对小时级实验做独立历史回放；信号收盘后，下一小时开盘模拟成交。"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from pathlib import Path

import pandas as pd

from data.okx_hourly import HOUR_MS
from factors.hourly import cross_sectional_scores
from hourly_paper import FEE_RATE, POSITION_FRACTION, SLIPPAGE_RATE, utc_iso


def replay(source: Path, output: Path, hours: int = 120) -> dict:
    connection = sqlite3.connect(source)
    connection.row_factory = sqlite3.Row
    symbols = [
        row[0]
        for row in connection.execute(
            "SELECT DISTINCT symbol FROM candles ORDER BY symbol"
        )
    ]
    if len(symbols) < 5:
        raise ValueError("回放需要至少五个标的")
    candles = {
        symbol: pd.read_sql_query(
            "SELECT * FROM candles WHERE symbol=? ORDER BY ts_ms",
            connection,
            params=(symbol,),
        )
        for symbol in symbols
    }
    funding = {
        symbol: pd.read_sql_query(
            "SELECT * FROM funding_history WHERE symbol=? ORDER BY ts_ms",
            connection,
            params=(symbol,),
        )
        for symbol in symbols
    }
    connection.close()
    common = sorted(set.intersection(*(set(frame.ts_ms) for frame in candles.values())))
    # 每根信号 K 线需要 720 小时历史，成交发生在下一根 K 线的开盘。
    candidates = common[720:-1]
    if len(candidates) < hours:
        raise ValueError(
            f"历史长度不足：可回放 {len(candidates)} 小时，要求 {hours} 小时"
        )
    selected = candidates[-hours:]
    cash = 10_000.0
    positions = dict.fromkeys(symbols, 0.0)
    fees = 0.0
    funding_total = 0.0
    trades = []
    equity_rows = []
    high_water = cash
    max_drawdown = 0.0
    last_funding_ms = selected[0] + HOUR_MS
    for signal_open_ms in selected:
        signal_end_ms = signal_open_ms + HOUR_MS
        execution_ms = signal_end_ms
        frames = {
            symbol: frame.loc[frame.ts_ms <= signal_open_ms]
            for symbol, frame in candles.items()
        }
        funding_frames = {
            symbol: frame.loc[frame.ts_ms <= signal_end_ms]
            for symbol, frame in funding.items()
        }
        scores = cross_sectional_scores(frames, funding_frames, signal_end_ms)
        opens = {}
        for symbol in symbols:
            next_bar = candles[symbol].loc[candles[symbol].ts_ms == execution_ms]
            if len(next_bar) != 1:
                raise ValueError(f"{symbol} 缺少下一小时开盘价")
            opens[symbol] = float(next_bar.iloc[0]["open"])
            for row in funding[symbol].itertuples():
                if last_funding_ms < row.ts_ms <= execution_ms:
                    payment = -positions[symbol] * opens[symbol] * row.rate
                    cash += payment
                    funding_total += payment
        last_funding_ms = execution_ms
        equity_before = cash + sum(positions[s] * opens[s] for s in symbols)
        if equity_before <= 0:
            raise ValueError("回放权益不为正")
        targets = dict.fromkeys(symbols, 0.0)
        targets[scores.index[0]] = POSITION_FRACTION
        targets[scores.index[-1]] = -POSITION_FRACTION
        for symbol in symbols:
            mid = opens[symbol]
            delta = equity_before * targets[symbol] / mid - positions[symbol]
            if abs(delta * mid) < 10:
                continue
            # 历史 K 线无盘口；按开盘价加固定 1bp 半边价差及滑点。
            fill = (
                mid * (1 + 0.0001 + SLIPPAGE_RATE)
                if delta > 0
                else mid * (1 - 0.0001 - SLIPPAGE_RATE)
            )
            fee = abs(delta * fill) * FEE_RATE
            cash -= delta * fill + fee
            positions[symbol] += delta
            fees += fee
            trades.append(
                {
                    "signal_end": utc_iso(signal_end_ms),
                    "symbol": symbol,
                    "quantity_delta": delta,
                    "fill_price": fill,
                    "fee_usd": fee,
                    "target_weight": targets[symbol],
                }
            )
        equity = cash + sum(positions[s] * opens[s] for s in symbols)
        high_water = max(high_water, equity)
        max_drawdown = max(max_drawdown, 1 - equity / high_water)
        equity_rows.append(
            {
                "time": utc_iso(execution_ms),
                "equity_usd": equity,
                "profit_usd": equity - 10_000,
                "cash_usd": cash,
                "positions_json": json.dumps(positions),
            }
        )
    output.mkdir(parents=True, exist_ok=True)
    for name, rows in (("equity.csv", equity_rows), ("trades.csv", trades)):
        with (output / name).open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    summary = {
        "strategy": "experimental_hourly_five_factor",
        "source": str(source.resolve()),
        "signal_rule": "completed_hour_close_to_next_hour_open",
        "hours": hours,
        "start": equity_rows[0]["time"],
        "end": equity_rows[-1]["time"],
        "initial_equity_usd": 10_000,
        "final_equity_usd": equity_rows[-1]["equity_usd"],
        "profit_usd": equity_rows[-1]["profit_usd"],
        "return_pct": 100 * equity_rows[-1]["profit_usd"] / 10_000,
        "max_drawdown_pct": 100 * max_drawdown,
        "fees_usd": fees,
        "funding_usd": funding_total,
        "paper_fills": len(trades),
        "note": "历史样本内工程验证；未计真实盘口、成交深度和冲击，不能视为未来收益。",
    }
    (output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="纸面行情 SQLite 文件")
    parser.add_argument("output", type=Path)
    parser.add_argument("--hours", type=int, default=120)
    args = parser.parse_args()
    print(
        json.dumps(
            replay(args.source, args.output, args.hours), ensure_ascii=False, indent=2
        )
    )


if __name__ == "__main__":
    main()
