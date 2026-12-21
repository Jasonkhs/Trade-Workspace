"""可重复生成并持久化的行情、特征和风险快照。"""

import math
from datetime import datetime
from decimal import Decimal
from statistics import covariance, stdev

from .contracts import HOUR, MARKET_FIELDS, SCHEMA_VERSION, digest, stamp

VERSION = "offline-1"


def header(as_of, published_at, rows, config):
    as_of, published_at = stamp(as_of), stamp(published_at)
    if published_at < as_of:
        raise ValueError("快照发布时间不能早于输入截止时间")
    inputs = []
    for row in sorted(
        {row["version_id"]: row for row in rows}.values(),
        key=lambda row: row["version_id"],
    ):
        inputs.append(
            {
                key: row.get(key)
                for key in (
                    "version_id",
                    "content_hash",
                    "available_at",
                    "availability_basis",
                    "availability_model_version",
                    "quality_status",
                    "data_version",
                )
            }
        )
    manifest = {"inputs": inputs, "config": config, "code_version": VERSION}
    return {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of,
        "generated_at": published_at,
        "available_at": published_at,
        "valid_until": None,
        "source_versions": {
            "data": sorted({row["data_version"] for row in rows}),
            "code": VERSION,
            "config": digest(config),
        },
        "input_manifest_id": digest(manifest),
        "input_manifest": manifest,
    }


def get_market_snapshot(
    engine,
    instruments,
    as_of,
    *,
    required_fields,
    max_age_seconds,
    publish_deadline,
    published_at,
    bases=("observed",),
):
    """逐字段验证必需行情、陈旧上限以及快照发布期限。"""
    instruments = tuple(sorted(set(instruments)))
    bases = tuple(sorted(set(bases)))
    required_fields = tuple(sorted(set(required_fields)))
    if not instruments or not required_fields or set(required_fields) - MARKET_FIELDS:
        raise ValueError("需要产品以及已定义的必需字段")
    if not set(required_fields) <= set(max_age_seconds) <= MARKET_FIELDS:
        raise ValueError("最大年龄须覆盖全部必需字段，且字段必须已定义")
    for field, age in max_age_seconds.items():
        if type(age) not in (float, int) or not math.isfinite(age) or age < 0:
            raise ValueError(f"{field} 须设置非负最大年龄")
    max_age_seconds = {field: float(age) for field, age in max_age_seconds.items()}
    cutoff, deadline, published_at = map(stamp, (as_of, publish_deadline, published_at))
    if deadline < cutoff:
        raise ValueError("发布期限不能早于决策数据截止")
    config = {
        "required_fields": required_fields,
        "max_age_seconds": max_age_seconds,
        "bases": bases,
        "instruments": instruments,
    }
    with engine.connection(write=True) as conn:
        rows = engine.visible(
            conn, "market_field", instruments, cutoff, bases, final_only=False
        )
        latest = {(row["instrument_id"], row["field"]): row for row in rows}
        # 已收盘 K 线可提供 last/mark/index，三个价型独立保存与读取。
        bars = engine.visible(conn, "bar", instruments, cutoff, bases)
        price_fields = {
            "trade": "last_price",
            "mark": "mark_price",
            "index": "index_price",
        }
        for bar in bars:
            if bar["calendar_id"] != "UTC":
                continue
            field = price_fields[bar["price_type"]]
            key = (bar["instrument_id"], field)
            current = latest.get(key)
            if current is None or current["event_time"] < bar["close_time"]:
                latest[key] = {
                    **bar,
                    "event_time": bar["close_time"],
                    "value": bar["close"],
                }
        fields = {}
        reasons = []
        for instrument in instruments:
            values = fields[instrument] = {}
            for field in sorted(MARKET_FIELDS):
                row = latest.get((instrument, field))
                status = row["quality_status"] if row else "missing"
                if row and status == "valid":
                    age = (
                        datetime.fromisoformat(cutoff)
                        - datetime.fromisoformat(row["event_time"])
                    ).total_seconds()
                    if age > max_age_seconds.get(field, math.inf):
                        status = "stale"
                    if field == "next_funding_time" and row["value"] <= cutoff:
                        status = "stale"
                values[field] = {
                    "value": row["value"] if status == "valid" else None,
                    "status": status,
                    **{
                        key: row.get(key) if row else None
                        for key in (
                            "event_time",
                            "available_at",
                            "availability_basis",
                            "source_id",
                            "version_id",
                        )
                    },
                }
                if field in required_fields and status != "valid":
                    reasons.append(
                        {"instrument_id": instrument, "field": field, "reason": status}
                    )
            bid, ask = (values[field]["value"] for field in ("bid_price", "ask_price"))
            if bid is not None and ask is not None and Decimal(bid) > Decimal(ask):
                reasons.append({"instrument_id": instrument, "reason": "crossed_book"})
        if published_at > deadline:
            reasons.append({"reason": "publish_deadline_exceeded"})
        body = {
            **header(cutoff, published_at, latest.values(), config),
            "kind": "market_snapshot",
            "decision_cutoff": cutoff,
            "publish_deadline": deadline,
            "fields": fields,
            "blocking_reasons": reasons,
            "quality_status": "partial" if reasons else "valid",
            "decision_status": "NO_NEW_DECISION" if reasons else "READY",
        }
        return engine.save_snapshot(conn, body)


