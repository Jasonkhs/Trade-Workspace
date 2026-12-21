"""Runtime guard helpers; wire into a supervised service before deployment."""
def should_halt(daily_pnl, equity, max_daily_loss_pct=0.03, reconciliation_mismatches=None):
    if equity <= 0:
        return True, "invalid_equity"
    if daily_pnl <= -equity * max_daily_loss_pct:
        return True, "daily_loss_limit"
    if reconciliation_mismatches:
        return True, "position_reconciliation_mismatch"
    return False, "ok"
