"""Five-minute OKX market monitor with optional simulated-account execution.

Signals use completed 1H candles only. The loop polls every five minutes,
processes each completed signal bar at most once, and stops on Ctrl+C, a stop
file, a persistent safety latch, or repeated errors. Demo writes are isolated
to credentials loaded by OKXClient.from_demo_env().
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import math
import time
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from execution.notification_factory import configured_telegram_notifier
from execution.okx_client import OKXClient
from execution.order_manager import OrderManager
from execution.preflight import audit_swap_account
from storage.database import Store
from storage.state_recovery import StateRecovery
from storage.trade_ledger import TradeLedger
from backtest.backtest_engine import run_signal_backtest
from risk.risk_sizing import size_position
from strategies.ahr999 import compute_ahr999
from strategies.trend_following import generate_signals


HOUR_MS = 3_600_000
DAY_MS = 86_400_000
POLL_SECONDS = 300
DEFAULT_UNIVERSE = (Path(__file__).resolve().parents[1]
                    / "config" / "requested_universe.yaml")


class StopTrading(RuntimeError):
    """Stop the runner without attempting another entry."""


@contextmanager
def _single_process_lock(db_path):
    """Hold an OS file lock for the runner's lifetime on this database."""
    lock_path = Path(str(db_path) + ".lock")
    with lock_path.open("a+b") as handle:
        handle.seek(0)
        if handle.read(1) != b"1":
            handle.seek(0)
            handle.write(b"1")
            handle.flush()
        handle.seek(0)
        try:
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            def unlock():
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except ImportError:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            def unlock():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        try:
            yield
        finally:
            unlock()


