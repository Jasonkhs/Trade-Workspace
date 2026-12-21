"""检查回放范围，固定合成假设与代码版本，禁止把用户输入当连接配置。"""

from __future__ import annotations

import hashlib
import json
import platform
import re
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from v5 import __version__

from .common import (
    PERP,
    SPOT,
    ZERO,
    fingerprint,
    instant,
    number,
    require_product,
    wire,
)
from .venue import SimulatedVenue

ROOT = Path(__file__).resolve().parents[2]
CHAPTER_PATH = ROOT / "examples" / "chapter08.json"
ACCOUNT_ID = "sim-A"
MODES = ("replay", "paper", "shadow")
FAULTS = (
    "none",
    "reject",
    "timeout",
    "duplicate",
    "revision",
    "changed-account",
    "missing-fill",
    "no-quote",
    "protection-gap",
    "funding-sign",
    "heartbeat-loss",
    "clock-drift",
    "venue-reject",
)
ROUND_KEYS = {
    "close_time",
    "instrument_id",
    "price",
    "stop_price",
    "direction",
    "demand",
    "mode",
    "revision_price",
    "include_quote",
    "expected_return",
    "expected_return_se",
    "volatility",
}
EVENT_KEYS = {
    "fill": {"order", "price", "quantity"},
    "match": {"order", "decision_id", "quantity"},
    "canceled": {"order"},
    "expired": {"order"},
    "quote": {"instrument_id", "version", "valid_until", "bids", "asks"},
    "mark": {"instrument_id", "price", "execution_price", "quantity"},
    "funding": {
        "instrument_id",
        "mark_price",
        "funding_rate",
        "funding_interval_hours",
        "version",
    },
}
# 名单显式受限。已批准的环境、风控动作或通知渠道不从离线输入开启。
OVERRIDES = {
    "portfolio_budget",
    "asset_budget",
    "daily_budget",
    "order_risk_fraction",
    "gross_limit",
    "net_limit",
    "concentration_limit",
    "max_drawdown",
    "order_notional_limit",
    "margin_buffer",
    "max_slippage_bps",
    "leg_budget",
    "depth",
    "stress_per_btc",
    "max_market_age_seconds",
    "intent_ttl_seconds",
    "review_ttl_seconds",
    "max_orders",
    "max_window_notional",
}


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def code_version() -> dict:
    paths = [ROOT / "run.py", *sorted((ROOT / "v5").rglob("*.py"))]
    versions = {path.relative_to(ROOT).as_posix(): file_hash(path) for path in paths}
    return {
        "code_commit": fingerprint(versions),
        "sources": versions,
        "python": platform.python_version(),
    }


def _known(value: dict, allowed: set, name: str):
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(f"{name} 存在未登记字段或格式错误")


