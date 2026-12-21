"""只读报价和单次运行的可成交深度，数量单位为 BTC 或合约张数。"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

from .common import PERP, ZERO, direction, instant, number, require_product, stamp, wire


def barrier_path(*, high: str, low: str, stop: str, target: str, side: str) -> dict:
    """仅有一根高低价时，无法推断止盈和止损的先后；返回保守触发价而非成交。"""
    high_price, low_price, stop_price, target_price = (
        number(item, positive=True) for item in (high, low, stop, target)
    )
    sign = direction(side)
    if low_price > high_price or (target_price - stop_price) * sign <= ZERO:
        raise ValueError("行情区间或保护方向错误")
    stop_seen = low_price <= stop_price if sign > 0 else high_price >= stop_price
    target_seen = high_price >= target_price if sign > 0 else low_price <= target_price
    return {
        "ambiguous": stop_seen and target_seen,
        "trigger": "stop" if stop_seen else ("target" if target_seen else None),
        "trigger_price": stop if stop_seen else (target if target_seen else None),
        "possible_triggers": [
            name for name, hit in (("stop", stop_seen), ("target", target_seen)) if hit
        ],
        "fill_price": None,
    }


def validate_quantity(instrument_id: str, quantity: Decimal) -> None:
    if (
        require_product(instrument_id) == PERP
        and quantity != quantity.to_integral_value()
    ):
        raise ValueError("本版合成合约步长为整张")


def _prices(instrument_id: str, levels: list, *, ask: bool) -> list[list[str]]:
    if not isinstance(levels, list):
        raise ValueError("深度须按档位提供列表")
    result = []
    previous = None
    for level in levels:
        if not isinstance(level, list) or len(level) != 2:
            raise ValueError("深度一档包含价格和数量")
        price = number(level[0], positive=True)
        quantity = number(level[1], positive=True)
        validate_quantity(instrument_id, quantity)
        if previous is not None and (price <= previous if ask else price >= previous):
            raise ValueError("盘口需要卖档递增、买档递减")
        previous = price
        result.append([wire(price), wire(quantity)])
    return result


class DepthBook:
    """同版可用量由所有模拟订单共享，重复播报不会补回深度。"""

    def __init__(self) -> None:
        self.history: dict[str, dict] = {}
        self.latest: dict[str, str] = {}
        self.remaining: dict[str, dict] = {}

    def publish(self, event: dict) -> bool:
        product = require_product(event["instrument_id"])
        version = event["version"]
        if not isinstance(version, str) or not version:
            raise ValueError("必须逐产品提供报价版本")
        key = f"{product}/{version}"
        begin, end = stamp(event["at"]), stamp(event["valid_until"])
        if instant(end) <= instant(begin):
            raise ValueError("报价有效区间为空")
        bids = _prices(product, event["bids"], ask=False)
        asks = _prices(product, event["asks"], ask=True)
        if bids and asks and number(bids[0][0]) > number(asks[0][0]):
            raise ValueError("买价不能高于卖价")
        normalized = {
            "instrument_id": product,
            "version": version,
            "at": begin,
            "valid_until": end,
            "bids": bids,
            "asks": asks,
        }
        if key in self.history:
            if self.history[key] != normalized:
                raise ValueError("同一报价版本内容冲突")
            return False
        previous = self.latest.get(product)
        if previous and instant(self.history[previous]["at"]) > instant(begin):
            raise ValueError("过时报价不能替代最新版本")
        self.history[key] = normalized
        self.remaining[key] = deepcopy({"bids": bids, "asks": asks})
        self.latest[product] = key
        return True

    def quote(self, instrument_id: str, at: str) -> dict | None:
        key = self.latest.get(instrument_id)
        if not key:
            return None
        quote = self.history[key]
        if not instant(quote["at"]) <= instant(at) < instant(quote["valid_until"]):
            return None
        return deepcopy(quote)

    def plan(
        self,
        instrument_id: str,
        side: str,
        quantity: Decimal,
        at: str,
        *,
        price_limit: Decimal | None,
        tif: str,
    ) -> list[dict]:
        """只尝试吃掉已证明的对手盘。仅触及本方挂价不能推定排队成交。"""
        sign = direction(side)
        if quantity <= ZERO or tif not in ("gtc", "ioc", "fok"):
            raise ValueError("数量或有效方式无效")
        validate_quantity(instrument_id, quantity)
        quote = self.quote(instrument_id, at)
        if quote is None:
            return []
        key = self.latest[instrument_id]
        side_key = "asks" if sign > 0 else "bids"
        if not quote[side_key]:
            return []
        best = number(quote[side_key][0][0])
        midpoint = None
        if quote["asks"] and quote["bids"]:
            midpoint = (number(quote["asks"][0][0]) + number(quote["bids"][0][0])) / 2
        pending = quantity
        plan = []
        for index, (price_text, available_text) in enumerate(
            self.remaining[key][side_key]
        ):
            price = number(price_text)
            if price_limit is not None and sign * (price - price_limit) > 0:
                break
            taken = min(number(available_text), pending)
            if taken > ZERO:
                plan.append(
                    {
                        "key": key,
                        "side_key": side_key,
                        "index": index,
                        "quantity": wire(taken),
                        "price": price_text,
                        "best": wire(best),
                        "midpoint": wire(midpoint) if midpoint is not None else None,
                    }
                )
                pending -= taken
            if pending == ZERO:
                break
        if tif == "fok" and pending > 0:
            return []
        return plan

    def consume(self, match: dict) -> None:
        level = self.remaining[match["key"]][match["side_key"]][match["index"]]
        available = number(level[1])
        taken = number(match["quantity"], positive=True)
        if level[0] != match["price"] or taken > available:
            raise ValueError("报价已变或可用数量不足")
        level[1] = wire(available - taken)
