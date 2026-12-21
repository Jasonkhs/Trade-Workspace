"""Fail-closed safety policy bridging the research KillSwitch to persistence."""
from __future__ import annotations

from risk.kill_switch import KillSwitch


class SafetyPolicy:
    """Owns the hard halt (KillSwitch) and mirrors it into the SQLite latch."""

    def __init__(self, store=None, max_daily_loss_pct=0.03,
                 max_consecutive_losses=3, reconciliation_tolerance=1e-9):
        self.store = store
        self.kill = KillSwitch()
        self.max_daily_loss_pct = float(max_daily_loss_pct)
        self.max_consecutive_losses = int(max_consecutive_losses)
        self.reconciliation_tolerance = float(reconciliation_tolerance)
        self.consecutive_losses = 0
        self.day_start_equity = None

    def set_day_start_equity(self, equity):
        if self.day_start_equity is None:
            self.day_start_equity = float(equity)

    def daily_pnl(self, equity):
        if self.day_start_equity is None:
            return 0.0
        return float(equity) - self.day_start_equity

    def block_reason(self):
        if self.kill.active:
            return ("kill_switch", self.kill.reason)
        if self.store is not None:
            latch = self.store.entry_latch()
            if latch and latch.get("active"):
                return ("persisted_safety_latch", latch.get("reason"))
        return None

    def allowed(self):
        return self.block_reason() is None

    def trigger(self, reason):
        if self.kill.active:
            return
        self.kill.trigger(reason)
        if self.store is not None:
            self.store.block_entries(f"kill_switch:{reason}")

    def check_daily_loss(self, equity):
        equity = float(equity)
        if equity <= 0:
            self.trigger("invalid_equity")
            return False
        if self.max_daily_loss_pct > 0 and self.daily_pnl(equity) <= -equity * self.max_daily_loss_pct:
            self.trigger("daily_loss_limit")
            return False
        return True

    def on_trade_closed(self, pnl):
        if pnl < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0
        if self.max_consecutive_losses > 0 and self.consecutive_losses >= self.max_consecutive_losses:
            self.trigger("consecutive_losses_limit")
            return False
        return True

    def reconcile(self, broker_positions, store_positions):
        keys = set(broker_positions) | set(store_positions)
        mismatches = []
        for key in sorted(keys):
            a = float(broker_positions.get(key, 0.0))
            b = float(store_positions.get(key, 0.0))
            if abs(a - b) > self.reconciliation_tolerance:
                mismatches.append({"instrument": key, "paper": a, "persisted": b})
        if mismatches:
            self.trigger("reconciliation_mismatch")
        return mismatches
