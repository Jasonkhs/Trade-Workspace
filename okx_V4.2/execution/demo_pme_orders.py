"""将 BTC 仓位引擎的限价审批绑定到 OKX Demo 下单和止损。"""

from datetime import datetime, timezone
from decimal import Decimal
import time

from requests import HTTPError

from execution.okx_client import OKXAPIError
from position_engine.pme.contracts import Product, Side, Verdict


INSTRUMENT = "BTC-USDT-SWAP"
PLACE_ORDER = "/api/v5/trade/order"
ALGO_ORDER = "/api/v5/trade/order-algo"
ORDER_NOT_FOUND = "51603"
# 明确在接单前拒绝的响应：请求截止、鉴权时间戳、参数、余额。
DEFINITE_REJECTIONS = frozenset({"50036", "50102", "51000", "51008"})
READ_RETRY_DELAYS = (0, 0.2, 0.5, 1, 2)


class DemoEntryUncertain(RuntimeError):
    """提交或保护状态需要对账，调用方必须阻止后续新开仓。"""

    def __init__(self, client_order_id, message):
        self.client_order_id = client_order_id
        super().__init__(message)


def entry_client_order_id(intent):
    """使用审批内容产生可跨进程追查的 OKX 客户端订单编号。"""
    return "pme" + intent.digest[:29]


def _read_entry(client, client_order_id):
    try:
        rows = client.order(INSTRUMENT, cl_ord_id=client_order_id)
    except OKXAPIError as exc:
        if exc.code != ORDER_NOT_FOUND:
            raise
        return None
    if rows == []:
        return None
    if not isinstance(rows, list) or len(rows) != 1:
        raise RuntimeError("Demo 下单回查返回多条或非列表")
    return rows[0]


def _match_fields(row, expected, decimal_fields=()):
    for field, value in expected.items():
        actual = row[field]
        if field in decimal_fields:
            actual, value = Decimal(actual), Decimal(value)
        if actual != value:
            raise ValueError(f"Demo 回查字段不匹配：{field}")


def _read_stop(client, stop_client_id, payload):
    rows = client._request(
        "GET", ALGO_ORDER, params={"algoClOrdId": stop_client_id}, private=True
    )
    if not isinstance(rows, list) or len(rows) != 1 or not rows[0].get("algoId"):
        raise ValueError("Demo 未找到唯一的附带止损")
    stop = rows[0]
    if stop.get("reduceOnly") not in ("true", True):
        raise ValueError("Demo 止损未确认只减仓")
    attached = payload["attachAlgoOrds"][0]
    _match_fields(
        stop,
        {
            "algoClOrdId": stop_client_id,
            "instId": INSTRUMENT,
            "posSide": "net",
            "tdMode": "isolated",
            "side": "sell" if payload["side"] == "buy" else "buy",
            "sz": payload["sz"],
            "slTriggerPx": attached["slTriggerPx"],
            "slTriggerPxType": "mark",
            "slOrdPx": "-1",
            "state": "live",
        },
        ("sz", "slTriggerPx"),
    )
    return stop


def _flatten_verified_fill(client, entry, side):
    """只在交易所仓位与本笔可证实的成交一致时执行应急平仓。"""
    fill = Decimal(entry["accFillSz"])
    positions = [row for row in client.positions("SWAP") if Decimal(row["pos"]) != 0]
    if not positions:
        return
    expected_position = fill if side == "buy" else -fill
    if (
        len(positions) != 1
        or positions[0].get("instId") != INSTRUMENT
        or positions[0].get("mgnMode") != "isolated"
        or positions[0].get("posSide") != "net"
        or Decimal(positions[0]["pos"]) != expected_position
        or client.pending_orders("SWAP")
    ):
        raise RuntimeError("Demo 应急平仓前的交易所仓位或挂单无法核对")
    client.close_position(INSTRUMENT, mgn_mode="isolated", pos_side="net")
    if any(Decimal(row["pos"]) != 0 for row in client.positions("SWAP")):
        raise RuntimeError("Demo 应急平仓后还有未归零仓位")


def _reconcile(client, payload, known_entry=None, order_id=None):
    client_order_id = payload["clOrdId"]
    stop_client_id = payload["attachAlgoOrds"][0]["attachAlgoClOrdId"]
    verified_fill = None
    last_error = None
    for delay in READ_RETRY_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            entry = known_entry or _read_entry(client, client_order_id)
            if entry is None or not entry.get("ordId"):
                continue
            if order_id and order_id != entry["ordId"]:
                raise ValueError("Demo 确认与查询的订单号不符")
            _match_fields(
                entry,
                {
                    name: payload[name]
                    for name in (
                        "instId",
                        "clOrdId",
                        "ordType",
                        "posSide",
                        "tdMode",
                        "side",
                        "sz",
                        "px",
                    )
                },
                ("sz", "px"),
            )
            fill = Decimal(entry["accFillSz"])
            state = entry["state"]
            if not fill.is_finite() or not 0 <= fill <= Decimal(payload["sz"]):
                raise ValueError("Demo 返回的累计成交量无效")
            if state not in {"filled", "canceled"}:
                known_entry = None
                continue
            result = {
                "status": state,
                "ord_id": entry["ordId"],
                "cl_ord_id": client_order_id,
                "entry": entry,
            }
            if state == "canceled" and fill == 0:
                return result
            verified_fill = entry if fill > 0 else None
            if state != "filled" or fill != Decimal(payload["sz"]):
                raise ValueError("Demo FOK 出现非预期的部分成交")
            price = Decimal(entry["avgPx"])
            if (
                not price.is_finite()
                or price <= 0
                or (
                    price > Decimal(payload["px"])
                    if payload["side"] == "buy"
                    else price < Decimal(payload["px"])
                )
            ):
                raise ValueError("Demo 成交价超出审批价格")
            stop = _read_stop(client, stop_client_id, payload)
            return result | {"algo_id": stop["algoId"], "stop": stop}
        except Exception as exc:
            last_error = exc
    if verified_fill is not None:
        try:
            _flatten_verified_fill(client, verified_fill, payload["side"])
        except Exception as exc:
            raise DemoEntryUncertain(
                client_order_id, "Demo 成交或止损异常，应急平仓未核实"
            ) from exc
        raise DemoEntryUncertain(
            client_order_id, "Demo 成交或止损异常，已核实仓位为空，需检查残留条件单"
        ) from last_error
    raise DemoEntryUncertain(client_order_id, "Demo 下单结果未能核实") from last_error


