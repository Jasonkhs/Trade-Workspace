"""OKX 行情观察及可选的模拟账户自动下单。

策略只使用已收盘的 1H 行情，每根最多处理一次。自动模拟盘每分钟轮询。
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from execution.notification_factory import configured_telegram_notifier
from execution.okx_client import OKXClient
from execution.order_manager import OrderManager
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
AUTO_POLL_SECONDS = 60
ENTRY_FILL_READ_ATTEMPTS = 4
ENTRY_FILL_READ_DELAY = 0.4
AUTO_INSTRUMENT = "BTC-USDT-SWAP"
DEFAULT_UNIVERSE = (Path(__file__).resolve().parents[1]
                    / "config" / "requested_universe.yaml")
AUTO_ACCOUNT_LOCK = DEFAULT_UNIVERSE.parents[1] / "storage" / "demo_pme_account"


class StopTrading(RuntimeError):
    """Stop the runner without attempting another entry."""


class LocalNotifier:
    def send(self, _message):
        # 运行日志记录事件类别，避免将私有账户响应写入日志。
        return True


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


def _fresh_mark(client, inst_id, clock):
    """Use the arrival time of the mark response, not the cycle start time.

    一轮决策可能因行情抓取或重试超过 10 秒；若仍以周期开始的 now_ms 校验，
    合法的最新标记价会被误判为“未来时间”并触发停机。响应返回后再采样时钟。
    """
    rows = client.mark_price(inst_id)
    now_ms = int(clock())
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
                 ledger=None, manager=None, now_ms=None, live_market=None,
                 automatic_entry=False):
        if not instruments or len(set(instruments)) != len(instruments):
            raise ValueError("instruments must be nonempty and unique")
        if trade and not getattr(client, "demo", False):
            raise ValueError("exchange writes require an OKX Demo client")
        if trade and (notifier is None or ledger is None or manager is None):
            raise ValueError("demo execution requires notifier, ledger and order manager")
        if automatic_entry and (not trade or tuple(instruments) != (AUTO_INSTRUMENT,)
                                or live_market is None):
            raise ValueError("automatic entry requires BTC-only Demo and live market data")
        self.client, self.instruments, self.store = client, tuple(instruments), store
        self.trade, self.notifier, self.ledger, self.manager = trade, notifier, ledger, manager
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.recovery = StateRecovery(client, store, notifier) if trade else None
        self.live_market = live_market
        self.automatic_entry = automatic_entry
        self.poll_seconds = AUTO_POLL_SECONDS if automatic_entry else POLL_SECONDS

    def _notify(self, message):
        if self.notifier is not None:
            self.notifier.send(message)

    def _position_check(self):
        before = self.store.load_snapshot()["positions"]
        if self.automatic_entry:
            state = self.recovery.recover(
                retry_unavailable=True, reconcile_flat=self._reconcile_managed_stop
            )
        else:
            state = self.recovery.recover()
        if not state["ready"]:
            if "positions" not in state:
                raise StopTrading(f"exchange recovery blocked: {state['reason']}")
            for key, qty in before.items():
                if (key.endswith(":net") and abs(float(qty)) > 0
                        and abs(float(state.get("positions", {}).get(key, 0))) == 0):
                    try:
                        self.manager.reconcile_external_flat_position(key[:-4], qty)
                    except Exception:
                        self._notify("OKX Demo position closed outside the runner; fill and fee reconciliation failed; entries blocked")
            raise StopTrading(f"exchange recovery blocked: {state['reason']}")
        if self.automatic_entry and not any(state["positions"].values()) and state["algo_orders"]:
            raise StopTrading("unexpected protective orders on the flat Demo account")
        return state["position_rows"]

    def _reconcile_managed_stop(self, snapshot):
        instrument = AUTO_INSTRUMENT
        position_key = f"{instrument}:net"
        previous = {key: qty for key, qty in snapshot["positions"].items() if qty}
        if (set(previous) != {position_key} or snapshot["entry_latch"]
                or snapshot["unknown_intents"]):
            return False
        if any(row["state"] not in {"filled", "canceled", "rejected", "not_active_on_exchange"}
               for row in snapshot["orders"].values()):
            return False

        qty = Decimal(str(previous[position_key]))
        side = "sell" if qty > 0 else "buy"
        matches = [
            (algo_id, row) for algo_id, row in snapshot["algo_orders"].items()
            if row.get("state") == "live" and row.get("instId") == instrument
            and row.get("side") == side and row.get("posSide") == "net"
            and snapshot["orders"].get(row.get("pme_entry_client_order_id"), {}).get("state") == "filled"
        ]
        if len(matches) != 1:
            return False
        algo_id, saved = matches[0]
        rows = self.client.algo_order(algo_id)
        if not isinstance(rows, list):
            raise RuntimeError("protective stop snapshot unavailable")
        if len(rows) != 1:
            return False
        stop = rows[0]
        expected = {
            "algoId": algo_id, "instId": instrument, "state": "effective",
            "side": side, "posSide": "net", "actualSide": "sl",
        }
        if any(stop.get(name) != value for name, value in expected.items()):
            return False
        if (Decimal(str(stop.get("actualSz") or "0")) != abs(qty)
                or Decimal(str(stop.get("slTriggerPx") or "0"))
                != Decimal(str(saved.get("slTriggerPx") or "0"))):
            return False
        spawned_orders = stop.get("ordIdList") or [stop.get("ordId")]
        if (not isinstance(spawned_orders, list)
                or not all(isinstance(order_id, str) and order_id for order_id in spawned_orders)):
            return False
        self.manager.reconcile_external_flat_position(
            instrument, qty, confirmed_stop_orders=set(spawned_orders)
        )
        self.store.save_algo_record(algo_id, stop)
        return True

    def _sizing(self, bars, equity):
        results = run_signal_backtest(bars, fee_pct=0.0005,
                                      entry_slippage_pct=0.0002,
                                      exit_slippage_pct=0.0002)
        sample = results["net_return"].to_numpy(dtype=float)
        vol = float(np.std(sample, ddof=1) * np.sqrt(8760))
        return size_position(sample, equity, 0.5, vol, 0.02, 0.0014,
                             min_obs=150, max_instrument_pct=0.15,
                             runtime_cap=1)

    def _submit_pme_entry(self, inst, bar_ts, desired):
        from execution.demo_approval import (
            DemoApprovalDenied,
            DemoLiquidityPending,
            approve_demo_entry,
        )
        from execution.demo_pme_orders import (
            entry_client_order_id,
            submit_approved_entry,
        )

        direction, side = ("long", "buy") if desired > 0 else ("short", "sell")
        try:
            intent, verdict, stop_price, tick_size = approve_demo_entry(
                self.client, direction, bar_ts
            )
        except DemoLiquidityPending:
            return {"entry_status": "waiting_for_liquidity"}
        except DemoApprovalDenied:
            self.store.checkpoint_decision_bar(inst, bar_ts)
            return {"entry_status": "pme_not_approved"}

        if not self.store.checkpoint_decision_bar(inst, bar_ts):
            return {"entry_status": "already_processed"}
        client_order_id = entry_client_order_id(intent)
        self.store.save_order_record(client_order_id, inst, side, intent.quantity, "submitting")
        try:
            result = submit_approved_entry(
                self.client, intent, verdict, stop_price,
                datetime.fromtimestamp(self.now_ms() / 1000, timezone.utc),
                tick_size=tick_size,
            )
        except ValueError:
            self.store.save_order_record(client_order_id, inst, side, intent.quantity, "rejected")
            return {"entry_status": "pme_order_rejected"}
        except Exception as exc:
            self.store.record_unknown_intent(
                client_order_id, inst, side, intent.quantity, "demo_pme_entry_uncertain"
            )
            raise StopTrading("demo_pme_entry_uncertain") from exc

        status = result.get("status")
        if (status not in {"filled", "canceled", "rejected"}
                or result.get("cl_ord_id") != client_order_id):
            self.store.record_unknown_intent(
                client_order_id, inst, side, intent.quantity, "demo_pme_entry_result_invalid"
            )
            raise StopTrading("demo_pme_entry_result_invalid")

        try:
            if status == "filled":
                self.store.save_algo_record(
                    result["algo_id"], result["stop"] | {"pme_entry_client_order_id": client_order_id}
                )
                rules = self.manager.get_rules(inst)
                notional = intent.quantity * rules.ct_val * intent.limit_price
                for attempt in range(ENTRY_FILL_READ_ATTEMPTS):
                    try:
                        self.manager._record_entry_fills(
                            inst, client_order_id, {"side": side, "sz": intent.quantity},
                            notional, rules,
                        )
                    except Exception:
                        if attempt + 1 == ENTRY_FILL_READ_ATTEMPTS:
                            raise
                        time.sleep(ENTRY_FILL_READ_DELAY)
                    else:
                        break
                # 最后提交持仓快照，重启时可以发现中途写入失效。
                self.store.sync_positions({f"{inst}:net": intent.quantity if desired > 0 else -intent.quantity})
            self.store.save_order_record(client_order_id, inst, side, intent.quantity, status)
        except Exception as exc:
            self.store.record_unknown_intent(
                client_order_id, inst, side, intent.quantity, "demo_pme_entry_accounting_failed"
            )
            raise StopTrading("demo_pme_entry_accounting_failed") from exc
        return {"entry_status": status, "client_order_id": client_order_id}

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
                candle_rows = (
                    self.client.candles(inst, bar="1H", limit=200)
                    if self.live_market is None else self.live_market.candles(self.client, inst)
                )
                bars = _confirmed_bars(candle_rows, now_ms)
                signals = generate_signals(bars, fast=12, slow=48)
                bar_ts = int(signals["ts"].iloc[-1])
                desired = int(signals["signal"].iloc[-1])
                side = "buy" if desired > 0 else "sell" if desired < 0 else None
                if inst == "BTC-USDT-SWAP" and side and _btc_ahr_veto(self.client, side, now_ms):
                    desired, side = 0, None
                if self.automatic_entry:
                    last_bar = self.store.last_decision_bar(inst)
                    new_bar = last_bar is None or bar_ts > last_bar
                else:
                    new_bar = self.store.checkpoint_decision_bar(inst, bar_ts)
                strength = abs(float(signals["ema_fast"].iloc[-1]
                                     / signals["ema_slow"].iloc[-1] - 1))
                summary["instruments"][inst] = {"bar_ts_ms": bar_ts,
                                                 "signal": desired, "new_bar": new_bar}
                if self.live_market is not None:
                    intrabar = self.live_market.latest_intrabar(inst)
                    if intrabar is not None:
                        summary["instruments"][inst]["live_quote"] = intrabar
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
                try:
                    mark_px, _ = _fresh_mark(self.client, inst, self.now_ms)
                except StopTrading as exc:
                    if self.automatic_entry:
                        raise RuntimeError("exit mark price unavailable; retry decision bar") from exc
                    raise
                if self.automatic_entry:
                    close_result = self.manager.close_verified_position(
                        inst, mark_px,
                        before_submit=lambda: self.store.checkpoint_decision_bar(inst, bar_ts),
                    )
                    if close_result.get("status") == "no_position":
                        raise RuntimeError("position became flat before exit submission")
                else:
                    close_result = self.manager.close_verified_position(inst, mark_px)
                if close_result.get("status") != "closed":
                    self.store.block_entries("close_state_changed_during_cycle")
                    raise StopTrading("position changed before verified close")
                if self.automatic_entry:
                    for algo_id, algo in self.store.load_snapshot()["algo_orders"].items():
                        if (algo.get("state") == "live" and algo.get("instId") == inst
                                and algo.get("pme_entry_client_order_id")):
                            self.store.save_algo_record(
                                algo_id, {**algo, "state": "not_active_on_exchange"}
                            )
                self.store.sync_positions({})
                self.store.checkpoint_decision_bar("__global_trade__", bar_ts)
                summary["action"] = f"closed:{inst}"
            elif new_bar and self.automatic_entry:
                self.store.checkpoint_decision_bar(inst, bar_ts)
        elif self.trade:
            candidates = sorted(observed.items(), key=lambda item: (-item[1][4], item[0]))
            for inst, (signals, bar_ts, desired, new_bar, _) in candidates:
                if not new_bar:
                    continue
                if desired == 0:
                    if self.automatic_entry:
                        self.store.checkpoint_decision_bar(inst, bar_ts)
                    continue
                if self.automatic_entry:
                    entry = self._submit_pme_entry(inst, bar_ts, desired)
                    summary["instruments"][inst].update(entry)
                    if entry["entry_status"] == "filled":
                        summary["action"] = f"opened:{inst}"
                else:
                    summary["instruments"][inst]["skip"] = "v4.01_pme_limit_execution_unavailable"
        if self.trade:
            for row in positions:
                inst = row.get("instId")
                if inst and abs(float(row.get("pos") or 0)) > 0:
                    try:
                        px, ts = _fresh_mark(self.client, inst, self.now_ms)
                    except StopTrading as exc:
                        if self.automatic_entry:
                            # 自动模式按普通错误重试下一轮，避免一次延迟回包直接停机。
                            raise RuntimeError("position mark price unavailable; retry cycle") from exc
                        raise
                    self.ledger.mark(inst, px, ts)
        self.store.event("demo_loop_cycle", summary)
        return summary


def run_forever(loop, *, stop_file, once=False, sleep=time.sleep, monotonic=time.monotonic):
    """立即运行，随后按当前模式的周期轮询。"""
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
                if not loop.store.entry_latch():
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
        next_tick = max(next_tick + loop.poll_seconds, monotonic())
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
    parser.add_argument("--auto-pme", action="store_true")
    parser.add_argument("--demo-env", type=Path)
    parser.add_argument("--market-db", type=Path)
    parser.add_argument("--no-dashboard", action="store_true", help="后台运行，不打开看板")
    args = parser.parse_args(argv)
    if args.auto_pme and (args.mode != "demo" or args.market_db is None):
        parser.error("--auto-pme requires --mode demo and --market-db")
    if args.demo_env and args.mode != "demo":
        parser.error("--demo-env requires --mode demo")
    if args.auto_pme and args.instruments not in (None, [AUTO_INSTRUMENT]):
        parser.error("--auto-pme supports BTC-USDT-SWAP only")
    if args.market_db and args.market_db.resolve() == args.db.resolve():
        parser.error("--market-db and --db must refer to separate files")
    if args.instruments is not None:
        instruments = args.instruments
    elif args.auto_pme:
        instruments = [AUTO_INSTRUMENT]
    else:
        instruments = yaml.safe_load(DEFAULT_UNIVERSE.read_text(
            encoding="utf-8"))["universe"]["instruments"]
    if args.mode == "demo":
        try:
            client = OKXClient.from_demo_env(args.demo_env)
        except RuntimeError as exc:
            parser.error(str(exc))
    else:
        client = OKXClient()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(str(args.db))
    live_market = None
    if args.market_db:
        from execution.demo_live_data import LiveMarketData

        args.market_db.parent.mkdir(parents=True, exist_ok=True)
        live_market = LiveMarketData(args.market_db)
    if args.mode == "demo":
        notifier = LocalNotifier() if args.auto_pme else configured_telegram_notifier()
        ledger = TradeLedger(str(args.db))
        manager = OrderManager(client, notifier=notifier, store=store, ledger=ledger)
        loop = DemoDecisionLoop(client, instruments, store, trade=True,
                                notifier=notifier, ledger=ledger, manager=manager,
                                live_market=live_market, automatic_entry=args.auto_pme)
    else:
        loop = DemoDecisionLoop(client, instruments, store, live_market=live_market)
    try:
        with ExitStack() as locks:
            if args.mode == "demo":
                locks.enter_context(_single_process_lock(AUTO_ACCOUNT_LOCK))
            locks.enter_context(_single_process_lock(args.db))
            if (args.mode == "demo" and not args.once and not args.no_dashboard
                    and not args.stop_file.exists()):
                from dashboard.launcher import open_dashboard

                demo_env = args.demo_env or Path(__file__).resolve().parents[1] / ".env.demo"
                try:
                    open_dashboard(args.db, demo_env)
                except (OSError, RuntimeError) as exc:
                    print(f"看板启动失败：{exc}", file=sys.stderr, flush=True)
            return 0 if run_forever(loop, stop_file=args.stop_file, once=args.once) in {
                "stop_file", "once"} else 2
    except KeyboardInterrupt:
        print("Stopped by keyboard interrupt", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
