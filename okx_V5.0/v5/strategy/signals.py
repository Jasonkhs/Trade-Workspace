"""M03 可解释的 BTC 小时信号，零目标、保持和缺证分开处理。"""

from __future__ import annotations

from datetime import timedelta

from v5.data.contracts import (
    HOUR,
    SPOT,
    check_header,
    digest,
    finite,
    header,
    instant,
    instruments,
    money,
    positive,
    stamp,
    text,
)


def ema_direction(values, *, fast=12, slow=48, deadband=0.0):
    """复用 V4.2 的单窗算法，慢线预热后只取正向信号，等于阈值时空仓。"""
    if (
        positive(fast, "fast") >= positive(slow, "slow")
        or finite(deadband, "deadband") < 0
    ):
        raise ValueError("均线窗口或阈值不合法")
    if len(values) < slow:
        return None
    window = [float(money(x, "close", above_zero=True)) for x in values[-slow:]]

    def ema(span):
        alpha = 2.0 / (span + 1)
        current = window[0]
        for value in window[1:]:
            current = (1 - alpha) * current + alpha * value
        return current

    return int(ema(fast) / ema(slow) - 1 > deadband)


def _signal_result(status, reason, signal=None):
    return {"status": status, "signal": signal, "reasons": [reason] if reason else []}


def generate_signals(
    market,
    features,
    as_of,
    *,
    direction,
    stop_price,
    mode="target",
    generated_at=None,
    available_at=None,
    valid_until=None,
    strategy_version="supplied-v1",
    strength=1.0,
    confidence=1.0,
):
    """仅从明确的 target 产生可供规划的观点。输出不包含订单数量。"""
    at = instant(as_of)
    generated = instant(generated_at) if generated_at is not None else at
    published = instant(available_at) if available_at is not None else generated
    if not at <= generated <= published:
        raise ValueError("策略发布早于输入截止或产生时间")
    if mode not in ("target", "hold", "missing"):
        raise ValueError("未登记的信号语义")
    if mode == "missing":
        return _signal_result("NO_NEW_DECISION", "MISSING_VIEW")
    if (
        not 0 <= finite(confidence, "confidence") <= 1
        or not 0 <= finite(strength, "signal_strength") <= 1
    ):
        raise ValueError("置信度或信号强度超出 [0,1]")
    try:
        for item in (market, features):
            check_header(item, at=at)
        ident = market["instrument_id"]
        instruments([ident])
        if features["instrument_id"] != ident:
            raise ValueError("标的不同")
        if features["lookback_definition"]["timeframe"] != "1h":
            raise ValueError("禁止将其他频率特征直接交给小时策略")
        if (
            any(x != "valid" for x in features["field_status"].values())
            or not features["values"]
        ):
            raise ValueError("缺少必要特征")
        if any(x is None for x in features["values"].values()):
            raise ValueError("必要特征为空")
        if any(
            instant(v) > instant(market["as_of"])
            for v in market["field_available_at"].values()
        ):
            raise ValueError("行情字段在输入截止后才发布")
        deadlines = [instant(x["valid_until"]) for x in (market, features)]
        if valid_until is not None:
            deadlines.append(instant(valid_until))
        deadline = min(deadlines)
        if published >= deadline:
            raise ValueError("信号发布前已失效")
        if mode == "hold":
            return _signal_result("HOLD", "KEEP_POSITION")
        if type(direction) is not int or direction not in (-1, 0, 1):
            raise ValueError("direction 须为 -1、0 或 1")
        if direction == -1 and ident == SPOT:
            raise ValueError("现货禁止裸卖空")
        field = "ask_price" if direction == 1 else "bid_price"
        if field not in market["field_available_at"]:
            raise ValueError("交易参考价缺可得时间")
        entry = money(market[field], field, above_zero=True)
        if direction:
            stop = money(stop_price, "stop_price", above_zero=True)
            if direction * (entry - stop) <= 0:
                raise ValueError("止损方向错误")
        trade_plan = {
            ident: {
                "entry_price": str(entry) if direction else None,
                "stop_price": stop_price if direction else None,
                "exit_signal": direction == 0,
            }
        }
    except (KeyError, ValueError, TypeError) as exc:
        return _signal_result("NO_NEW_DECISION", str(exc))
    versions = {
        "market": digest(market),
        "features": digest(features),
        "strategy": text(strategy_version, "strategy_version"),
    }
    result = {
        **header(at, generated, deadline, versions),
        "available_at": stamp(published),
        "instrument_id": ident,
        "direction": direction,
        "signal_strength": strength if direction else 0.0,
        "confidence": confidence,
        "holding_horizon": "1h",
        "strategy_version": strategy_version,
        "trade_plan": trade_plan,
    }
    return _signal_result("TARGET", None, result)