def _epoch_ms(at):
    elapsed = at - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (
        elapsed.days * 86_400_000
        + elapsed.seconds * 1000
        + elapsed.microseconds // 1000
    )


def _single_order_row(rows):
    if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
        return rows[0]
    return {}


def _confirmed_rejection(rows, client_order_id, *, response_code="0"):
    """只接受明确拒绝本次请求且没有交易所订单编号的响应。"""
    row = _single_order_row(rows)
    if rows == [] and response_code in DEFINITE_REJECTIONS:
        code = response_code
    elif (
        row
        and response_code in DEFINITE_REJECTIONS | {"0", "1"}
        and row.get("ordId") == ""
        and row.get("clOrdId") in ("", client_order_id)
    ):
        code = row.get("sCode", "")
    else:
        return None
    if not isinstance(code, str) or code.split("_", 1)[0] not in DEFINITE_REJECTIONS:
        return None
    return {
        "status": "rejected",
        "ord_id": "",
        "cl_ord_id": client_order_id,
        "rejection_code": code,
    }


def _rejection_from_error(exc, client_order_id):
    if isinstance(exc, OKXAPIError):
        envelope = exc.payload
    elif isinstance(exc, HTTPError) and exc.response is not None:
        if not 400 <= exc.response.status_code < 500:
            return None
        try:
            envelope = exc.response.json()
        except ValueError:
            return None
    else:
        return None
    if not isinstance(envelope, dict) or not isinstance(envelope.get("code"), str):
        return None
    return _confirmed_rejection(
        envelope.get("data"), client_order_id, response_code=envelope["code"]
    )


def submit_approved_entry(client, intent, verdict, stop_price, now, *, tick_size):
    """提交审批后的全成或全撤限价单，回查成交与标记价止损。"""
    if getattr(client, "demo", None) is not True:
        raise ValueError("新开仓只允许 OKX Demo")
    if (
        verdict.verdict is not Verdict.ALLOW
        or verdict.order_digest != intent.digest
        or verdict.decision_id != intent.decision_id
        or verdict.order_intent_id != intent.order_intent_id
        or intent.product is not Product.PERP
        or intent.side not in (Side.BUY, Side.SELL)
        or intent.reduce_only is not False
    ):
        raise ValueError("Demo 下单需要与 BTC 永续开仓意图一致的有效审批")
    expires_at = min(intent.expires_at, verdict.expires_at)
    if not max(intent.created_at, verdict.approved_at) <= now < expires_at:
        raise ValueError("Demo 下单审批不在有效时段")
    decimals = (intent.limit_price, intent.quantity, stop_price, tick_size)
    if any(
        not isinstance(value, Decimal) or not value.is_finite() or value <= 0
        for value in decimals
    ):
        raise ValueError("Demo 下单数量、价格和价格步长必须为有限正数")
    if (
        stop_price % tick_size != 0
        or intent.limit_price % tick_size != 0
        or (
            stop_price >= intent.limit_price
            if intent.side is Side.BUY
            else stop_price <= intent.limit_price
        )
    ):
        raise ValueError("Demo 止损与审批限价的方向或价格精度无效")

    client_order_id = entry_client_order_id(intent)
    payload = {
        "instId": INSTRUMENT,
        "tdMode": "isolated",
        "posSide": "net",
        "ordType": "fok",
        "side": intent.side.value,
        "sz": format(intent.quantity, "f"),
        "px": format(intent.limit_price, "f"),
        "clOrdId": client_order_id,
        "stpMode": "cancel_taker",
        "attachAlgoOrds": [
            {
                "attachAlgoClOrdId": "sl" + intent.digest[:30],
                "slTriggerPx": format(stop_price, "f"),
                "slTriggerPxType": "mark",
                "slOrdPx": "-1",
            }
        ],
    }
    try:
        previous = _read_entry(client, client_order_id)
    except Exception as exc:
        raise DemoEntryUncertain(
            client_order_id, "Demo 无法确认订单是否已提交"
        ) from exc
    if previous is not None:
        return _reconcile(client, payload, known_entry=previous)
    deadline = _epoch_ms(expires_at)
    if deadline <= _epoch_ms(now):
        raise ValueError("Demo 下单审批在毫秒精度下已经到期")
    try:
        rows = client._request(
            "POST", PLACE_ORDER, body=payload, private=True, exp_time=deadline
        )
    except Exception as exc:
        rejection = _rejection_from_error(exc, client_order_id)
        if rejection is not None:
            return rejection
        # 无法确认请求是否被接受时只查询，避免重复发送。
        try:
            return _reconcile(client, payload)
        except DemoEntryUncertain as unresolved:
            raise unresolved from exc
    rejection = _confirmed_rejection(rows, client_order_id)
    if rejection is not None:
        return rejection
    confirmation = _single_order_row(rows)
    return _reconcile(client, payload, order_id=confirmation.get("ordId"))
