"""Phase-1 trading orchestration: strategy -> risk -> paper execution -> persistence.

The loop is bar-oriented and network-free. It reuses the existing strategy
signal generators, risk gates, paper broker and SQLite store without modifying
them. Defaults are fail-closed: any unsafe condition skips the trade and, when
required, latches the system to block further entries.
"""
from __future__ import annotations

import uuid
import logging

import numpy as np
import pandas as pd

from storage.trade_ledger import TradeLedger
from strategies.signal_engine import generate_factor_signals
from strategies.trend_following import generate_signals as generate_ema_signals
from risk.risk_manager import RiskManager
from risk.position_manager import calculate_notional
from position_engine.paper_adapter import approved_paper_entry
from monitoring.market_monitor import validate_ohlcv_bar

from .paper_broker import PaperBroker, ILLUSTRATIVE_SPECS
from .safety import SafetyPolicy


class TradingOrchestrator:
    def __init__(self, config, broker=None, store=None, notifier=None):
        if config.mode not in {"paper", "demo"}:
            raise ValueError("only paper/demo (network-free) mode is supported in phase 1")
        self.config = config
        self.broker = broker or PaperBroker(
            instruments=ILLUSTRATIVE_SPECS,
            initial_equity=config.initial_equity,
            fee_rate=config.fee_rate,
            slippage=config.slippage,
            margin_mode=config.margin_mode,
            position_mode=config.position_mode,
        )
        self.store = store
        self.ledger = TradeLedger(store.path) if store is not None and hasattr(store, "path") else None
        self._fill_index = 0
        self.notifier = notifier
        self.risk = RiskManager(
            max_daily_loss_pct=config.max_daily_loss_pct,
            max_portfolio_gross_pct=config.max_portfolio_gross_pct,
        )
        self.safety = SafetyPolicy(
            store=self.store,
            max_daily_loss_pct=config.max_daily_loss_pct,
            max_consecutive_losses=config.max_consecutive_losses,
        )
        self.history = []
        self.pending = {}
        self._factor_signal_values = None
        self._stopped_directions = {}
        self.equity_curve = []
        self.trade_log = []
        self.last_bar_ts = None
        self.blocked_reason = None
        self.report = {}
        self._market_fresh = True
        zscore_window = max(1, round(240 * 3_600_000 / config.bar_interval_ms))
        factor_warmup = max(10, zscore_window // 4) + max(
            1, round(72 * 3_600_000 / config.bar_interval_ms)
        )
        self._history_cap = max(
            config.max_history,
            config.ic_lookback_bars + config.alpha_horizon_bars + config.min_ic_observations + 100,
            factor_warmup + config.alpha_horizon_bars + config.min_ic_observations + 100,
        )

    # -- helpers -------------------------------------------------------------
    def _notify(self, message):
        if self.notifier is not None:
            try:
                if self.notifier.send(message) is False:
                    logging.warning("Trade alert delivery failed")
            except Exception:
                logging.warning("Trade alert delivery failed")

    def _note_block(self, reason):
        self.blocked_reason = reason
        if reason is not None and reason[0] in {"kill_switch", "persisted_safety_latch", "risk_gate"}:
            self._notify(f"entry blocked: {reason}")

    def broker_position_map(self):
        return {inst: float(pos) for inst, pos in self.broker.positions.items() if pos != 0}

    def store_position_map(self):
        if self.store is None:
            return {}
        snapshot = self.store.load_snapshot()
        return {key: float(value) for key, value in snapshot.get("positions", {}).items()}

    def _persist_snapshot(self):
        if self.store is not None:
            self.store.sync_positions(self.broker_position_map())

    # -- startup -------------------------------------------------------------
    def _startup_check(self):
        if self.store is None:
            return
        snapshot = self.store.load_snapshot()
        terminal = {"filled", "canceled", "cancelled", "rejected", "not_active_on_exchange"}
        positions = {k: v for k, v in snapshot.get("positions", {}).items() if abs(float(v)) > 1e-12}
        orders = {k: v for k, v in snapshot.get("orders", {}).items()
                  if str(v.get("state", "")).lower() not in terminal}
        algos = {k: v for k, v in snapshot.get("algo_orders", {}).items()
                 if str(v.get("state", "")).lower() == "live"}
        latch = snapshot.get("entry_latch")
        if positions or orders or algos or (latch and latch.get("active")):
            self.safety.trigger("stale_persisted_state")
            self._note_block(("persisted_safety_latch", "stale_persisted_state"))
            self._notify("startup: stale persisted trading state detected; entries blocked")

    # -- main loop -----------------------------------------------------------
    def run(self, bars):
        self._startup_check()
        bars = list(bars)
        if self.config.strategy == "factor" and bars:
            timestamps = pd.to_numeric(
                pd.Series([bar.get("ts") for bar in bars]), errors="coerce"
            ).to_numpy(dtype=float)
            if np.isfinite(timestamps).all() and (len(timestamps) < 2 or (np.diff(timestamps) > 0).all()):
                try:
                    factor_frame = generate_factor_signals(
                        pd.DataFrame(bars),
                        horizon=self.config.alpha_horizon_bars,
                        lookback=self.config.ic_lookback_bars,
                        min_obs=self.config.min_ic_observations,
                        long_threshold=self.config.long_threshold,
                        short_threshold=self.config.short_threshold,
                        max_weight=self.config.max_factor_weight,
                        expected_interval_ms=self.config.bar_interval_ms,
                    )
                    self._factor_signal_values = factor_frame["signal"].astype(int).tolist()
                except (TypeError, ValueError, KeyError):
                    # Keep the per-bar fail-closed path for malformed input so
                    # valid later bars can still be inspected and reported.
                    self._factor_signal_values = None
        for bar in bars:
            self._step(bar)
        return self._finalize()

    def _step(self, bar):
        inst = self.config.instrument
        ok, reason = validate_ohlcv_bar(bar)
        if not ok:
            self._note_block(("invalid_market_data", reason))
            self._notify(f"invalid bar: {reason}")
            return
        try:
            ts_value = float(bar["ts"])
        except (KeyError, TypeError, ValueError):
            ts_value = float("nan")
        if not np.isfinite(ts_value) or not ts_value.is_integer():
            self._note_block(("invalid_market_data", "ts must be integer milliseconds"))
            self._notify("invalid bar: ts must be integer milliseconds")
            return
        bar = dict(bar)
        bar["ts"] = int(ts_value)
        if hasattr(self.broker, "set_time"):
            self.broker.set_time(bar["ts"])
        open_price = float(bar["open"])
        close_price = float(bar["close"])
        self.broker.set_mark(inst, open_price)
        self._market_fresh = self._bars_contiguous(bar)

        # 1. execute the signal produced at the previous bar's close.
        direction = self.pending.pop(inst, 0)
        stopped_direction = self._stopped_directions.get(inst)
        if stopped_direction is not None:
            if direction == stopped_direction:
                direction = 0
            else:
                self._stopped_directions.pop(inst, None)
        # A neutral strategy signal means flatten the current position. Exits
        # must remain possible when the entry safety latch is active; new
        # positions are still checked by _open_position's risk/safety gates.
        if direction != self.broker.position_sign(inst):
            self._apply_desired(inst, direction, open_price)

        # 2. protective stops trigger intra-bar (best-effort fill at trigger).
        trade_count = len(self.broker.trades)
        self.broker.trigger_stops(inst, bar)
        for trade in self.broker.trades[trade_count:]:
            if trade.get("instId") != inst:
                continue
            net_pnl = float(trade.get(
                "net_pnl", float(trade.get("pnl", 0.0))
                - float(trade.get("entry_fee", 0.0)) - float(trade.get("fee", 0.0)),
            ))
            self.trade_log.append({
                "inst": inst,
                "action": "stop",
                "side": trade.get("side"),
                "pnl": net_pnl,
                "gross_pnl": float(trade.get("pnl", 0.0)),
                "fees": float(trade.get("entry_fee", 0.0)) + float(trade.get("fee", 0.0)),
            })
            self.safety.on_trade_closed(net_pnl)
            self._notify(
                f"paper stop close {inst} {trade.get('side')} "
                f"{float(trade.get('contracts', 0)):.6f} @ {trade.get('exit')} "
                f"net PnL {net_pnl:.4f} USDT, total fees "
                f"{float(trade.get('entry_fee', 0)) + float(trade.get('fee', 0)):.4f} USDT"
            )
            self._stopped_directions[inst] = 1 if trade.get("side") == "sell" else -1

        # 3. mark to close for the equity snapshot.
        self.broker.set_mark(inst, close_price)
        self._persist_ledger(inst, bar["ts"], close_price)

        # 4. generate the next signal from this bar's close.
        self.history.append(bar)
        self.last_bar_ts = bar["ts"]
        if len(self.history) > self._history_cap:
            self.history = self.history[-self._history_cap:]
        self.pending[inst] = self._latest_signal()

        # 5. safety, persistence and reconciliation.
        equity = self.broker.equity()
        self.equity_curve.append((bar["ts"], equity))
        self.safety.set_day_start_equity(equity)
        self.safety.check_daily_loss(equity)
        self._persist_snapshot()
        if not self.safety.allowed():
            self.blocked_reason = self.safety.block_reason()

    def _apply_desired(self, inst, direction, ref_price):
        current = self.broker.position_sign(inst)
        if direction == current:
            return
        if current != 0:
            self._cancel_instrument_stops(inst)
            result = self.broker.close_position(inst, self.config.margin_mode)[0]
            if result.get("state") != "closed" or self.broker.position_sign(inst) != 0:
                self.safety.trigger("close_unconfirmed")
                self._note_block(("kill_switch", "close_unconfirmed"))
                return
            gross_pnl = float(result.get("realizedPnl", 0.0))
            net_pnl = float(result.get("netPnl", gross_pnl))
            self.trade_log.append({
                "inst": inst,
                "action": "close",
                "pnl": net_pnl,
                "gross_pnl": gross_pnl,
                "fees": float(result.get("entryFee", 0.0)) + float(result.get("fee", 0.0)),
            })
            self.safety.on_trade_closed(net_pnl)
            close_trade = self.broker.trades[-1] if self.broker.trades else {}
            self._notify(
                f"paper close {inst} {close_trade.get('side', '')} "
                f"{float(close_trade.get('contracts', 0)):.6f} @ "
                f"{close_trade.get('exit', '')} net PnL {net_pnl:.4f} USDT, "
                f"total fees {float(result.get('entryFee', 0)) + float(result.get('fee', 0)):.4f} USDT"
            )
        if direction != 0:
            if inst != "BTC-USDT-SWAP":
                self._note_block(("risk_gate", "v4.01_btc_only"))
                return
            side = "buy" if direction > 0 else "sell"
            self._open_position(inst, side, ref_price)

    def _cancel_instrument_stops(self, inst):
        live_stops = [
            algo for algo in self.broker.pending_algo_orders()
            if algo.get("instId") == inst
        ]
        if not live_stops:
            return
        results = self.broker.cancel_algo_order(
            [{"instId": inst, "algoId": algo["algoId"]} for algo in live_stops]
        )
        if len(results or []) != len(live_stops) or any(
            str(result.get("sCode", "")) != "0" for result in results
        ):
            raise RuntimeError(f"failed to cancel protective stop before closing {inst}")

    def _open_position(self, inst, side, ref_price):
        if not self.safety.allowed():
            self._note_block(self.safety.block_reason())
            return
        equity = self.broker.equity()
        daily_pnl = self.safety.daily_pnl(equity)
        current_gross = self.broker.gross_notional()
        round_trip = 2.0 * self.config.fee_rate + 2.0 * self.config.slippage + self.config.funding_rate
        sizing = calculate_notional(
            equity,
            self.config.stop_distance_pct,
            round_trip,
            risk_pct=self.config.risk_pct,
            max_instrument_pct=self.config.max_instrument_pct,
            leverage_cap=self.config.leverage_cap,
        )
        recent_volume = (self.history[-1].get("volume", 0) if self.history
                         else self.broker.illustrative_liquidity_btc)
        approved, approval_reason = approved_paper_entry(
            self.broker, self.config, inst, side, ref_price, sizing.notional,
            recent_volume,
        )
        if approved is None:
            self._note_block(("risk_gate", approval_reason))
            return
        approved_notional = float(approved.quantity * self.broker.rules(inst).ct_val
                                  * approved.limit_price)
        ok, reason = self.risk.approve(
            equity,
            daily_pnl,
            current_gross,
            approved_notional,
            self.config.min_expected_net_return,
            minimum_lot_ok=(approved.quantity > 0),
            market_data_fresh=self._market_fresh,
        )
        if not ok:
            self._note_block(("risk_gate", reason))
            self._notify(f"risk gate blocked {inst} {side}: {reason}")
            return
        rules = self.broker.rules(inst)
        contracts = approved.quantity
        if contracts <= 0:
            self._note_block(("risk_gate", "minimum_lot_exceeds_risk"))
            return
        stop_trigger = self._stop_trigger(side, ref_price, rules)
        cid = "paper" + uuid.uuid4().hex[:28]
        order = self.broker.place_order(
            instId=inst,
            tdMode=self.config.margin_mode,
            side=side,
            ordType="limit",
            sz=format(contracts, "f"),
            clOrdId=cid,
            px=str(ref_price),
            limitPx=str(approved.limit_price),
        )[0]
        if order.get("state") != "filled":
            self._note_block(("risk_gate", "approved_limit_not_filled"))
            return
        algo = self.broker.place_algo_order(
            instId=inst,
            tdMode=self.config.margin_mode,
            side="sell" if side == "buy" else "buy",
            ordType="conditional",
            sz=format(contracts, "f"),
            slTriggerPx=str(stop_trigger),
            slOrdPx="-1",
        )[0]
        self.trade_log.append({
            "inst": inst,
            "action": "open",
            "side": side,
            "contracts": float(contracts),
            "price": float(order["avgPx"]),
            "stop": float(stop_trigger),
            "notional": approved_notional,
        })
        self._notify(
            f"paper entry {inst} {side} {float(contracts):.6f} @ {order['avgPx']} "
            f"stop {stop_trigger}, fee {float(order.get('fee', 0)):.4f} USDT"
        )
        if self.store is not None:
            self.store.save_order_record(cid, inst, side, format(contracts, "f"), order.get("state", "filled"))
            self.store.save_algo_record(algo.get("algoId"), algo)
            self.store.event("paper_entry", {
                "inst": inst,
                "side": side,
                "contracts": float(contracts),
                "avgPx": order.get("avgPx"),
                "stopTriggerPx": str(stop_trigger),
            })

    def _stop_trigger(self, side, ref_price, rules):
        distance = self.config.stop_distance_pct
        raw = ref_price * (1 - distance) if side == "buy" else ref_price * (1 + distance)
        return rules.normalize_price(raw)

    def _bars_contiguous(self, bar):
        if self.last_bar_ts is None:
            return True
        try:
            delta = float(bar["ts"]) - float(self.last_bar_ts)
        except (TypeError, ValueError):
            return False
        interval = float(self.config.bar_interval_ms)
        return abs(delta - interval) <= max(1.0, interval * 1e-6)

    def _latest_signal(self):
        frame = pd.DataFrame(self.history)
        try:
            if self.config.strategy == "factor":
                if (self._factor_signal_values is not None
                        and len(self.history) <= len(self._factor_signal_values)):
                    return self._factor_signal_values[len(self.history) - 1]
                out = generate_factor_signals(
                    frame,
                    horizon=self.config.alpha_horizon_bars,
                    lookback=self.config.ic_lookback_bars,
                    min_obs=self.config.min_ic_observations,
                    long_threshold=self.config.long_threshold,
                    short_threshold=self.config.short_threshold,
                    max_weight=self.config.max_factor_weight,
                    expected_interval_ms=self.config.bar_interval_ms,
                )
                if not bool(out["alpha_ready"].iloc[-1]):
                    return 0
                return int(out["signal"].iloc[-1])
            out = generate_ema_signals(
                frame,
                fast=self.config.ema_fast,
                slow=self.config.ema_slow,
            )
            return int(out["signal"].iloc[-1])
        except Exception as exc:
            self._note_block(("signal_error", str(exc)))
            return 0

    def _persist_ledger(self, inst, timestamp_ms, close_price):
        if self.ledger is None or not hasattr(self.broker, "fill_events"):
            return
        from decimal import Decimal
        events = self.broker.fill_events
        for fill in events[self._fill_index:]:
            notional = (Decimal(fill["contracts"]) * Decimal(fill["price"])
                        * Decimal(fill["contract_value"]))
            self.ledger.record_order(fill["client_order_id"], fill["instrument"],
                                     fill["side"], fill["contracts"],
                                     fill["filled_at_ms"], notional)
            self.ledger.record_fill(fill["fill_id"], fill["client_order_id"],
                                    fill["side"], fill["contracts"], fill["price"],
                                    fill["fee_usdt"], fill["filled_at_ms"],
                                    fill["contract_value"])
            self._fill_index += 1
        self.ledger.mark(inst, close_price, timestamp_ms)

    # -- report --------------------------------------------------------------
    def _finalize(self):
        self._persist_snapshot()
        mismatches = self.safety.reconcile(self.broker_position_map(), self.store_position_map())
        ledger_report = self.ledger.snapshot() if self.ledger is not None else None
        ledger_equity = (float(self.config.initial_equity) + float(ledger_report["totals"]["net_pnl"])
                         if ledger_report is not None else self.broker.equity())
        return {
            "mode": self.config.mode,
            "strategy": self.config.strategy,
            "instrument": self.config.instrument,
            "bars": len(self.history),
            "final_equity": ledger_equity,
            "order_ledger": ledger_report,
            "broker": self.broker.summary(),
            "trades": list(self.trade_log),
            "equity_curve": list(self.equity_curve),
            "blocked": self.blocked_reason,
            "kill_switch_active": self.safety.kill.active,
            "kill_switch_reason": self.safety.kill.reason,
            "reconciliation_mismatches": mismatches,
        }
