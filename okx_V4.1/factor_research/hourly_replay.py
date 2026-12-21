"""V4.1 小时多因子归档研究：显式延迟后只在后续小时开盘模拟成交。"""

from __future__ import annotations

import argparse
import csv
from contextlib import closing
import json
import sqlite3
from pathlib import Path

import pandas as pd

from data.okx_hourly import HOUR_MS
from factors.hourly import cross_sectional_scores
from hourly_paper import FEE_RATE, POSITION_FRACTION, SLIPPAGE_RATE, utc_iso


def replay(
    source: Path,
    output: Path,
    hours: int = 120,
    *,
    candle_delay_ms: int = 1000,
    funding_delay_ms: int = 1000,
    execution_latency_ms: int = 1000,
) -> dict:
    if hours <= 0 or min(candle_delay_ms, funding_delay_ms, execution_latency_ms) <= 0:
        raise ValueError("小时数、估算发布延迟和模拟执行延迟必须为正")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("回放结果目录必须为空或不存在")
    with closing(sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("BEGIN")  # all symbols share one read-only SQLite snapshot
        symbols = [
            row[0] for row in connection.execute("SELECT DISTINCT symbol FROM candles ORDER BY symbol")
        ]
        if len(symbols) < 5:
            raise ValueError("回放需要至少五个标的")
        candles = {
            symbol: pd.read_sql_query(
                "SELECT * FROM candles WHERE symbol=? ORDER BY ts_ms", connection, params=(symbol,),
            ) for symbol in symbols
        }
        funding = {
            symbol: pd.read_sql_query(
                "SELECT * FROM funding_history WHERE symbol=? ORDER BY ts_ms", connection, params=(symbol,),
            ) for symbol in symbols
        }
    for frame in (*candles.values(), *funding.values()):
        if frame.ts_ms.duplicated().any():
            raise ValueError("源记录时间重复，不能静默去重")
    lag_hours = (candle_delay_ms + execution_latency_ms + HOUR_MS - 1) // HOUR_MS
    by_open = {symbol: frame.set_index("ts_ms") for symbol, frame in candles.items()}
    common = sorted(set.intersection(*(set(frame.ts_ms) for frame in candles.values())))
    # 区间边界的第一笔开盘早于信号可得，不能成交。只取后续整点开盘。
    if any(b - a != HOUR_MS for a, b in zip(common, common[1:])):
        raise ValueError("共同小时样本存在缺口；不压缩时间或向前填充成交价")
    candidates = common[720:-(1 + lag_hours)]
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
    last_funding_ms = selected[0] + HOUR_MS * (1 + lag_hours)
    for signal_open_ms in selected:
        signal_end_ms = signal_open_ms + HOUR_MS
        decision_ms = signal_end_ms + candle_delay_ms
        arrival_ms = decision_ms + execution_latency_ms
        execution_ms = signal_end_ms + lag_hours * HOUR_MS
        assert execution_ms >= arrival_ms > decision_ms > signal_end_ms
        frames = {
            symbol: frame.loc[frame.ts_ms <= signal_open_ms]
            for symbol, frame in candles.items()
        }
        funding_frames = {
            symbol: frame.loc[frame.ts_ms + funding_delay_ms <= decision_ms]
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
                # Coincident funding is booked against the old position before the
                # new fill; a prior completed trade close is only a mark proxy.
                if positions[symbol] and last_funding_ms < row.ts_ms <= execution_ms:
                    prior_open = int(row.ts_ms) // HOUR_MS * HOUR_MS - HOUR_MS
                    if prior_open not in by_open[symbol].index:
                        raise ValueError(f"{symbol} 缺少资金费结算前的已完成价格代理")
                    mark_proxy = float(by_open[symbol].loc[prior_open, "close"])
                    payment = -positions[symbol] * mark_proxy * row.rate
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
                    "decision_at": utc_iso(decision_ms),
                    "order_arrival_at": utc_iso(arrival_ms),
                    "simulated_fill_at": utc_iso(execution_ms),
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
    trade_fields = [
        "signal_end", "decision_at", "order_arrival_at", "simulated_fill_at",
        "symbol", "quantity_delta", "fill_price", "fee_usd", "target_weight",
    ]
    for name, rows, fields in (("equity.csv", equity_rows, list(equity_rows[0])),
                               ("trades.csv", trades, trade_fields)):
        with (output / name).open("x", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
    summary = {
        "strategy": "experimental_hourly_five_factor",
        "source": str(source.resolve()),
        "signal_rule": "first_hour_open_at_or_after_modeled_arrival",
        "availability_basis": "estimated",
        "candle_delay_ms": candle_delay_ms,
        "funding_delay_ms": funding_delay_ms,
        "execution_latency_ms": execution_latency_ms,
        "funding_mark_basis": "previous_completed_trade_close_proxy",
        "funding_at_fill_priority": "settle_old_position_then_fill",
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
        "note": "归档可得性与资金费计价均为估算；无真实历史盘口、成交深度和冲击，也未证明资金费历史覆盖完整，不能视为实盘复现或未来收益。",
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
    parser.add_argument("--candle-delay-ms", type=int, default=1000)
    parser.add_argument("--funding-delay-ms", type=int, default=1000)
    parser.add_argument("--execution-latency-ms", type=int, default=1000)
    args = parser.parse_args()
    print(
        json.dumps(
            replay(
                args.source, args.output, args.hours,
                candle_delay_ms=args.candle_delay_ms,
                funding_delay_ms=args.funding_delay_ms,
                execution_latency_ms=args.execution_latency_ms,
            ), ensure_ascii=False, indent=2
        )
    )


if __name__ == "__main__":
    main()
