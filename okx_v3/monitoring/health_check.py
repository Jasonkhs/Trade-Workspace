"""Simple heartbeat and stale-market-data checks."""
import time
def market_data_is_fresh(last_update_epoch, max_age_seconds=120, now=None):
    now = time.time() if now is None else float(now)
    return last_update_epoch is not None and now - float(last_update_epoch) <= max_age_seconds