def _returns(engine, conn, instruments, as_of, lookback, bases):
    cutoff = datetime.fromisoformat(stamp(as_of))
    end = cutoff.replace(minute=0, second=0, microsecond=0)
    first_open = end - (lookback + 1) * HOUR
    rows = engine._bars(
        conn, instruments, "1h", first_open, end, cutoff, "trade", "UTC", bases
    )
    closes = {
        (row["instrument_id"], row["close_time"]): Decimal(row["close"]) for row in rows
    }
    vectors = []
    for index in range(lookback):
        left = first_open + (index + 1) * HOUR
        vector = []
        for instrument in instruments:
            previous = closes.get((instrument, stamp(left)))
            current = closes.get((instrument, stamp(left + HOUR)))
            try:
                # 简单收益率 r = P(t) / P(t-1) - 1。跨缺口时这一小时缺失。
                value = (
                    float(current / previous - 1)
                    if previous is not None and current is not None
                    else None
                )
            except ArithmeticError:
                value = None
            vector.append(value if value is not None and math.isfinite(value) else None)
        vectors.append(vector)
    return rows, vectors


def get_features(
    engine, instruments, feature_set, as_of, *, published_at, bases=("observed",)
):
    if feature_set != "bar_1h":
        raise ValueError("仅实现 bar_1h 特征集")
    instruments = tuple(sorted(set(instruments)))
    bases = tuple(sorted(set(bases)))
    if not instruments:
        raise ValueError("需要至少一个产品")
    config = {
        "feature_set": feature_set,
        "bases": bases,
        "required_capability": "BAR_1H",
        "instruments": instruments,
    }
    with engine.connection(write=True) as conn:
        rows, vectors = _returns(engine, conn, instruments, as_of, 1, bases)
        values = []
        for instrument, value in zip(instruments, vectors[0], strict=True):
            values.append(
                {
                    "instrument_id": instrument,
                    "values": {
                        "return_1h": value,
                        "ofi": None,
                        "trade_imbalance": None,
                    },
                    "field_status": {
                        "return_1h": "valid"
                        if value is not None
                        else "missing_contiguous_bars",
                        "ofi": "requires_BOOK_EVENT_STREAM",
                        "trade_imbalance": "requires_SIGNED_TRADES",
                    },
                    "quality_status": "valid" if value is not None else "missing",
                }
            )
        return engine.save_snapshot(
            conn,
            {
                **header(as_of, published_at, rows, config),
                "kind": "feature_snapshot",
                "feature_set": feature_set,
                "feature_version": VERSION,
                "lookback_definition": {"frequency": "1h", "consecutive_closes": 2},
                "quality_status": "partial"
                if any(item["quality_status"] != "valid" for item in values)
                else "valid",
                "features": values,
            },
        )


def get_risk_snapshot(
    engine,
    instruments,
    lookback,
    as_of,
    *,
    published_at,
    min_coverage,
    bases=("observed",),
):
    instruments = tuple(sorted(set(instruments)))
    bases = tuple(sorted(set(bases)))
    if (
        not instruments
        or type(lookback) is not int
        or lookback < 2
        or not 0 < min_coverage <= 1
    ):
        raise ValueError("风险估计至少需要一个产品、两个窗口样本及有效覆盖门槛")
    config = {
        "lookback": lookback,
        "min_coverage": float(min_coverage),
        "bases": bases,
        "instruments": instruments,
    }
    with engine.connection(write=True) as conn:
        rows, vectors = _returns(engine, conn, instruments, as_of, lookback, bases)
        common = [
            vector for vector in vectors if all(item is not None for item in vector)
        ]
        count = len(common)
        coverage = count / lookback
        vol, matrix = None, None
        status = "missing"
        if count >= 2 and coverage >= min_coverage:
            columns = list(zip(*common, strict=True))
            try:
                # 使用同一组样本计算协方差，样本协方差矩阵理论上半正定。
                vol = [stdev(column) for column in columns]
                matrix = [
                    [covariance(left, right) for right in columns] for left in columns
                ]
                status = (
                    "valid"
                    if all(math.isfinite(item) for item in vol)
                    and all(math.isfinite(item) for line in matrix for item in line)
                    else "invalid"
                )
            except ArithmeticError:
                status = "invalid"
            if status != "valid":
                vol, matrix = None, None
        return engine.save_snapshot(
            conn,
            {
                **header(as_of, published_at, rows, config),
                "kind": "risk_snapshot",
                "instrument_ids": instruments,
                "horizon": "1h",
                "quality_status": status,
                "volatility": vol,
                "covariance": matrix,
                "estimation_window": lookback,
                "effective_sample_size": count,
                "missing_ratio": (lookback - count) / lookback,
                "es_alpha": None,
                "expected_shortfall": None,
                "estimator": "sample_covariance_listwise",
                "shrinkage_params": None,
                "risk_version": VERSION,
            },
        )
