"""Position monitoring calculations; exchange positions remain authoritative."""
def unrealized_pnl(side, entry_price, mark_price, quantity):
    sign = 1 if str(side).lower() in ("long", "buy") else -1
    return sign * (float(mark_price) - float(entry_price)) * abs(float(quantity))