def _confirmed_bars(rows, now_ms, *, min_rows=150):
    """Reject incomplete, stale, gapped or malformed exchange candles."""
    bars = []
    for row in rows:
        if len(row) < 9 or str(row[8]) != "1":
            continue
        try:
            ts = int(row[0])
            prices = [float(value) for value in row[1:5]]
            volume = float(row[5])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("malformed confirmed candle") from exc
        if (ts % HOUR_MS or not all(math.isfinite(v) and v > 0 for v in prices)
                or not math.isfinite(volume) or volume < 0):
            raise ValueError("invalid confirmed candle")
        if prices[1] < max(prices[0], prices[3], prices[2]) or prices[2] > min(
                prices[0], prices[3], prices[1]):
            raise ValueError("inconsistent candle OHLC")
        bars.append((ts, *prices, volume))
    bars.sort(key=lambda row: row[0])
    if len(bars) < min_rows or any(b[0] - a[0] != HOUR_MS for a, b in zip(bars, bars[1:])):
        raise ValueError("insufficient or discontinuous confirmed 1H candles")
    if bars[-1][0] + HOUR_MS != (int(now_ms) // HOUR_MS) * HOUR_MS:
        raise ValueError("latest completed 1H candle is unavailable")
    return pd.DataFrame(bars, columns=("ts", "open", "high", "low", "close", "volume"))


def _btc_ahr_veto(client, side, now_ms):
    """Use only confirmed UTC daily BTC spot candles for the valuation gate."""
    rows = client.candles("BTC-USDT", bar="1Dutc", limit=205)
    daily = []
    for row in rows:
        if len(row) < 9 or str(row[8]) != "1":
            continue
        ts, px = int(row[0]), float(row[4])
        if ts % DAY_MS or not math.isfinite(px) or px <= 0:
            raise ValueError("invalid BTC daily valuation input")
        daily.append((ts, px))
    daily.sort()
    if len(daily) < 200 or any(b[0] - a[0] != DAY_MS for a, b in zip(daily, daily[1:])):
        raise ValueError("BTC daily valuation history is incomplete")
    if daily[-1][0] + DAY_MS > now_ms:
        raise ValueError("BTC daily valuation bar is not complete")
    if daily[-1][0] + DAY_MS != (int(now_ms) // DAY_MS) * DAY_MS:
        raise ValueError("latest completed BTC daily valuation bar is unavailable")
    indicator = compute_ahr999(pd.DataFrame(daily, columns=("ts", "close")),
                               "BTC-USDT", bars_per_day=1)
    latest = indicator.iloc[-1]
    if not bool(latest["ahr999_ready"]):
        raise ValueError("BTC Ahr999 is not ready")
    value = float(latest["ahr999"])
    return (side == "buy" and value > 1.2) or (side == "sell" and value < 0.45)


def _available_usdt(client):
    rows = client.balance("USDT")
    for account in rows:
        for detail in account.get("details", []):
            if detail.get("ccy") == "USDT":
                amount = float(detail.get("availBal") or 0)
                if math.isfinite(amount) and amount > 0:
                    return amount
    raise ValueError("positive available USDT balance is unavailable")


def _usdt_equity(client):
    for account in client.balance("USDT"):
        for detail in account.get("details", []):
            if detail.get("ccy") == "USDT":
                equity = float(detail.get("eq") or 0)
                if math.isfinite(equity) and equity > 0:
                    return equity
    raise ValueError("positive USDT equity is unavailable")


def _net_position(rows, inst_id):
    matched = [row for row in rows if row.get("instId") == inst_id]
    if len(matched) > 1 or any(row.get("posSide", "net") != "net" for row in matched):
        raise StopTrading(f"ambiguous position mode for {inst_id}")
    return float(matched[0].get("pos") or 0) if matched else 0.0


def _fresh_mark(client, inst_id, now_ms):
    rows = client.mark_price(inst_id)
    if len(rows) != 1 or rows[0].get("instId") != inst_id:
        raise StopTrading("current mark price unavailable")
    price = float(rows[0].get("markPx") or 0)
    timestamp = int(rows[0].get("ts") or 0)
    if (not math.isfinite(price) or price <= 0
            or timestamp > now_ms + 10_000 or now_ms - timestamp > 300_000):
        raise StopTrading("current mark price is invalid or stale")
    return price, timestamp


class DemoDecisionLoop:
    def __init__(self, client, instruments, store, *, trade=False, notifier=None,
                 ledger=None, manager=None, now_ms=None):
        if not instruments or len(set(instruments)) != len(instruments):
            raise ValueError("instruments must be nonempty and unique")
        if trade and not getattr(client, "demo", False):
            raise ValueError("exchange writes require an OKX Demo client")
        if trade and (notifier is None or ledger is None or manager is None):
            raise ValueError("demo execution requires notifier, ledger and order manager")
        self.client, self.instruments, self.store = client, tuple(instruments), store
        self.trade, self.notifier, self.ledger, self.manager = trade, notifier, ledger, manager
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.recovery = StateRecovery(client, store, notifier) if trade else None

    def _notify(self, message):
        if self.notifier is not None:
            self.notifier.send(message)

    def _position_check(self):
        before = self.store.load_snapshot()["positions"]
        state = self.recovery.recover()
        if not state["ready"]:
            for key, qty in before.items():
                if (key.endswith(":net") and abs(float(qty)) > 0
                        and abs(float(state.get("positions", {}).get(key, 0))) == 0):
                    try:
                        self.manager.reconcile_external_flat_position(key[:-4], qty)
                    except Exception:
                        self._notify("OKX Demo position closed outside the runner; fill and fee reconciliation failed; entries blocked")
            raise StopTrading(f"exchange recovery blocked: {state['reason']}")
        return state["position_rows"]

    def _sizing(self, bars, equity):
        results = run_signal_backtest(bars, fee_pct=0.0005,
                                      entry_slippage_pct=0.0002,
                                      exit_slippage_pct=0.0002)
        sample = results["net_return"].to_numpy(dtype=float)
        vol = float(np.std(sample, ddof=1) * np.sqrt(8760))
        return size_position(sample, equity, 0.5, vol, 0.02, 0.0014,
                             min_obs=150, max_instrument_pct=0.15,
                             runtime_cap=1)

    def run_cycle(self):
        now_ms = self.now_ms()
        positions = self._position_check() if self.trade else []
        if self.trade and not self.store.demo_daily_loss_allowed(
                now_ms // DAY_MS, _usdt_equity(self.client)):
            self.store.block_entries("demo_daily_loss_limit")
            self._notify("OKX Demo daily loss limit reached; loop stopped and entries blocked")
            raise StopTrading("demo daily loss limit reached")
        active = [row for row in positions if abs(float(row.get("pos") or 0)) > 0]
        if len(active) > 1:
            raise StopTrading("more than one exchange position; single-position budget exceeded")
        summary = {"time_ms": now_ms, "mode": "demo" if self.trade else "observe",
                   "instruments": {}, "action": "hold"}
        observed = {}
        for inst in self.instruments:
            try:
                bars = _confirmed_bars(self.client.candles(inst, bar="1H", limit=200), now_ms)
                signals = generate_signals(bars, fast=12, slow=48)
                bar_ts = int(signals["ts"].iloc[-1])
                desired = int(signals["signal"].iloc[-1])
                side = "buy" if desired > 0 else "sell" if desired < 0 else None
                if inst == "BTC-USDT-SWAP" and side and _btc_ahr_veto(self.client, side, now_ms):
                    desired, side = 0, None
                new_bar = self.store.checkpoint_decision_bar(inst, bar_ts)
                strength = abs(float(signals["ema_fast"].iloc[-1]
                                     / signals["ema_slow"].iloc[-1] - 1))
                summary["instruments"][inst] = {"bar_ts_ms": bar_ts,
                                                 "signal": desired, "new_bar": new_bar}
                observed[inst] = (signals, bar_ts, desired, new_bar, strength)
            except Exception as exc:
                summary["instruments"][inst] = {"error": type(exc).__name__}
        if not observed:
            raise RuntimeError("no instrument has usable confirmed market data")
        if self.trade and len(observed) != len(self.instruments):
            raise RuntimeError("one or more monitored instruments lack confirmed data")
        if self.trade and active:
            inst = active[0].get("instId")
            if inst not in observed:
                raise StopTrading("active instrument market data unavailable")
            signals, bar_ts, desired, new_bar, _ = observed[inst]
            current = _net_position(positions, inst)
            if new_bar and (desired == 0 or (current > 0) != (desired > 0)):
                mark_px, _ = _fresh_mark(self.client, inst, now_ms)
                close_result = self.manager.close_verified_position(inst, mark_px)
                if close_result.get("status") != "closed":
                    self.store.block_entries("close_state_changed_during_cycle")
                    raise StopTrading("position changed before verified close")
                self.store.sync_positions({})
                self.store.checkpoint_decision_bar("__global_trade__", bar_ts)
                summary["action"] = f"closed:{inst}"
        elif self.trade:
            candidates = sorted(observed.items(), key=lambda item: (-item[1][4], item[0]))
            for inst, (signals, bar_ts, desired, new_bar, _) in candidates:
                if not new_bar or desired == 0:
                    continue
                if self.store.last_decision_bar("__global_trade__") == bar_ts:
                    summary["instruments"][inst]["skip"] = "one_trade_per_signal_bar"
                    continue
                preflight = audit_swap_account(self.client, [inst])[inst]
                if not preflight["ready"] or not preflight["can_buy" if desired > 0 else "can_sell"]:
                    summary["instruments"][inst]["skip"] = preflight["reason"]
                    continue
                equity = _available_usdt(self.client)
                sizing = self._sizing(signals, equity)
                if sizing.notional <= 0:
                    summary["instruments"][inst]["skip"] = sizing.reason
                    continue
                if any(abs(float(row.get("pos") or 0)) > 0
                       for row in self.client.positions("SWAP")):
                    raise StopTrading("exchange position appeared before new entry")
                leverage_rows = self.client.set_leverage(inst, 1, "isolated")
                if (len(leverage_rows or []) != 1 or leverage_rows[0].get("instId") != inst
                        or str(leverage_rows[0].get("lever")) not in {"1", "1.0"}
                        or str(leverage_rows[0].get("sCode", "0")) != "0"):
                    raise StopTrading("1x leverage could not be verified")
                mark_px, _ = _fresh_mark(self.client, inst, now_ms)
                stop = mark_px * (0.98 if desired > 0 else 1.02)
                result = self.manager.place_protected_entry(
                    inst, "buy" if desired > 0 else "sell", sizing.notional, mark_px, stop)
                if result["status"] != "protected":
                    summary["instruments"][inst]["skip"] = result["status"]
                    continue
                current_rows = self.client.positions("SWAP")
                verified_pos = _net_position(current_rows, inst)
                if verified_pos == 0 or (verified_pos > 0) != (desired > 0):
                    self.store.block_entries("post_entry_position_unverified")
                    raise StopTrading("post-entry position could not be verified")
                self.store.sync_positions({f"{inst}:net": verified_pos})
                self.store.checkpoint_decision_bar("__global_trade__", bar_ts)
                summary["action"] = f"opened:{inst}:{'buy' if desired > 0 else 'sell'}"
                break
        if self.trade:
            for row in positions:
                inst = row.get("instId")
                if inst and abs(float(row.get("pos") or 0)) > 0:
                    px, ts = _fresh_mark(self.client, inst, now_ms)
                    self.ledger.mark(inst, px, ts)
        self.store.event("demo_loop_cycle", summary)
        return summary


def run_forever(loop, *, stop_file, once=False, sleep=time.sleep, monotonic=time.monotonic):
    """Poll immediately, then every 300 seconds until a termination condition."""
    errors = 0
    next_tick = monotonic()
    while True:
        if Path(stop_file).exists():
            return "stop_file"
        try:
            result = loop.run_cycle()
            print(json.dumps(result, ensure_ascii=False), flush=True)
            errors = 0
        except StopTrading as exc:
            if loop.trade:
                loop.store.block_entries("demo_loop_safety_stop", {"reason": str(exc)})
                loop._notify("OKX Demo loop stopped by safety gate; entries blocked")
            print(json.dumps({"stopped": str(exc)}, ensure_ascii=False), flush=True)
            return "safety_stop"
        except Exception as exc:
            errors += 1
            print(json.dumps({"error": type(exc).__name__, "consecutive": errors}), flush=True)
            if once:
                return "single_cycle_error"
            if errors >= 3:
                if loop.trade:
                    loop.store.block_entries("demo_loop_repeated_errors")
                    loop._notify("OKX Demo loop stopped after three consecutive errors; entries blocked")
                return "repeated_errors"
        if once:
            return "once"
        next_tick = max(next_tick + POLL_SECONDS, monotonic())
        while monotonic() < next_tick:
            if Path(stop_file).exists():
                return "stop_file"
            sleep(min(1.0, next_tick - monotonic()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("observe", "demo"), default="observe")
    parser.add_argument("--instrument", action="append", dest="instruments")
    parser.add_argument("--once", action="store_true", help="run one five-minute decision cycle")
    parser.add_argument("--db", type=Path, default=Path("storage/demo_loop.db"))
    parser.add_argument("--stop-file", type=Path, default=Path("storage/STOP_DEMO_LOOP"))
    args = parser.parse_args(argv)
    instruments = args.instruments or yaml.safe_load(DEFAULT_UNIVERSE.read_text(
        encoding="utf-8"))["universe"]["instruments"]
    if args.mode == "demo":
        try:
            client = OKXClient.from_demo_env()
        except RuntimeError as exc:
            parser.error(str(exc))
    else:
        client = OKXClient()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(str(args.db))
    if args.mode == "demo":
        notifier = configured_telegram_notifier()
        ledger = TradeLedger(str(args.db))
        manager = OrderManager(client, notifier=notifier, store=store, ledger=ledger)
        loop = DemoDecisionLoop(client, instruments, store, trade=True,
                                notifier=notifier, ledger=ledger, manager=manager)
    else:
        loop = DemoDecisionLoop(client, instruments, store)
    try:
        with _single_process_lock(args.db):
            return 0 if run_forever(loop, stop_file=args.stop_file, once=args.once) in {
                "stop_file", "once"} else 2
    except KeyboardInterrupt:
        print("Stopped by keyboard interrupt", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
