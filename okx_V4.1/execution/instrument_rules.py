"""Instrument contract sizing, precision and minimum-size validation."""
from decimal import Decimal, ROUND_DOWN


def D(value):
    return Decimal(str(value))


def floor_to_step(value, step):
    value, step = D(value), D(step)
    if step <= 0:
        raise ValueError("step must be positive")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


class InstrumentRules:
    def __init__(self, raw):
        self.inst_id = raw["instId"]
        self.lot_sz = D(raw["lotSz"])
        self.min_sz = D(raw["minSz"])
        self.tick_sz = D(raw["tickSz"])
        self.ct_val = D(raw.get("ctVal") or "0")
        self.ct_val_ccy = raw.get("ctValCcy", "")
        self.ct_type = raw.get("ctType", "")
        self.state = raw.get("state", "")

    def normalize_price(self, price):
        return floor_to_step(price, self.tick_sz)

    def normalize_contracts(self, contracts):
        return floor_to_step(contracts, self.lot_sz)

    def contracts_for_notional(self, notional_usdt, price):
        """Approximate linear USDT-swap contracts = notional/(ctVal*price)."""
        if self.ct_val <= 0 or D(price) <= 0:
            raise ValueError(f"Invalid ctVal/price for {self.inst_id}")
        raw = D(notional_usdt) / (self.ct_val * D(price))
        size = self.normalize_contracts(raw)
        if size < self.min_sz:
            return D("0")
        return size

    def validate_contracts(self, contracts):
        size = self.normalize_contracts(contracts)
        if size < self.min_sz:
            return D("0")
        return size