def _unique_keys(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("输入含重复 JSON 字段")
        result[key] = value
    return result


def read_json(path: Path) -> dict:
    if path.suffix.lower() != ".json" or not path.is_file():
        raise ValueError("仅支持本地 JSON 文件")
    with path.open("r", encoding="utf-8-sig") as stream:
        result = json.load(stream, object_pairs_hook=_unique_keys)
    if not isinstance(result, dict):
        raise ValueError("输入必须是 JSON 对象")
    fingerprint(result)
    return result


def _short_name(value: str, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[\w\u4e00-\u9fff:. ·/+\-]{1,100}", value
    ):
        raise ValueError(f"{name} 须为普通名称")
    return value


def _round(item: dict) -> None:
    _known(item, ROUND_KEYS, "小时输入")
    moment = instant(item["close_time"])
    if moment.minute or moment.second or moment.microsecond:
        raise ValueError("决策必须以 UTC 整点收盘为锚点")
    product = require_product(item["instrument_id"])
    number(item["price"], positive=True)
    direction = item["direction"]
    if type(direction) is not int or direction not in (-1, 0, 1):
        raise ValueError("观点方向必须为 -1、0 或 1")
    if item.get("mode", "target") not in ("target", "hold", "missing"):
        raise ValueError("未登记的观点类型")
    demand = number(item["demand"])
    if item.get("mode", "target") == "target":
        if (direction == 0 and demand != ZERO) or (
            direction != 0 and demand * direction <= 0
        ):
            raise ValueError("逐轮目标总量与信号方向不符")
        if product == SPOT and demand < ZERO:
            raise ValueError("不能给现金现货分配负目标")
    if item.get("stop_price") is not None:
        number(item["stop_price"], positive=True)
    elif direction and item.get("mode", "target") == "target":
        raise ValueError("新增需求须给出保护价格")
    if item.get("revision_price") is not None:
        number(item["revision_price"], positive=True)
    if type(item.get("include_quote", True)) is not bool:
        raise ValueError("报价选项须为布尔值")
    for key in ("expected_return", "expected_return_se", "volatility"):
        if key in item and type(item[key]) not in (int, float):
            raise ValueError("预测统计量须为数值")


def _validate_event(event: dict) -> None:
    if not isinstance(event, dict) or event.get("kind") not in EVENT_KEYS:
        raise ValueError("未登记的市场事件")
    kind = event["kind"]
    _known(event, {"at", "kind", "sequence", "event_id"} | EVENT_KEYS[kind], "市场事件")
    instant(event["at"])
    if "event_id" in event:
        _short_name(event["event_id"], "事件号")
    if "version" in event:
        _short_name(event["version"], "版本")
    if kind == "match" and "decision_id" in event:
        if (
            "order" in event
            or not isinstance(event["decision_id"], str)
            or not re.fullmatch("D[1-9][0-9]*", event["decision_id"])
        ):
            raise ValueError("撮合应唯一引用 D1 等决策编号或实际投递序号")
    elif "order" in EVENT_KEYS[kind] and (
        type(event["order"]) is not int or event["order"] <= 0
    ):
        raise ValueError("脚本按模拟投递次序从 1 引用原单")
    if "instrument_id" in EVENT_KEYS[kind]:
        require_product(event["instrument_id"])
    for key in ("quantity", "price", "execution_price", "mark_price"):
        if key in event:
            number(event[key], positive=True)
    if kind == "funding":
        number(event["funding_rate"])
        if (
            type(event.get("funding_interval_hours")) is not int
            or event["funding_interval_hours"] <= 0
        ):
            raise ValueError("缺失有效结算间隔")


def validate_scenario(scenario: dict) -> None:
    from .book import DepthBook

    _known(
        scenario,
        {
            "format",
            "label",
            "initial",
            "execution",
            "rounds",
            "events",
            "actions",
            "limits",
            "ema",
        },
        "场景",
    )
    if scenario.get("format") != "v5.replay/1":
        raise ValueError("不支持的场景版本")
    _short_name(scenario["label"], "场景名称")
    _known(
        scenario["initial"],
        {
            "cash",
            "collateral",
            "multiplier",
            "leverage",
            "maintenance_rate",
            "fee_rate",
            "marks",
            "protection_enabled",
        },
        "合成账户",
    )
    initial = scenario["initial"]
    if number(initial["multiplier"]) != number("0.001") or number(
        initial["maintenance_rate"]
    ) != number("0.005"):
        raise ValueError("场景的合约规格须与 M02 合成规则一致")
    if number(initial["cash"]) + number(initial["collateral"]) <= ZERO:
        raise ValueError("期初净值必须为正")
    _known(scenario["execution"], {"arrival_delay_ms", "acknowledgment_ms"}, "撮合延迟")
    _known(scenario.get("limits", {}), OVERRIDES, "合成额度")
    for key, value in scenario.get("limits", {}).items():
        if key in ("leg_budget", "depth", "stress_per_btc"):
            _known(value, {SPOT, PERP}, "分腿额度")
            for amount in value.values():
                number(amount, nonnegative=True)
        elif key in (
            "max_market_age_seconds",
            "intent_ttl_seconds",
            "review_ttl_seconds",
            "max_orders",
        ):
            if type(value) is not int or value <= 0:
                raise ValueError("时效与次数须为正整数")
        else:
            number(value, nonnegative=True)
    for key in ("rounds", "events", "actions"):
        if not isinstance(scenario[key], list):
            raise ValueError("逐时输入、事件和操作必须按列表提供")
    if not scenario["rounds"]:
        raise ValueError("至少需要一轮小时决策")
    if "ema" in scenario:
        options = scenario["ema"]
        _known(
            options, {"delay_seconds", "allow_estimated", "confirmed_only"}, "归档时点"
        )
        if any(
            type(options.get(k)) is not bool
            for k in ("allow_estimated", "confirmed_only")
        ):
            raise ValueError("必须声明归档确认前提及是否接受估计时点")
        if (
            type(options.get("delay_seconds")) is not int
            or not 0 < options["delay_seconds"] < 3600
        ):
            raise ValueError("CSV 可见延迟须在 1 至 3599 秒之间")
    previous = None
    for item in scenario["rounds"]:
        if "ema" in scenario:
            if (
                not isinstance(item, dict)
                or item.get("instrument_id") != SPOT
                or {"mode", "direction"} & set(item)
            ):
                raise ValueError("归档均线仅用于 BTC 现货，不可手工输入方向或观点类型")
            # 这里只查多头需求与保护价。实际方向由递交时已可得的窗口计算。
            _round({**item, "direction": 1})
        else:
            _round(item)
        current = instant(item["close_time"])
        if previous and current <= previous:
            raise ValueError("每个小时只允许一次决策，必须按时序提供")
        previous = current
    for event in scenario["events"]:
        _validate_event(event)
        if event["kind"] == "quote":
            DepthBook().publish(event)
    for action in scenario["actions"]:
        _known(action, {"at", "kind", "order"}, "操作")
        if (
            action["kind"] not in ("query", "cancel")
            or type(action["order"]) is not int
            or action["order"] <= 0
        ):
            raise ValueError("动作仅允许按原始编号补查、申请撤销")
        instant(action["at"])


def new_run(
    scenario_path: str | Path | None,
    *,
    mode: str,
    fault: str,
    history: str | Path | None = None,
    restoring: bool = False,
) -> tuple[dict, SimulatedVenue]:
    from v5.trading import synthetic_limits

    if mode not in MODES or fault not in FAULTS:
        raise ValueError("未登记的离线模式或故障")
    path = Path(scenario_path or CHAPTER_PATH)
    if path.drive.startswith("\\\\") or path.suffix.lower() != ".json":
        raise ValueError("仅支持本地 JSON 文件")
    path = path.resolve()
    if path.drive.startswith("\\\\") or not path.is_file():
        raise ValueError("仅支持本地 JSON 文件")
    before = file_hash(path)
    scenario = read_json(path)
    validate_scenario(scenario)
    if ("ema" in scenario) != (history is not None):
        raise ValueError("归档回放必须同时指定 ema 场景与 --history 本地小时行情")
    if file_hash(path) != before:
        raise ValueError("读取场景时文件内容发生改变")
    initial = scenario["initial"]
    limits = synthetic_limits(
        leverage_setting=initial["leverage"], **scenario.get("limits", {})
    )
    execution = deepcopy(scenario["execution"])
    if fault == "timeout":
        execution.update(drop_ack=True, empty_queries=1)
    if fault == "venue-reject":
        execution["reject_order"] = True
    if fault == "protection-gap":
        initial["protection_enabled"] = False
    if fault == "no-quote":
        for item in scenario["rounds"]:
            item["include_quote"] = False
    if fault == "revision":
        item = scenario["rounds"][0]
        item["revision_price"] = wire(number(item["price"]) + 1)
    venue = SimulatedVenue(
        account_id=ACCOUNT_ID,
        run_id=uuid4().hex,
        initial=initial,
        events=scenario["events"],
        **execution,
    )
    if history is not None:
        from .archive import archive_spec

        scenario["archive"] = archive_spec(
            history, scenario, run_id=venue.run_id, restoring=restoring
        )
    inputs = {"scenario": scenario, "mode": mode, "fault": fault, "limits": limits}
    manifest = {
        **venue.scope,
        "version": __version__,
        **code_version(),
        "config_hash": fingerprint(
            {
                "mode": mode,
                "fault": fault,
                "execution": execution,
                "limits": limits,
                "ema": scenario.get("ema"),
            }
        ),
        "input_fingerprint": fingerprint(inputs),
        "venue_manifest_id": venue.manifest_id,
        **inputs,
        "source_file": str(path),
        "source_sha256": before,
        "schema_version": "1.0",
        "timezone": "UTC",
        "universe": sorted({item["instrument_id"] for item in scenario["rounds"]}),
        "assumptions": [
            "独立合成账户及报价、规格、成本、风险、保护与预算，仅用于软件演练。",
            "按显式脚本或指定盘口消耗成交量，未建模排队、真实时延和强平。",
            "数量需求独立输入。初始标记价、后续标记事件和结算事件均为模拟输入。",
            "策略未获终审，账户权限未批准。无外部写入。",
        ],
        "random_seed": None,
    }
    if history is not None:
        manifest["assumptions"].extend(
            [
                "归档只产生 BTC 现货 EMA(12,48) 方向。仅限已见开发段，不能据此推断真实交易收益。",
                "每轮 T 采用 T 前 1 毫秒可得、截至 T−1 小时收盘的最近 48 根完整小时线。",
                "交易时段的市场截面、标记价、报价、成交条件、预测与风险均来自单列合成输入。",
            ]
        )
    return manifest, venue
