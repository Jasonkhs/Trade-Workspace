"""Pre-trade and portfolio-level hard risk gates."""
import math
from numbers import Real


class RiskManager:
    def __init__(self, max_daily_loss_pct=0.03, max_portfolio_gross_pct=0.60):
        if (not isinstance(max_daily_loss_pct, Real) or isinstance(max_daily_loss_pct, bool)
                or not isinstance(max_portfolio_gross_pct, Real) or isinstance(max_portfolio_gross_pct, bool)
                or not math.isfinite(max_daily_loss_pct) or max_daily_loss_pct < 0
                or not math.isfinite(max_portfolio_gross_pct) or max_portfolio_gross_pct <= 0):
            raise ValueError("risk limits must be finite and non-negative/positive")
        self.max_daily_loss_pct = max_daily_loss_pct
        self.max_portfolio_gross_pct = max_portfolio_gross_pct
        self.kill_switch = False

    def approve(self, equity, daily_pnl, current_gross_notional, proposed_notional,
                expected_net_return, minimum_lot_ok=True, market_data_fresh=True):
        if self.kill_switch:
            return False, "kill_switch_active"
        values = (equity, daily_pnl, current_gross_notional,
                  proposed_notional, expected_net_return)
        if not all(isinstance(value, Real) and not isinstance(value, bool)
                   and math.isfinite(value) for value in values):
            return False, "non_finite_risk_input"
        if equity <= 0:
            return False, "invalid_equity"
        if current_gross_notional < 0 or proposed_notional < 0:
            return False, "negative_notional"
        if daily_pnl <= -equity * self.max_daily_loss_pct:
            return False, "daily_loss_limit"
        if current_gross_notional + proposed_notional > equity * self.max_portfolio_gross_pct:
            return False, "portfolio_gross_limit"
        if expected_net_return <= 0:
            return False, "non_positive_expected_net_return"
        if not minimum_lot_ok:
            return False, "minimum_lot_or_precision_check_failed"
        if not market_data_fresh:
            return False, "stale_market_data"
        return True, "approved"
