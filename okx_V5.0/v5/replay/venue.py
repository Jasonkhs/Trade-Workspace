"""M08 仅离线模拟端。委托由 M06 提交，之后的市场事件由回放时钟推进。"""

from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from .account import (
    account_view,
    cost_summary,
    funding_settlement,
    held,
    new_wallet,
    post_fill,
    protection_for,
)
from .book import DepthBook, validate_quantity
from .clock import order_events
from .common import (
    ACTIVE,
    VERSION,
    ZERO,
    direction,
    fingerprint,
    header,
    instant,
    number,
    require_product,
    stamp,
    wire,
    write_once,
)


def _check_id(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError("标识必须是非空短文本")
    return value


def _delay(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 86_400_000:
        raise ValueError("延迟须为 0 至 86400000 毫秒之间的整数")
    return value


class SimulatedVenue:
    """一个运行独享一份账户、订单空间与盘口，不向外部发送任何数据。"""

    offline = True
    environment = "offline"

    def __init__(
        self,
        *,
        account_id: str,
        run_id: str,
        initial: dict,
        events: list[dict],
        arrival_delay_ms: int = 0,
        acknowledgment_ms: int = 0,
        drop_ack: bool = False,
        reject_order: bool = False,
        empty_queries: int = 0,
        drop_cancel_ack: bool = False,
    ):
        self.account_id = _check_id(account_id)
        self.run_id = _check_id(run_id)
        self.scope = {
            "environment": "offline",
            "account_id": account_id,
            "run_id": run_id,
        }
        self.wallet = new_wallet(**deepcopy(initial))
        self.events = order_events(events)
        if any(type(v) is not bool for v in (drop_ack, reject_order, drop_cancel_ack)):
            raise ValueError("故障开关须为明确布尔值")
        if type(empty_queries) is not int or empty_queries < 0:
            raise ValueError("缺失查询次数须为非负整数")
        self.config = {
            "initial": deepcopy(initial),
            "events": self.events,
            "arrival_delay_ms": _delay(arrival_delay_ms),
            "acknowledgment_ms": _delay(acknowledgment_ms),
            "drop_ack": drop_ack,
            "reject_order": reject_order,
            "empty_queries": empty_queries,
            "drop_cancel_ack": drop_cancel_ack,
        }
        self.manifest_id = fingerprint(
            {"scope": self.scope, "config": self.config, "version": VERSION}
        )
        self.orders: dict[str, dict] = {}
        self.clients: list[str] = []
        self.calls = {"send": 0, "query": 0, "cancel": 0}
        self.requests: list[dict] = []
        self.book = DepthBook()
        self.now: str | None = None
        self.cursor = 0
        self.exchange_sequence = 0
        self.timeline: list[dict] = []
        self.protection_waiting: dict[str, str] = {}

    def _check_time(self, value: str) -> str:
        at = stamp(value)
        if self.now is not None and instant(at) < instant(self.now):
            raise ValueError("不能读取未来发生后的旧账户或倒拨市场时钟")
        if self.cursor < len(self.events) and instant(
            self.events[self.cursor]["at"]
        ) <= instant(at):
            raise ValueError("须先推进已发生的市场事件，再查询或投递")
        return at

    def _scope(self, request: dict) -> str:
        if not isinstance(request, dict) or any(
            request.get(k) != v for k, v in self.scope.items()
        ):
            raise ValueError("请求不属于当前离线账户和运行")
        require_product(request.get("instrument_id"))
        return _check_id(request.get("client_order_id"))

    def _record(self, kind: str, client: str, at: str, digest: str) -> None:
        self.calls[kind] += 1
        self.requests.append(
            {"kind": kind, "client_order_id": client, "at": at, "fingerprint": digest}
        )
        self.now = at

    def _request(self, request: dict) -> tuple[str, dict]:
        client = self._scope(request)
        intent = request.get("intent")
        if (
            not isinstance(intent, dict)
            or intent.get("client_order_id") != client
            or (intent.get("instrument_id") != request["instrument_id"])
        ):
            raise ValueError("意图与委托身份不同")
        if (
            intent.get("schema_version") != "1.0"
            or intent.get("quality_status") != "valid"
        ):
            raise ValueError("模拟端仅接受有效的 v1.0 意图")
        _check_id(intent.get("order_intent_id"))
        _check_id(intent.get("decision_id"))
        direction(intent["side"])
        quantity = number(intent["quantity"], positive=True)
        validate_quantity(intent["instrument_id"], quantity)
        if intent.get("time_in_force") not in ("gtc", "ioc", "fok"):
            raise ValueError("未知订单有效方式")
        if type(intent.get("reduce_only")) is not bool:
            raise ValueError("缺失只减仓标记")
        if intent.get("price_limit") is not None:
            number(intent["price_limit"], positive=True)
        trade_plan = request.get("trade_plan")
        if trade_plan is None:
            trade_plan = {}
        if not isinstance(trade_plan, dict):
            raise ValueError("交易计划须为对象")
        if intent.get("max_slippage_bps") is not None:
            number(str(intent["max_slippage_bps"]), nonnegative=True)
            if trade_plan.get("entry_price") is None:
                raise ValueError("提供滑点上限时必须同时提供正的入场参考价")
        for field in ("entry_price", "stop_price"):
            if trade_plan.get(field) is not None:
                number(trade_plan[field], positive=True)
        return client, intent

    def _report(
        self, order: dict, at: str, status: str, fills: list | None = None
    ) -> dict:
        intent = order["intent"]
        cumulative = number(order["filled"])
        average = wire(number(order["value"]) / cumulative) if cumulative else None
        update = {
            **header(at),
            "order_id": order["order_id"],
            "client_order_id": intent["client_order_id"],
            "order_intent_id": intent["order_intent_id"],
            "status": status,
            "filled_quantity": wire(cumulative),
            "avg_fill_price": average,
            "event_time": at,
            "received_at": at,
            "exchange_sequence": self.exchange_sequence + 1,
        }
        report = {
            **self.scope,
            "update": update,
            "fills": fills or [],
            "protection": deepcopy(self.wallet["protection"]),
        }
        self.exchange_sequence += 1
        order["reports"].append(report)
        order["status"] = status
        return report

    def send_order(self, request: dict) -> dict:
        """重复的客户号只能取回原进度。已送达但丢回执时不得另建委托。"""
        client, intent = self._request(request)
        digest = fingerprint(request)
        existing = self.orders.get(client)
        if existing is not None:
            if existing["request_fingerprint"] != digest:
                raise ValueError("客户号相同但请求内容不同")
            return deepcopy(existing["reports"][-1])
        at = self._check_time(request["send_at"])
        if not (
            instant(intent["created_at"])
            <= instant(at)
            < instant(intent["valid_until"])
        ):
            raise ValueError("不得投递尚未生效或已过期意图")
        if instant(intent["available_at"]) > instant(at):
            raise ValueError("不可提前读取订单")
        # 网关确认与市场可成交时刻分开，后者可受传输或执行队列延迟。
        ack = self._check_time(stamp(at, milliseconds=self.config["acknowledgment_ms"]))
        arrives = stamp(
            at,
            milliseconds=max(
                self.config["arrival_delay_ms"], self.config["acknowledgment_ms"]
            ),
        )
        order = {
            "order_id": f"O{len(self.clients) + 1}",
            "request_fingerprint": digest,
            "intent": deepcopy(intent),
            "trade_plan": deepcopy(request.get("trade_plan") or {}),
            "send_at": at,
            "arrives_at": arrives,
            "filled": "0",
            "value": "0",
            "cancel_pending": False,
            "reports": [],
        }
        self._record("send", client, at, digest)
        self.orders[client] = order
        self.clients.append(client)
        self.now = ack
        report = self._report(
            order, ack, "rejected" if self.config["reject_order"] else "new"
        )
        if self.config["drop_ack"]:
            raise TimeoutError("模拟网关已记录客户号但受理回执丢失")
        return deepcopy(report)

    def _reference(self, ref: dict, kind: str) -> dict | None:
        client = self._scope(ref)
        at = self._check_time(ref["send_at"])
        order = self.orders.get(client)
        if order and (
            ref["instrument_id"] != order["intent"]["instrument_id"]
            or ref.get("order_id") not in (None, order["order_id"])
        ):
            raise ValueError("引用的产品或原订单号不一致")
        self._record(kind, client, at, fingerprint(ref))
        return order

    def cancel_order(self, ref: dict) -> dict | None:
        order = self._reference(ref, "cancel")
        if order is None:
            return None
        if order["status"] not in ACTIVE:
            return deepcopy(order["reports"][-1])
        order["cancel_pending"] = True
        if self.config["drop_cancel_ack"]:
            raise TimeoutError("模拟撤单回执丢失")
        return {"accepted": True}

    def query_order(self, ref: dict) -> list[dict] | None:
        order = self._reference(ref, "query")
        if not order or self.calls["query"] <= self.config["empty_queries"]:
            return None
        return deepcopy(order["reports"])

    def read_account(self, as_of: str, cursor: str | None = None) -> dict:
        """每次查询返回同一水位下的完整独立截面，当前实现无分页。"""
        if cursor is not None:
            raise ValueError("该模拟账户一次返回全量数据")
        self.now = self._check_time(as_of)
        watermark = self.cursor + len(self.requests)
        return {
            **self.scope,
            "as_of": self.now,
            "version": f"sim-{watermark}",
            "complete": True,
            "cursor": None,
            "watermark_before": watermark,
            "watermark_after": watermark,
            **account_view(self.wallet),
            "orders": [
                deepcopy(self.orders[client]["reports"][-1]["update"])
                for client in self.clients
            ],
        }

    def cost_attribution(self) -> dict:
        return cost_summary(self.wallet)

    def _identify(self, event: dict) -> dict | None:
        if event.get("kind") == "match" and "decision_id" in event:
            if "order" in event:
                raise ValueError("不能并用意图归属与投递序号")
            decision = _check_id(event["decision_id"])
            found = [
                order
                for order in self.orders.values()
                if order["intent"]["decision_id"] == decision
            ]
            if len(found) > 1:
                raise ValueError("本次决策有多张原单，请按投递序号引用")
            return found[0] if found else None
        ref = event["order"]
        if type(ref) is int and ref > 0:
            return (
                self.orders[self.clients[ref - 1]] if ref <= len(self.clients) else None
            )
        if isinstance(ref, str) and ref:
            return self.orders.get(ref)
        raise ValueError("事件必须引用有效的模拟订单序号或客户号")

    def _price_limit(self, order: dict) -> Decimal | None:
        intent = order["intent"]
        limit = (
            number(intent["price_limit"])
            if intent.get("price_limit") is not None
            else None
        )
        if intent.get("max_slippage_bps") is not None:
            reference = number(order["trade_plan"]["entry_price"], positive=True)
            sign = direction(intent["side"])
            band = reference * (
                1 + sign * number(str(intent["max_slippage_bps"])) / 10000
            )
            if limit is None or (band - limit) * sign < 0:
                limit = band
        return limit

    def _fill(
        self,
        order: dict,
        at: str,
        quantity: Decimal,
        price: Decimal,
        match: dict | None = None,
    ) -> dict:
        intent = order["intent"]
        limit = self._price_limit(order)
        if limit is not None and direction(intent["side"]) * (price - limit) > 0:
            raise ValueError("成交突破限价或滑点限制")
        cumulative = number(order["filled"]) + quantity
        if cumulative > number(intent["quantity"]):
            raise ValueError("成交量超过原始委托数量")
        fill = post_fill(
            self.wallet,
            at=at,
            order_id=order["order_id"],
            product=intent["instrument_id"],
            side=intent["side"],
            quantity=quantity,
            price=price,
            sequence=self.exchange_sequence + 1,
            reduce_only=intent["reduce_only"],
            stop_price=order["trade_plan"].get("stop_price"),
            reference=order["trade_plan"].get("entry_price"),
            match=match,
        )
        order["filled"] = wire(cumulative)
        order["value"] = wire(number(order["value"]) + quantity * price)
        status = (
            "filled" if cumulative == number(intent["quantity"]) else "partially_filled"
        )
        return self._report(order, at, status, [fill])

    def _order_event(self, event: dict) -> dict:
        at, kind = event["at"], event["kind"]
        order = self._identify(event)
        if order is None:
            return {"kind": "skipped", "reason": "未送达模拟端，无可执行委托"}
        if order["status"] not in ACTIVE:
            return {
                "kind": "skipped",
                "reason": "原单已终结",
                "order_id": order["order_id"],
            }
        if instant(at) < instant(order["arrives_at"]):
            raise ValueError("成交或终态早于到单")
        if kind == "canceled" and not order["cancel_pending"]:
            raise ValueError("缺少撤单请求证据")
        if kind in ("canceled", "expired"):
            order["cancel_pending"] = False
            return {"kind": "order", "reports": [self._report(order, at, kind)]}
        intent = order["intent"]
        remaining = number(intent["quantity"]) - number(order["filled"])
        tif = intent["time_in_force"]
        reports = []
        if kind == "fill":
            quantity = number(event["quantity"], positive=True)
            if tif == "fok" and quantity != remaining:
                raise ValueError("全成或撤委托不允许脚本部分成交")
            reports.append(
                self._fill(order, at, quantity, number(event["price"], positive=True))
            )
        elif kind == "match":
            allowed = remaining
            if "quantity" in event:
                if tif != "gtc":
                    raise ValueError("分时释放的撮合量仅适用于持续有效委托")
                allowed = min(remaining, number(event["quantity"], positive=True))
            matches = self.book.plan(
                intent["instrument_id"],
                intent["side"],
                allowed,
                at,
                price_limit=self._price_limit(order),
                tif=tif,
            )
            for match in matches:
                reports.append(
                    self._fill(
                        order,
                        at,
                        number(match["quantity"]),
                        number(match["price"]),
                        match,
                    )
                )
                self.book.consume(match)
        else:
            raise ValueError("未知订单事件，禁止按盘口尝试成交")
        if order["status"] in ACTIVE and tif in ("ioc", "fok"):
            reports.append(self._report(order, at, "canceled"))
        return {
            "kind": "order",
            "order_id": order["order_id"],
            "reports": reports,
            "unfilled": wire(number(intent["quantity"]) - number(order["filled"])),
            "source": "script" if kind == "fill" else "depth",
        }

    def _mark(self, event: dict) -> dict:
        product = require_product(event["instrument_id"])
        mark = number(event["price"], positive=True)
        self.wallet["marks"][product] = wire(mark)
        protection = protection_for(self.wallet, product)
        if not protection:
            self.protection_waiting.pop(product, None)
            return {"kind": "mark", "triggered": False}
        sign = direction(protection["side"])
        if self.protection_waiting.get(product) != protection["order_id"]:
            if sign * (mark - number(protection["trigger_price"])) < ZERO:
                return {"kind": "mark", "triggered": False}
            self.protection_waiting[product] = protection["order_id"]
        if event.get("execution_price") is None:
            return {
                "kind": "protection_pending",
                "reason": "已触发，待独立成交价证据",
                "instrument_id": product,
            }
        position = held(self.wallet, product)
        quantity = number(event.get("quantity", wire(abs(position))), positive=True)
        fill = post_fill(
            self.wallet,
            at=event["at"],
            order_id=protection["order_id"],
            product=product,
            side=protection["side"],
            quantity=quantity,
            price=number(event["execution_price"], positive=True),
            sequence=self.exchange_sequence + 1,
            reduce_only=True,
            stop_price=None,
            reference=protection["trigger_price"],
        )
        self.exchange_sequence += 1
        if held(self.wallet, product) == ZERO:
            self.protection_waiting.pop(product, None)
        return {
            "kind": "protection_fill",
            "fill": fill,
            "protection": deepcopy(self.wallet["protection"]),
        }

    def _apply(self, event: dict) -> dict:
        if event["kind"] == "quote":
            published = self.book.publish(event)
            return {
                "kind": "quote",
                "version": event["version"],
                "published": published,
            }
        if event["kind"] == "funding":
            # 把显式、可靠的脚本先后转换为统一的模拟端流水序号，保留原序号在清单。
            result = funding_settlement(self.wallet, event)
            if result["bill"] is not None:
                self.exchange_sequence += 1
                if "sequence" in event:
                    result["bill"]["exchange_sequence"] = self.exchange_sequence
            return result
        if event["kind"] == "mark":
            return self._mark(event)
        if event["kind"] in {"fill", "match", "canceled", "expired"}:
            return self._order_event(event)
        raise ValueError("未知回放事件")

    def _step(self, event: dict) -> dict:
        # 每条事件以同一副本核算。已发生的流水只追加，失败时截回本条之前的位置。
        wallet_before = self.wallet.copy()
        for key in ("marks", "protection"):
            wallet_before[key] = deepcopy(self.wallet[key])
        cursor_before = {
            key: len(self.wallet[key]) for key in ("fills", "costs", "funding")
        }
        order = (
            self._identify(event)
            if "order" in event or event["kind"] == "match"
            else None
        )
        order_before = deepcopy(order) if order is not None else None
        pending_before = dict(self.protection_waiting)
        sequence_before = self.exchange_sequence
        depth_key = None
        if event["kind"] == "match" and order:
            depth_key = self.book.latest.get(order["intent"]["instrument_id"])
        depth_before = deepcopy(self.book.remaining.get(depth_key))
        try:
            result = self._apply(event)
        except (ArithmeticError, ValueError, LookupError, TypeError):
            self.wallet = wallet_before
            for key, cursor in cursor_before.items():
                del self.wallet[key][cursor:]
            if order_before is not None:
                self.orders[order_before["intent"]["client_order_id"]] = order_before
            if depth_before is not None:
                self.book.remaining[depth_key] = depth_before
            self.protection_waiting = pending_before
            self.exchange_sequence = sequence_before
            raise
        self.now = event["at"]
        self.cursor += 1
        record = {"event_id": event["event_id"], "at": event["at"], **result}
        self.timeline.append(record)
        return deepcopy(record)

    def advance_until(self, at: str) -> list[dict]:
        """按可核实的时序推进模拟器，调用方须逐条交付返回的原始回报。"""
        until = stamp(at)
        if self.now is not None and instant(until) < instant(self.now):
            raise ValueError("不能回退市场时钟")
        result = []
        while self.cursor < len(self.events):
            event = self.events[self.cursor]
            if instant(event["at"]) > instant(until):
                break
            result.append(self._step(event))
        self.now = until
        return result

    def checkpoint(self, path: str | Path) -> str:
        """序列化剩余事件、订单、账户、深度和模拟故障进度。不允许覆盖旧检查点。"""
        if (
            fingerprint(
                {"scope": self.scope, "config": self.config, "version": VERSION}
            )
            != self.manifest_id
        ):
            raise ValueError("输入清单在运行中被修改")
        payload = {
            "version": VERSION,
            "scope": self.scope,
            "manifest_id": self.manifest_id,
            "config": self.config,
            "cursor": self.cursor,
            "now": self.now,
            "wallet": self.wallet,
            "book": vars(self.book),
            "requests": self.requests,
            "calls": self.calls,
            "orders": self.orders,
            "clients": self.clients,
            "timeline": self.timeline,
            "exchange_sequence": self.exchange_sequence,
            "protection_waiting": self.protection_waiting,
            "random_state": None,
        }
        digest = fingerprint(payload)
        write_once(path, {"state": payload, "sha256": digest})
        return digest

    def _check_market_prefix(self) -> None:
        """仅重建既有盘口和消耗记录，不重新发送或结算任何订单。"""
        if (
            type(self.cursor) is not int
            or self.cursor != len(self.timeline)
            or not 0 <= self.cursor <= len(self.events)
        ):
            raise ValueError("检查点事件位置不符")
        if self.now is not None:
            self._check_time(self.now)
        elif self.cursor:
            raise ValueError("检查点缺失市场时钟")
        expected = DepthBook()
        for event, record in zip(
            self.events[: self.cursor], self.timeline, strict=True
        ):
            if (
                event["event_id"] != record["event_id"]
                or event["at"] != record["at"]
                or instant(record["at"]) > instant(self.now)
            ):
                raise ValueError("检查点市场事件与时钟不一致")
            if event["kind"] == "quote":
                expected.publish(event)
            elif event["kind"] == "match":
                for report in record.get("reports", []):
                    for fill in report["fills"]:
                        matches = expected.plan(
                            fill["instrument_id"],
                            fill["side"],
                            number(fill["quantity"], positive=True),
                            event["at"],
                            price_limit=None,
                            tif="fok",
                        )
                        if len(matches) != 1 or number(matches[0]["price"]) != number(
                            fill["price"]
                        ):
                            raise ValueError("检查点成交与原始深度证据不符")
                        expected.consume(matches[0])
        if fingerprint(vars(expected)) != fingerprint(vars(self.book)):
            raise ValueError("检查点剩余盘口与已成交数量不符")

    @classmethod
    def restore(
        cls, path: str | Path, *, account_id: str, run_id: str, manifest_id: str
    ) -> SimulatedVenue:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        state = record["state"]
        if state["version"] != VERSION or fingerprint(state) != record["sha256"]:
            raise ValueError("模拟器检查点版本或内容指纹不匹配")
        venue = cls(account_id=account_id, run_id=run_id, **state["config"])
        if (
            venue.scope != state["scope"]
            or venue.manifest_id != state["manifest_id"]
            or venue.manifest_id != manifest_id
        ):
            raise ValueError("恢复账户、运行或输入清单不符")
        for key in (
            "cursor",
            "now",
            "wallet",
            "requests",
            "calls",
            "orders",
            "clients",
            "timeline",
            "exchange_sequence",
            "protection_waiting",
        ):
            setattr(venue, key, state[key])
        for key in ("history", "remaining", "latest"):
            setattr(venue.book, key, state["book"][key])
        venue._check_market_prefix()
        return venue
