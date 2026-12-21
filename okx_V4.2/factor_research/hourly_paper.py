"""公开 OKX 行情驱动的小时级多因子纸面交易；不读取凭据、不发送订单。"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import math
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import yaml

from data.okx_hourly import HOUR_MS, OkxHourlyFeed
from factors.hourly import cross_sectional_scores
from offline_guard import install as install_offline_guard

ROOT = Path(__file__).resolve().parent
DEFAULT_RUNS = ROOT / "reports" / "hourly_paper"
FEE_RATE = 0.0005
SLIPPAGE_RATE = 0.0005
POSITION_FRACTION = 0.10
CHECKPOINT_HOURS = 12
CANDLE_COLUMNS = "symbol,ts_ms,open,high,low,close,volume_usd"
FUNDING_COLUMNS = "symbol,ts_ms,rate"


def utc_iso(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, UTC).isoformat(
        timespec="seconds"
    )


def write_json_atomic(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def settings() -> tuple[list[str], float]:
    path = ROOT.parent / "config" / "paper" / "settings.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    symbols = config["universe"]["instruments"]
    initial_equity = float(config["account"]["demo_initial_equity"])
    if (
        len(symbols) < 5
        or len(set(symbols)) != len(symbols)
        or any(not symbol.endswith("-USDT-SWAP") for symbol in symbols)
        or config["universe"]["bar"] != "1H"
        or not math.isfinite(initial_equity)
        or initial_equity <= 0
    ):
        raise ValueError("纸面账户配置必须为至少五个不同的 1H USDT 永续及正初始权益")
    return symbols, initial_equity


class PaperRun:
    def __init__(self, run_dir: Path, symbols: list[str], initial_equity: float):
        self.run_dir = run_dir.resolve()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.database = sqlite3.connect(self.run_dir / "paper.sqlite3")
        self.database.row_factory = sqlite3.Row
        self.database.execute("PRAGMA journal_mode=WAL")
        self.database.executescript(
            """
            CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS candles (
                symbol TEXT NOT NULL, ts_ms INTEGER NOT NULL, open REAL NOT NULL,
                high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
                volume_usd REAL NOT NULL, PRIMARY KEY(symbol, ts_ms));
            CREATE TABLE IF NOT EXISTS funding_history (
                symbol TEXT NOT NULL, ts_ms INTEGER NOT NULL, rate REAL NOT NULL,
                PRIMARY KEY(symbol, ts_ms));
            CREATE TABLE IF NOT EXISTS quotes (
                observed_ms INTEGER NOT NULL, symbol TEXT NOT NULL, quote_ms INTEGER NOT NULL,
                bid REAL NOT NULL, ask REAL NOT NULL, last REAL NOT NULL,
                PRIMARY KEY(observed_ms, symbol));
            CREATE TABLE IF NOT EXISTS signals (
                signal_end_ms INTEGER NOT NULL, symbol TEXT NOT NULL,
                score REAL NOT NULL, factors_json TEXT NOT NULL,
                target_weight REAL NOT NULL, PRIMARY KEY(signal_end_ms, symbol));
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, observed_ms INTEGER NOT NULL,
                event_ms INTEGER NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL,
                quantity_delta REAL NOT NULL, price REAL NOT NULL,
                fee_usd REAL NOT NULL, funding_usd REAL NOT NULL,
                cash_delta_usd REAL NOT NULL, signal_end_ms INTEGER);
            CREATE TABLE IF NOT EXISTS snapshots (
                observed_ms INTEGER PRIMARY KEY, cash_usd REAL NOT NULL,
                equity_usd REAL NOT NULL, pnl_usd REAL NOT NULL,
                gross_notional_usd REAL NOT NULL, fees_usd REAL NOT NULL,
                funding_usd REAL NOT NULL, positions_json TEXT NOT NULL,
                marks_json TEXT NOT NULL, last_signal_end_ms INTEGER);
            CREATE TABLE IF NOT EXISTS errors (
                id INTEGER PRIMARY KEY AUTOINCREMENT, observed_ms INTEGER NOT NULL,
                message TEXT NOT NULL);
            """
        )
        existing = self.database.execute(
            "SELECT payload FROM state WHERE id=1"
        ).fetchone()
        if existing is None:
            now_ms = int(time.time() * 1000)
            self.state = {
                "started_ms": now_ms,
                "initial_equity": initial_equity,
                "symbols": symbols,
                "cash": initial_equity,
                "positions": {symbol: 0.0 for symbol in symbols},
                "last_signal_end_ms": 0,
                "last_funding_ms": {symbol: now_ms for symbol in symbols},
                "fees_usd": 0.0,
                "funding_usd": 0.0,
                "checkpoint_12h": None,
            }
            with self.database:
                self._save_state()
        else:
            self.state = json.loads(existing["payload"])
            if (
                symbols != self.state["symbols"]
                or initial_equity != self.state["initial_equity"]
            ):
                raise ValueError("恢复运行时的标的或初始权益与原记录不一致")

    def _save_state(self) -> None:
        self.database.execute(
            "INSERT OR REPLACE INTO state(id,payload) VALUES(1,?)",
            (json.dumps(self.state, ensure_ascii=False, sort_keys=True),),
        )

    def store_market(self, candles: list[dict], funding: list[dict]) -> None:
        with self.database:
            self.database.executemany(
                "INSERT OR REPLACE INTO candles VALUES(?,?,?,?,?,?,?)",
                [
                    tuple(row[name] for name in CANDLE_COLUMNS.split(","))
                    for row in candles
                ],
            )
            self.database.executemany(
                "INSERT OR REPLACE INTO funding_history VALUES(?,?,?)",
                [
                    tuple(row[name] for name in FUNDING_COLUMNS.split(","))
                    for row in funding
                ],
            )

    def _market_frames(self, signal_end_ms: int) -> tuple[dict, dict]:
        candles_by_symbol = {}
        funding_by_symbol = {}
        for symbol in self.state["symbols"]:
            candles = self.database.execute(
                "SELECT * FROM candles WHERE symbol=? AND ts_ms+?<=? ORDER BY ts_ms DESC LIMIT 721",
                (symbol, HOUR_MS, signal_end_ms),
            ).fetchall()
            candles_by_symbol[symbol] = pd.DataFrame(
                [dict(row) for row in reversed(candles)],
                columns=CANDLE_COLUMNS.split(","),
            )
            funding = self.database.execute(
                "SELECT * FROM funding_history WHERE symbol=? AND ts_ms>? AND ts_ms<=? ORDER BY ts_ms",
                (symbol, signal_end_ms - 7 * 24 * HOUR_MS, signal_end_ms),
            ).fetchall()
            funding_by_symbol[symbol] = pd.DataFrame(
                [dict(row) for row in funding], columns=FUNDING_COLUMNS.split(",")
            )
        return candles_by_symbol, funding_by_symbol

    def _common_signal_end(self) -> int:
        ends = []
        for symbol in self.state["symbols"]:
            row = self.database.execute(
                "SELECT MAX(ts_ms) AS latest FROM candles WHERE symbol=?", (symbol,)
            ).fetchone()
            if row["latest"] is None:
                raise ValueError(f"{symbol} 尚无已确认小时 K 线")
            ends.append(int(row["latest"]) + HOUR_MS)
        if len(set(ends)) != 1:
            raise ValueError("标的最新已确认 K 线未对齐，暂不生成信号")
        return ends[0]

    def _equity(self, quotes: dict[str, dict]) -> tuple[float, float]:
        marks = {
            symbol: (quote["bid"] + quote["ask"]) / 2
            for symbol, quote in quotes.items()
        }
        equity = self.state["cash"] + sum(
            self.state["positions"][symbol] * marks[symbol]
            for symbol in self.state["symbols"]
        )
        gross = sum(
            abs(self.state["positions"][symbol] * marks[symbol])
            for symbol in self.state["symbols"]
        )
        return float(equity), float(gross)

    def _apply_funding(self, now_ms: int, quotes: dict[str, dict]) -> None:
        for symbol in self.state["symbols"]:
            latest_applied = self.state["last_funding_ms"][symbol]
            rows = self.database.execute(
                "SELECT ts_ms,rate FROM funding_history WHERE symbol=? AND ts_ms>? AND ts_ms<=? ORDER BY ts_ms",
                (symbol, latest_applied, now_ms),
            ).fetchall()
            for row in rows:
                quantity = self.state["positions"][symbol]
                mark = (quotes[symbol]["bid"] + quotes[symbol]["ask"]) / 2
                # 结算价用首次观察该事件时的中间价近似，偏差写入明细供审计。
                funding_usd = -quantity * mark * float(row["rate"])
                self.state["cash"] += funding_usd
                self.state["funding_usd"] += funding_usd
                self.database.execute(
                    "INSERT INTO events(observed_ms,event_ms,kind,symbol,quantity_delta,price,fee_usd,funding_usd,cash_delta_usd,signal_end_ms) "
                    "VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                    (
                        now_ms,
                        row["ts_ms"],
                        "funding",
                        symbol,
                        0.0,
                        mark,
                        0.0,
                        funding_usd,
                        funding_usd,
                    ),
                )
                self.state["last_funding_ms"][symbol] = row["ts_ms"]

    def _trade(
        self,
        now_ms: int,
        signal_end_ms: int,
        symbol: str,
        target_weight: float,
        equity: float,
        quote: dict,
    ) -> None:
        mid = (quote["bid"] + quote["ask"]) / 2
        target_quantity = equity * target_weight / mid
        delta = target_quantity - self.state["positions"][symbol]
        if abs(delta * mid) < 10.0:
            return
        fill = (
            quote["ask"] * (1 + SLIPPAGE_RATE)
            if delta > 0
            else quote["bid"] * (1 - SLIPPAGE_RATE)
        )
        fee = abs(delta * fill) * FEE_RATE
        cash_delta = -delta * fill - fee
        self.state["cash"] += cash_delta
        self.state["positions"][symbol] += delta
        self.state["fees_usd"] += fee
        self.database.execute(
            "INSERT INTO events(observed_ms,event_ms,kind,symbol,quantity_delta,price,fee_usd,funding_usd,cash_delta_usd,signal_end_ms) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                now_ms,
                now_ms,
                "paper_fill",
                symbol,
                delta,
                fill,
                fee,
                0.0,
                cash_delta,
                signal_end_ms,
            ),
        )

    def cycle(self, now_ms: int, quotes: dict[str, dict]) -> dict:
        if set(quotes) != set(self.state["symbols"]):
            raise ValueError("必须取得所有标的的有效报价")
        if any(
            quote["ts_ms"] <= self.state["last_signal_end_ms"]
            for quote in quotes.values()
        ):
            raise ValueError("报价未晚于上次信号时间")
        prior_state = copy.deepcopy(self.state)
        try:
            result = self._cycle_transaction(now_ms, quotes)
        except Exception:
            self.state = prior_state
            raise
        return result

    def _cycle_transaction(self, now_ms: int, quotes: dict[str, dict]) -> dict:
        with self.database:
            for symbol, quote in quotes.items():
                self.database.execute(
                    "INSERT OR REPLACE INTO quotes VALUES(?,?,?,?,?,?)",
                    (
                        now_ms,
                        symbol,
                        quote["ts_ms"],
                        quote["bid"],
                        quote["ask"],
                        quote["last"],
                    ),
                )
            self._apply_funding(now_ms, quotes)
            signal_end_ms = self._common_signal_end()
            if signal_end_ms > self.state["last_signal_end_ms"]:
                if now_ms - signal_end_ms > 2 * HOUR_MS:
                    raise ValueError("最新已确认 K 线超过两小时，禁止用旧信号开仓")
                if any(quote["ts_ms"] < signal_end_ms for quote in quotes.values()):
                    raise ValueError("报价早于信号 K 线收盘，等待新报价")
                frames = self._market_frames(signal_end_ms)
                scores = cross_sectional_scores(*frames, signal_end_ms)
                long_symbol, short_symbol = scores.index[0], scores.index[-1]
                if float(scores.iloc[0]["score"]) <= float(scores.iloc[-1]["score"]):
                    raise ValueError("截面因子得分没有区分度")
                targets = {symbol: 0.0 for symbol in self.state["symbols"]}
                targets[long_symbol] = POSITION_FRACTION
                targets[short_symbol] = -POSITION_FRACTION
                equity, _ = self._equity(quotes)
                if equity <= 0:
                    raise ValueError("纸面权益不为正，禁止继续开仓")
                for symbol, row in scores.iterrows():
                    self.database.execute(
                        "INSERT OR REPLACE INTO signals VALUES(?,?,?,?,?)",
                        (
                            signal_end_ms,
                            symbol,
                            float(row["score"]),
                            json.dumps(
                                {
                                    key: float(row[key])
                                    for key in scores.columns
                                    if key != "score"
                                }
                            ),
                            targets[symbol],
                        ),
                    )
                for symbol in self.state["symbols"]:
                    self._trade(
                        now_ms,
                        signal_end_ms,
                        symbol,
                        targets[symbol],
                        equity,
                        quotes[symbol],
                    )
                self.state["last_signal_end_ms"] = signal_end_ms
            equity, gross = self._equity(quotes)
            marks = {
                symbol: (quote["bid"] + quote["ask"]) / 2
                for symbol, quote in quotes.items()
            }
            self.database.execute(
                "INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    now_ms,
                    self.state["cash"],
                    equity,
                    equity - self.state["initial_equity"],
                    gross,
                    self.state["fees_usd"],
                    self.state["funding_usd"],
                    json.dumps(self.state["positions"], sort_keys=True),
                    json.dumps(marks, sort_keys=True),
                    self.state["last_signal_end_ms"] or None,
                ),
            )
            if (
                now_ms - self.state["started_ms"] >= CHECKPOINT_HOURS * HOUR_MS
                and self.state["checkpoint_12h"] is None
            ):
                self.state["checkpoint_12h"] = {
                    "at": utc_iso(now_ms),
                    "equity_usd": equity,
                    "profit_usd": equity - self.state["initial_equity"],
                    "return_pct": 100 * (equity / self.state["initial_equity"] - 1),
                }
            self._save_state()
        summary = self.summary(now_ms, quotes)
        write_json_atomic(self.run_dir / "status.json", summary)
        self.export_csv()
        return summary

    def summary(self, now_ms: int, quotes: dict[str, dict] | None = None) -> dict:
        snapshot = self.database.execute(
            "SELECT * FROM snapshots ORDER BY observed_ms DESC LIMIT 1"
        ).fetchone()
        equity = (
            float(snapshot["equity_usd"]) if snapshot else self.state["initial_equity"]
        )
        trade_count = self.database.execute(
            "SELECT COUNT(*) FROM events WHERE kind='paper_fill'"
        ).fetchone()[0]
        return {
            "mode": "local_paper_only",
            "strategy": "experimental_hourly_five_factor",
            "status": "running",
            "started_at": utc_iso(self.state["started_ms"]),
            "updated_at": utc_iso(now_ms),
            "initial_equity_usd": self.state["initial_equity"],
            "equity_usd": equity,
            "profit_usd": equity - self.state["initial_equity"],
            "return_pct": 100 * (equity / self.state["initial_equity"] - 1),
            "cash_usd": self.state["cash"],
            "fees_usd": self.state["fees_usd"],
            "funding_usd": self.state["funding_usd"],
            "paper_fills": trade_count,
            "positions_base_units": self.state["positions"],
            "last_signal_end": utc_iso(self.state["last_signal_end_ms"])
            if self.state["last_signal_end_ms"]
            else None,
            "checkpoint_12h": self.state["checkpoint_12h"],
            "quote_times": {
                symbol: utc_iso(quote["ts_ms"])
                for symbol, quote in (quotes or {}).items()
            },
        }

    def error(self, message: str) -> None:
        now_ms = int(time.time() * 1000)
        with self.database:
            self.database.execute(
                "INSERT INTO errors(observed_ms,message) VALUES(?,?)", (now_ms, message)
            )
        summary = self.summary(now_ms)
        summary["status"] = "waiting_for_valid_data"
        summary["last_error"] = message
        write_json_atomic(self.run_dir / "status.json", summary)

    def export_csv(self) -> None:
        for table in (
            "candles",
            "funding_history",
            "quotes",
            "signals",
            "events",
            "snapshots",
            "errors",
        ):
            rows = self.database.execute(f"SELECT * FROM {table}")
            temporary = self.run_dir / f"{table}.csv.tmp"
            with temporary.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow([column[0] for column in rows.description])
                writer.writerows(rows)
            temporary.replace(self.run_dir / f"{table}.csv")


def refresh_market(run: PaperRun, feed: OkxHourlyFeed, now_ms: int) -> None:
    candles = []
    funding = []
    for symbol in run.state["symbols"]:
        row = run.database.execute(
            "SELECT MAX(ts_ms) AS latest FROM candles WHERE symbol=?", (symbol,)
        ).fetchone()
        start = (
            int(row["latest"]) - 2 * HOUR_MS
            if row["latest"] is not None
            else now_ms - 40 * 24 * HOUR_MS
        )
        candles.extend(feed.candles(symbol, start, now_ms))
        funding.extend(feed.funding(symbol, now_ms - 15 * 24 * HOUR_MS, now_ms))
    run.store_market(candles, funding)


def main(argv: list[str] | None = None) -> int:
    install_offline_guard()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--poll-seconds", type=int, default=60)
    parser.add_argument("--once", action="store_true", help="只运行一次，供验收使用")
    args = parser.parse_args(argv)
    if args.poll_seconds < 30:
        parser.error("poll-seconds 不得小于 30")
    symbols, initial_equity = settings()
    run_dir = args.run_dir or DEFAULT_RUNS / datetime.now(UTC).strftime(
        "%Y%m%dT%H%M%SZ"
    )
    run = PaperRun(run_dir, symbols, initial_equity)
    feed = OkxHourlyFeed()
    print(f"纸面运行目录：{run.run_dir}", flush=True)
    while True:
        if (run.run_dir / "STOP").exists():
            summary = run.summary(int(time.time() * 1000))
            summary["status"] = "stopped"
            write_json_atomic(run.run_dir / "status.json", summary)
            return 0
        now_ms = int(time.time() * 1000)
        try:
            refresh_market(run, feed, now_ms)
            quotes = {
                symbol: feed.ticker(symbol, int(time.time() * 1000))
                for symbol in symbols
            }
            summary = run.cycle(int(time.time() * 1000), quotes)
            print(
                f"{summary['updated_at']} 权益={summary['equity_usd']:.2f} "
                f"利润={summary['profit_usd']:.2f} 成交={summary['paper_fills']}",
                flush=True,
            )
        except (ValueError, KeyError, sqlite3.Error, OSError, RuntimeError) as exc:
            run.error(f"{type(exc).__name__}: {exc}")
            print(f"{utc_iso(int(time.time() * 1000))} 等待有效数据：{exc}", flush=True)
        if args.once:
            return 0
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