def history_view(bars, as_of, *, fast=12, slow=48, deadband=0.0):
    """按可得修订重算一个固定的现货窗口，对缺口不做前值填充。"""
    cutoff = instant(as_of)
    end = cutoff.replace(minute=0, second=0, microsecond=0)
    selected = {}
    for row in bars:
        if row.get("available_at") is None or instant(row["available_at"]) > cutoff:
            continue
        when = instant(row["close_time"])
        if (
            not end - slow * HOUR < when <= end
            or row["instrument_id"] != SPOT
            or row["price_type"] != "trade"
        ):
            continue
        if row["is_final"] is not True or row["quality_status"] not in (
            "valid",
            "invalid",
        ):
            continue
        previous = selected.get(when)
        if not previous or row["revision_seq"] > previous["revision_seq"]:
            selected[when] = row
        elif (
            previous["revision_seq"] == row["revision_seq"]
            and previous["version_id"] != row["version_id"]
        ):
            raise ValueError("同一小时出现冲突行情")
    keys = [end - i * HOUR for i in range(slow - 1, -1, -1)]
    revoked = [
        stamp(t)
        for t in keys
        if t in selected and selected[t]["quality_status"] == "invalid"
    ]
    missing = [
        stamp(t)
        for t in keys
        if t not in selected or selected[t]["quality_status"] == "invalid"
    ]
    inputs = [selected[t]["version_id"] for t in keys if t in selected]
    direction = (
        None
        if missing
        else ema_direction(
            [selected[t]["close"] for t in keys],
            fast=fast,
            slow=slow,
            deadband=deadband,
        )
    )
    metadata = {
        "as_of": stamp(cutoff),
        "window": slow,
        "fast": fast,
        "deadband": deadband,
        "inputs": inputs,
        "missing": missing,
        "direction": direction,
        "strategy_version": "okx-v41-ema-windowed-v5",
        "status": "NO_NEW_DECISION" if missing else "TARGET",
        "reasons": ["HISTORY_REVOKED"]
        if revoked
        else ["HISTORY_GAP_OR_WARMUP"]
        if missing
        else [],
    }
    return {**metadata, "content_hash": digest(metadata)}


def ema_signal(
    engine, market, features, as_of, *, stop_fraction, fast=12, slow=48, deadband=0.0
):
    cutoff = instant(as_of)
    end = cutoff.replace(minute=0, second=0, microsecond=0)
    bars = engine.get_bars([SPOT], "1h", end - slow * HOUR, end, cutoff)
    metadata = history_view(bars, cutoff, fast=fast, slow=slow, deadband=deadband)
    if metadata["direction"] is None:
        return {
            **_signal_result("NO_NEW_DECISION", "HISTORY_GAP_OR_WARMUP"),
            "history": metadata,
        }
    fraction = money(stop_fraction, "stop_fraction", above_zero=True)
    if fraction >= 1:
        raise ValueError("stop_fraction 须小于 1")
    if market.get("ask_price") is None:
        return {**_signal_result("NO_NEW_DECISION", "MISSING_ASK"), "history": metadata}
    stop = str(
        money(market["ask_price"], "ask_price", above_zero=True) * (1 - fraction)
    )
    result = generate_signals(
        market,
        features,
        as_of,
        direction=metadata["direction"],
        stop_price=stop,
        strategy_version=metadata["strategy_version"],
        valid_until=cutoff + timedelta(hours=1),
    )
    if result["signal"]:
        result["signal"]["source_versions"]["ema_history"] = metadata["content_hash"]
    return {**result, "history": metadata}
