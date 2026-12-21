"""Deterministic, network-free paper execution broker.

Models a single USDT-margined linear-perpetual account in net position mode
with full market fills at a reference price plus slippage, taker fees, and
exchange-native protective stops that trigger intra-bar. It performs no
network I/O and never imports the live OKX client; orders cannot leave this
process.
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from execution.instrument_rules import InstrumentRules

# Illustrative contract specs for the paper engine only. They are NOT a
# substitute for reading OKX public/instruments; a live path must verify
# lotSz/minSz/tickSz/ctVal per instrument before any real order.
ILLUSTRATIVE_SPECS = {
    "BTC-USDT-SWAP": {"lotSz": "0.01", "minSz": "0.01", "tickSz": "0.1", "ctVal": "0.01"},
    "ETH-USDT-SWAP": {"lotSz": "0.01", "minSz": "0.01", "tickSz": "0.01", "ctVal": "0.1"},
    "SOL-USDT-SWAP": {"lotSz": "0.1", "minSz": "0.1", "tickSz": "0.001", "ctVal": "1"},
    "XRP-USDT-SWAP": {"lotSz": "1", "minSz": "1", "tickSz": "0.0001", "ctVal": "10"},
    "DOGE-USDT-SWAP": {"lotSz": "1", "minSz": "10", "tickSz": "0.00001", "ctVal": "10"},
}


class PaperBroker:
    def __init__(self, instruments=None, initial_equity=10000.0, fee_rate=0.0005,
                 slippage=0.0002, margin_mode="isolated", position_mode="net",
                 allow_live_orders=False):
        if allow_live_orders:
            raise ValueError("PaperBroker cannot route live orders")
        self.specs = instruments or ILLUSTRATIVE_SPECS
        self.initial_equity = float(initial_equity)
        self.cash = float(initial_equity)
        self.fee_rate = float(fee_rate)
        self.slippage = float(slippage)
        # 无历史成交量的直接调用只用于离线纸面测试；该容量是显式合成假设。
        self.illustrative_liquidity_btc = 100.0
        self.margin_mode = margin_mode
        self.position_mode = position_mode
        self.positions = {}
        self.avg_entry = {}
        self.entry_fees = {}
        self.orders = {}
        self.algo_orders = {}
        self.trades = []
        self.fill_events = []
        self.current_ts = 0
        self.realized_pnl = 0.0
        self.last_mark = {}
        self._seq = 0

    # -- instrument metadata -------------------------------------------------
    def rules(self, inst_id):
        spec = self.specs.get(inst_id)
        if spec is None:
            raise ValueError(f"instrument not in paper whitelist: {inst_id}")
        return InstrumentRules({"instId": inst_id, "state": "live", **spec})

    def instruments(self, inst_type="SWAP", inst_id=None):
        rows = []
        for name, spec in self.specs.items():
            if inst_id and name != inst_id:
                continue
            rows.append({"instId": name, "state": "live", **spec})
        return rows

    def account_config(self):
        return [{"acctLv": "1", "posMode": self.position_mode, "equity": str(self.equity())}]

    def set_mark(self, inst_id, price):
        self.last_mark[inst_id] = float(price)

    def set_time(self, timestamp_ms):
        self.current_ts = int(timestamp_ms)

    def _mark(self, inst_id):
        if inst_id not in self.last_mark:
            raise RuntimeError(f"no mark price available for {inst_id}")
        return self.last_mark[inst_id]

    # -- valuation -----------------------------------------------------------
    def unrealized_pnl(self, inst_id, mark=None):
        contracts = self.positions.get(inst_id, 0.0)
        if contracts == 0:
            return 0.0
        price = float(mark) if mark is not None else self._mark(inst_id)
        ct_val = float(self.rules(inst_id).ct_val)
        return contracts * ct_val * (price - self.avg_entry[inst_id])

    def equity(self, mark=None):
        total = self.cash
        for inst_id, contracts in self.positions.items():
            if contracts != 0:
                total += self.unrealized_pnl(inst_id, mark=mark)
        return total

    def gross_notional(self):
        total = 0.0
        for inst_id, contracts in self.positions.items():
            if contracts == 0:
                continue
            ct_val = float(self.rules(inst_id).ct_val)
            total += abs(contracts) * ct_val * self._mark(inst_id)
        return total

    def position_sign(self, inst_id):
        contracts = self.positions.get(inst_id, 0.0)
        return 1 if contracts > 0 else -1 if contracts < 0 else 0

    def positions_list(self):
        rows = []
        for inst_id, contracts in self.positions.items():
            if contracts == 0:
                continue
            rows.append({
                "instId": inst_id,
                "pos": str(contracts),
                "posSide": "net",
                "avgPx": str(self.avg_entry.get(inst_id, 0)),
                "markPx": str(self._mark(inst_id)),
            })
        return rows

    # -- order lifecycle -----------------------------------------------------
    def _next_id(self, prefix):
        self._seq += 1
        return f"{prefix}{uuid.uuid4().hex[:12]}{self._seq:04d}"

    def _fill_price(self, side, reference):
        slip = self.slippage
        return reference * (1 + slip) if side == "buy" else reference * (1 - slip)

    def _apply_market_fill(self, inst_id, signed_contracts, fill_price, side):
        ct_val = float(self.rules(inst_id).ct_val)
        old = self.positions.get(inst_id, 0.0)
        old_entry = self.avg_entry.get(inst_id, fill_price)
        old_entry_fee = self.entry_fees.get(inst_id, 0.0)
        new = old + signed_contracts
        fee = abs(signed_contracts) * ct_val * fill_price * self.fee_rate
        realized = 0.0
        closed = 0.0
        if old == 0:
            self.positions[inst_id] = new
            self.avg_entry[inst_id] = fill_price
            self.entry_fees[inst_id] = fee
        elif (old > 0) == (signed_contracts > 0):
            total = old + signed_contracts
            self.avg_entry[inst_id] = (
                abs(old) * self.avg_entry[inst_id] + abs(signed_contracts) * fill_price
            ) / abs(total)
            self.positions[inst_id] = total
            self.entry_fees[inst_id] = old_entry_fee + fee
        else:
            close_amount = min(abs(old), abs(signed_contracts))
            close_ratio = close_amount / abs(old)
            realized = old * ct_val * (fill_price - old_entry) * close_ratio
            closed = close_amount
            entry_fee = old_entry_fee * close_ratio
            exit_fee = fee * close_amount / abs(signed_contracts)
            remaining = old + signed_contracts
            self.cash += realized
            self.realized_pnl += realized
            if abs(remaining) < 1e-12:
                self.positions.pop(inst_id, None)
                self.avg_entry.pop(inst_id, None)
                self.entry_fees.pop(inst_id, None)
            elif (remaining > 0) != (old > 0):
                self.positions[inst_id] = remaining
                self.avg_entry[inst_id] = fill_price
                self.entry_fees[inst_id] = fee - exit_fee
            else:
                self.positions[inst_id] = remaining
                self.entry_fees[inst_id] = old_entry_fee - entry_fee
        self.cash -= fee
        if closed:
            self.trades.append({
                "instId": inst_id,
                "side": "sell" if old > 0 else "buy",
                "contracts": closed,
                "entry": old_entry,
                "exit": fill_price,
                "pnl": realized,
                "entry_fee": entry_fee,
                "fee": exit_fee,
                "net_pnl": realized - entry_fee - exit_fee,
            })
        return realized, fee

    def place_order(self, **payload):
        inst_id = payload["instId"]
        side = payload.get("side", "buy")
        size = float(payload.get("sz", "0"))
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        if size <= 0:
            raise ValueError("sz must be positive")
        reference = float(payload.get("px") or self._mark(inst_id))
        fill_price = self._fill_price(side, reference)
        if payload.get("ordType") == "limit":
            limit = Decimal(str(payload["limitPx"]))
            if not limit.is_finite() or limit <= 0:
                raise ValueError("paper limitPx must be positive and finite")
            fill = Decimal(str(fill_price))
            if (side == "buy" and fill > limit) or (side == "sell" and fill < limit):
                return [{"instId": inst_id, "state": "rejected", "sCode": "price_limit"}]
        signed = size if side == "buy" else -size
        realized, fee = self._apply_market_fill(inst_id, signed, fill_price, side)
        cid = payload.get("clOrdId") or self._next_id("paper")
        order = {
            "instId": inst_id,
            "ordId": self._next_id("ord"),
            "clOrdId": cid,
            "side": side,
            "sz": str(size),
            "ordType": payload.get("ordType", "market"),
            "state": "filled",
            "accFillSz": str(size),
            "avgPx": str(fill_price),
            "sCode": "0",
            "realizedPnl": str(realized),
            "fee": str(fee),
        }
        self.orders[cid] = order
        self.fill_events.append({"fill_id": order["ordId"], "client_order_id": cid,
                                 "instrument": inst_id, "side": side, "contracts": str(size),
                                 "price": str(fill_price), "fee_usdt": str(fee),
                                 "filled_at_ms": self.current_ts,
                                 "contract_value": str(self.rules(inst_id).ct_val)})
        return [order]

    def place_algo_order(self, **payload):
        inst_id = payload["instId"]
        algo_id = payload.get("algoId") or self._next_id("algo")
        algo = {
            "algoId": algo_id,
            "instId": inst_id,
            "side": payload.get("side"),
            "posSide": payload.get("posSide", "net"),
            "sz": str(payload.get("sz", "0")),
            "slTriggerPx": str(payload.get("slTriggerPx", "0")),
            "slOrdPx": str(payload.get("slOrdPx", "-1")),
            "ordType": payload.get("ordType", "conditional"),
            "state": "live",
            "sCode": "0",
        }
        self.algo_orders[algo_id] = algo
        return [algo]

    def _close_full(self, inst_id, fill_price, side):
        contracts = self.positions.get(inst_id, 0.0)
        if contracts == 0:
            return 0.0
        ct_val = float(self.rules(inst_id).ct_val)
        realized = contracts * ct_val * (fill_price - self.avg_entry[inst_id])
        fee = abs(contracts) * ct_val * fill_price * self.fee_rate
        entry_fee = self.entry_fees.pop(inst_id, 0.0)
        self.cash += realized - fee
        self.realized_pnl += realized
        self.trades.append({
            "instId": inst_id,
            "side": side,
            "contracts": abs(contracts),
            "entry": self.avg_entry[inst_id],
            "exit": fill_price,
            "pnl": realized,
            "entry_fee": entry_fee,
            "fee": fee,
            "net_pnl": realized - entry_fee - fee,
        })
        close_id = self._next_id("paperclose")
        self.fill_events.append({"fill_id": close_id, "client_order_id": close_id,
                                 "instrument": inst_id, "side": side,
                                 "contracts": str(abs(contracts)), "price": str(fill_price),
                                 "fee_usdt": str(fee), "filled_at_ms": self.current_ts,
                                 "contract_value": str(ct_val)})
        self.positions.pop(inst_id, None)
        self.avg_entry.pop(inst_id, None)
        return realized

    def trigger_stops(self, inst_id, bar):
        high = float(bar["high"])
        low = float(bar["low"])
        triggered = []
        for algo_id, algo in list(self.algo_orders.items()):
            if algo.get("instId") != inst_id or algo.get("state") != "live":
                continue
            if self.positions.get(inst_id, 0.0) == 0:
                algo["state"] = "completed"
                continue
            trigger = float(algo.get("slTriggerPx") or 0)
            if trigger <= 0:
                continue
            if algo.get("side") == "sell" and low <= trigger:
                fill = trigger * (1 - self.slippage)
                self._close_full(inst_id, fill, "sell")
                algo["state"] = "triggered"
                algo["exitPx"] = str(fill)
                triggered.append(algo_id)
            elif algo.get("side") == "buy" and high >= trigger:
                fill = trigger * (1 + self.slippage)
                self._close_full(inst_id, fill, "buy")
                algo["state"] = "triggered"
                algo["exitPx"] = str(fill)
                triggered.append(algo_id)
        return triggered

    def close_position(self, inst_id, mgn_mode="isolated", pos_side=None):
        if self.position_sign(inst_id) == 0:
            return [{"instId": inst_id, "state": "no_position"}]
        side = "sell" if self.position_sign(inst_id) > 0 else "buy"
        fill = self._fill_price(side, self._mark(inst_id))
        pnl = self._close_full(inst_id, fill, side)
        trade = self.trades[-1]
        return [{
            "instId": inst_id,
            "state": "closed",
            "realizedPnl": str(pnl),
            "entryFee": str(trade["entry_fee"]),
            "fee": str(trade["fee"]),
            "netPnl": str(trade["net_pnl"]),
        }]

    def pending_orders(self, inst_type="SWAP"):
        return [o for o in self.orders.values() if o.get("state") not in {"filled", "canceled", "rejected"}]

    def pending_algo_orders(self, ord_type="conditional"):
        return [a for a in self.algo_orders.values() if a.get("state") == "live"]

    def order(self, inst_id, cl_ord_id=None, ord_id=None):
        cid = cl_ord_id or ord_id
        if cid and cid in self.orders:
            return [self.orders[cid]]
        return []

    def algo_order(self, algo_id):
        if algo_id in self.algo_orders:
            return [self.algo_orders[algo_id]]
        return []

    def cancel_order(self, inst_id, ord_id=None, cl_ord_id=None):
        cid = cl_ord_id or ord_id
        if cid and cid in self.orders:
            self.orders[cid]["state"] = "canceled"
        return [{"sCode": "0"}]

    def cancel_algo_order(self, items):
        for item in items or []:
            aid = item.get("algoId")
            if aid in self.algo_orders:
                self.algo_orders[aid]["state"] = "canceled"
        return [{"sCode": "0"}]

    def summary(self):
        equity = self.equity()
        wins = [t for t in self.trades if t["pnl"] > 0]
        losses = [t for t in self.trades if t["pnl"] < 0]
        return {
            "initial_equity": self.initial_equity,
            "cash": self.cash,
            "equity": equity,
            "realized_pnl": self.realized_pnl,
            "unrealized_pnl": equity - self.cash,
            "positions": {k: v for k, v in self.positions.items() if v != 0},
            "trade_count": len(self.trades),
            "winning_trades": len(wins),
            "losing_trades": len(losses),
        }
