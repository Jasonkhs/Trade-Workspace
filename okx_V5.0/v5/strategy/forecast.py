"""按训练时钟筛选标签，并通过连续时间块估计预测均值的不确定性。"""

from __future__ import annotations

import random
from datetime import timedelta
from statistics import fmean, stdev

from v5.data import validate_forecast
from v5.data.contracts import (
    HOUR,
    check_header,
    digest,
    finite,
    header,
    instant,
    instruments,
    positive,
    stamp,
    text,
)


def training_manifest(samples, as_of, *, instrument_id, direction, horizon="1h"):
    """只在标签结束且已经发布后纳入训练，排除理由不包含未来收益数值。"""
    cutoff = instant(as_of)
    if horizon != "1h" or type(direction) is not int or direction not in (-1, 0, 1):
        raise ValueError("方向或预测期限不合格")
    instruments([instrument_id])
    accepted = []
    excluded = []
    keys = set()
    seen_times = set()
    for sample in samples:
        sample_id = text(sample["sample_id"], "sample_id")
        if sample_id in keys:
            raise ValueError("样本编号重复")
        keys.add(sample_id)
        was = instant(sample["feature_cutoff"])
        entry = instant(sample["entry_time"])
        end = instant(sample["label_end"])
        published = instant(sample["available_at"])
        if sample["instrument_id"] != instrument_id:
            reason = "OTHER_PRODUCT"
        elif end > cutoff:
            reason = "LABEL_NOT_ENDED"
        elif published > cutoff:
            reason = "LABEL_NOT_PUBLISHED"
        elif not was <= entry < end <= published:
            reason = "INVALID_TIME_ORDER"
        elif end - entry != HOUR or sample["horizon"] != horizon:
            reason = "HORIZON_MISMATCH"
        elif type(sample["direction"]) is not int or sample["direction"] != direction:
            reason = "OTHER_DIRECTION"
        elif sample.get("return_definition") != "simple_gross_decimal_1h":
            reason = "RETURN_DEFINITION_MISMATCH"
        else:
            if entry in seen_times:
                raise ValueError("同一时点的收益重复")
            seen_times.add(entry)
            value = finite(sample["return"], "return")
            if value <= -1:
                raise ValueError("BTC 简单收益须大于 −1")
            accepted.append({**sample, "return": value})
            continue
        excluded.append({"sample_id": sample_id, "reason": reason})
    accepted.sort(key=lambda x: instant(x["entry_time"]))
    return {"as_of": stamp(cutoff), "included": accepted, "excluded": excluded}


def _blocks(rows, length):
    """按不重叠时间块分组，缺失小时不会拼入同一块。"""
    blocks = []
    group = []
    for row in rows:
        if group and instant(row["entry_time"]) != instant(group[-1]["label_end"]):
            group = []
        group.append(row)
        if len(group) == length:
            blocks.append(group)
            group = []
    return blocks


def block_estimate(rows, *, block_length, seed, repetitions=200, draws=None):
    positive(block_length, "block_length")
    positive(repetitions, "repetitions")
    if type(seed) is not int:
        raise ValueError("seed 须为整数")
    blocks = _blocks(rows, block_length)
    size = len(blocks)
    result = {
        "block_length": block_length,
        "seed": seed,
        "effective_blocks": size,
        "sample_count": len(rows),
        "unused_labels": len(rows) - size * block_length,
        "block_ids": [[r["sample_id"] for r in b] for b in blocks],
    }
    if size < 2:
        return {**result, "status": "INSUFFICIENT_BLOCKS"}
    if draws is None:
        rng = random.Random(seed)
        draws = [[rng.randrange(size) for _ in blocks] for _ in range(repetitions)]
    if len(draws) < 2 or any(
        len(draw) != size
        or any(type(idx) is not int or idx < 0 or idx >= size for idx in draw)
        for draw in draws
    ):
        raise ValueError("分块重采样方案不合法")
    means = [
        fmean(row["return"] for idx in draw for row in blocks[idx]) for draw in draws
    ]
    if len({idx for draw in draws for idx in draw}) < 2:
        return {**result, "status": "DEGENERATE_RESAMPLING"}
    return {
        **result,
        "status": "READY",
        "mean": fmean(row["return"] for row in rows),
        "standard_error": stdev(means),
        "draws_hash": digest(draws),
        "replicate_means": means,
    }


