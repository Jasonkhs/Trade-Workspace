"""Normalize an OKX order's actual executions before accounting."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation


def _decimal(value, field, *, positive=False):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(f"invalid {field}") from exc
    if not number.is_finite() or (positive and number <= 0):
        raise ValueError(f"invalid {field}")
    return number


def capture_order_fills(client, inst_id, cl_ord_id, *, max_page_size=100):
    """Return one order and its complete recent fills, or reject incomplete data.

    Only USDT-settled swap executions are accepted. OKX reports fee as a
    signed account amount (negative for a charge), so fee_cost = -fee.
    """
    rows = client.order(inst_id, cl_ord_id=cl_ord_id)
    if len(rows) != 1:
        raise RuntimeError("order lookup must return exactly one order")
    order = rows[0]
    if order.get("instId") != inst_id or order.get("clOrdId") != cl_ord_id:
        raise RuntimeError("order identity mismatch")
    order_id = order.get("ordId")
    if not order_id:
        raise RuntimeError("order ID missing")
    cumulative = _decimal(order.get("accFillSz"), "accFillSz")
    if cumulative < 0:
        raise ValueError("negative accFillSz")
    raw = client.fills(inst_id, ord_id=order_id, limit=max_page_size)
    if len(raw) >= max_page_size:
        raise RuntimeError("fill page may be truncated; paginate before accounting")
    if cumulative > 0 and not raw:
        raw = client.fills_history(inst_id, ord_id=order_id, limit=max_page_size)
        if len(raw) >= max_page_size:
            raise RuntimeError("historical fill page may be truncated")
    fills = []
    seen = set()
    for item in raw:
        if item.get("ordId") != order_id or item.get("instId") != inst_id:
            raise RuntimeError("fill identity mismatch")
        # OKX V5 的真实成交回报用 billId 标识账单；兼容旧夹具的 fillId。
        fill_id = str(item.get("billId") or item.get("fillId") or item.get("tradeId") or "")
        if not fill_id or fill_id in seen:
            raise RuntimeError("missing or duplicate fill ID")
        seen.add(fill_id)
        if item.get("feeCcy") != "USDT":
            raise RuntimeError("non-USDT fee requires currency conversion")
        size = _decimal(item.get("fillSz"), "fillSz", positive=True)
        price = _decimal(item.get("fillPx"), "fillPx", positive=True)
        fee_cost = -_decimal(item.get("fee"), "fee")
        if item.get("side") not in {"buy", "sell"}:
            raise RuntimeError("invalid fill side")
        timestamp = item.get("ts")
        if not str(timestamp).isdigit():
            raise RuntimeError("invalid fill timestamp")
        fills.append({"fill_id": fill_id, "order_id": order_id,
                      "client_order_id": cl_ord_id, "instrument": inst_id,
                      "side": item["side"], "contracts": str(size),
                      "price": str(price), "fee_usdt": str(fee_cost),
                      "filled_at_ms": int(timestamp)})
    if sum((Decimal(row["contracts"]) for row in fills), Decimal("0")) != cumulative:
        raise RuntimeError("fill sizes do not reconcile to cumulative order fill")
    fills.sort(key=lambda row: (row["filled_at_ms"], row["fill_id"]))
    return order, fills
