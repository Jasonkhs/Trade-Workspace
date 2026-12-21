"""由输入事件驱动的回放时钟。缺少跨事件顺序时保留歧义，拒绝猜测。"""

from __future__ import annotations

from copy import deepcopy
from itertools import groupby

from .common import fingerprint, instant, stamp

EVENT_TYPES = {"quote", "fill", "canceled", "expired", "mark", "match", "funding"}


class AmbiguousEvents(ValueError):
    """同一时刻多个事件必须给出明确且不重复的先后证据。"""

    def __init__(self, at: str, events: list[dict]):
        self.at = at
        self.events = deepcopy(events)
        kinds = "、".join(event["kind"] for event in events)
        super().__init__(f"{at} 的 {kinds} 缺乏确定先后，停止推进并保留原事件")


def order_events(events: list[dict]) -> list[dict]:
    if not isinstance(events, list):
        raise ValueError("事件脚本须为列表")
    event_ids = {}
    settlements = set()
    prepared = []
    for index, item in enumerate(events):
        if not isinstance(item, dict) or item.get("kind") not in EVENT_TYPES:
            raise ValueError(f"未知回放事件，索引 {index}")
        event = deepcopy(item)
        event["at"] = stamp(event["at"])
        event_id = event.setdefault("event_id", f"E{index + 1}")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("事件号不能为空")
        if event_id in event_ids:
            if fingerprint(event) != event_ids[event_id]:
                raise ValueError(f"事件号 {event_id} 的内容冲突")
            continue
        event_ids[event_id] = fingerprint(event)
        if event["kind"] == "funding":
            key = (event["instrument_id"], event["at"])
            if key in settlements:
                raise ValueError("同一产品、同一时刻的结算只能选择一个来源")
            settlements.add(key)
        if "sequence" in event and (
            type(event["sequence"]) is not int or event["sequence"] < 0
        ):
            raise ValueError("市场顺序须为非负整数")
        prepared.append(event)
    result = []
    for at, items in groupby(
        sorted(prepared, key=lambda e: instant(e["at"])), key=lambda e: e["at"]
    ):
        group = list(items)
        if len(group) > 1:
            sequence = [e.get("sequence") for e in group]
            if None in sequence or len(set(sequence)) != len(sequence):
                raise AmbiguousEvents(at, group)
            group.sort(key=lambda row: row["sequence"])
        result.extend(group)
    return result