def estimate(
    signals,
    historical_features,
    as_of,
    *,
    min_samples=24,
    block_length=4,
    seed=8128,
    repetitions=200,
    draws=None,
    published_at=None,
    ttl_seconds=60,
):
    """同产品、同方向、同期限的小时简单毛收益。零收益为固定比较基准。"""
    now = instant(as_of)
    signals = list(signals)
    historical_features = list(historical_features)
    products = instruments([x["instrument_id"] for x in signals])
    published = instant(published_at) if published_at is not None else now
    expiry = now + timedelta(seconds=positive(ttl_seconds, "ttl_seconds"))
    if positive(min_samples, "min_samples") < 2:
        raise ValueError("最少需要两个收益样本")
    evidence = {}
    reasons = []
    means = []
    errors = []
    for signal in signals:
        check_header(signal, at=now)
        expiry = min(expiry, instant(signal["valid_until"]))
        ident = signal["instrument_id"]
        if signal["holding_horizon"] != "1h":
            raise ValueError("信号与收益期限不符")
        manifest = training_manifest(
            historical_features, now, instrument_id=ident, direction=signal["direction"]
        )
        visible = manifest["included"]
        evidence[ident] = {"training": manifest, "zero_baseline": 0.0}
        if len(visible) < min_samples:
            reasons.append(f"{ident}:INSUFFICIENT_SAMPLES")
            continue
        stats = block_estimate(
            visible,
            block_length=block_length,
            seed=seed,
            repetitions=repetitions,
            draws=draws,
        )
        evidence[ident]["base"] = stats
        if stats["status"] != "READY":
            reasons.append(f"{ident}:{stats['status']}")
            continue
        sensitivity = {}
        for length in sorted(
            {max(1, block_length // 2), block_length * 2} - {block_length}
        ):
            alt = block_estimate(
                visible, block_length=length, seed=seed, repetitions=repetitions
            )
            sensitivity[str(length)] = {
                k: alt.get(k) for k in ("status", "standard_error", "effective_blocks")
            }
        evidence[ident]["sensitivity"] = sensitivity
        means.append(stats["mean"])
        errors.append(stats["standard_error"])
    if published >= expiry:
        reasons.append("EXPIRED")
    if reasons:
        return {
            "status": "NO_NEW_DECISION",
            "reasons": reasons,
            "forecast": None,
            "evidence": evidence,
        }
    config = {
        "block_length": block_length,
        "seed": seed,
        "repetitions": repetitions,
        "min_samples": min_samples,
        "custom_draws": digest(draws) if draws is not None else None,
    }
    # 排除项含未来消息的编号，不能进入预测版本标识。
    versions = {
        "signals": digest(signals),
        "samples": digest([evidence[p]["training"]["included"] for p in products]),
        "estimator": digest(config),
    }
    result = {
        **header(now, published, expiry, versions),
        "horizon": "1h",
        "instrument_ids": products,
        "expected_return": means,
        "expected_return_se": errors,
        "return_definition": "simple_gross_decimal_1h",
        "method": "directional-mean/nonoverlapping-time-block-bootstrap",
        "forecast_version": "mean-bootstrap-v1",
    }
    validate_forecast(result, products, "1h", published)
    return {"status": "READY", "reasons": [], "forecast": result, "evidence": evidence}


def rolling_splits(samples, cutoffs, *, validation_hours):
    """按截止时点向前移动。在训练窗口与验证窗口边界清除跨期标签。"""
    hours = positive(validation_hours, "validation_hours")
    dates = [instant(t) for t in cutoffs]
    if not dates or any(b <= a for a, b in zip(dates, dates[1:])):
        raise ValueError("滚动截止时刻必须严格递增")
    rows = list(samples)
    for cutoff in dates:
        end = cutoff + hours * HOUR
        training = []
        validation = []
        purged = []
        for row in rows:
            start = instant(row["entry_time"])
            stop = instant(row["label_end"])
            published = instant(row["available_at"])
            if not instant(row["feature_cutoff"]) <= start < stop <= published:
                raise ValueError("样本时钟顺序无效")
            if stop <= cutoff and published <= cutoff:
                training.append(row["sample_id"])
            elif start >= cutoff and stop <= end and published <= end:
                validation.append(row["sample_id"])
            elif start < end:
                purged.append(row["sample_id"])
        yield {
            "train_end": stamp(cutoff),
            "validation_end": stamp(end),
            "train": training,
            "validation": validation,
            "purged": purged,
        }
