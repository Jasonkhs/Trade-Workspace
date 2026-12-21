"""从 Binance 公开归档构建 PIT ``DataBundle``（USDT 线性永续口径）。

设计要点（与 ``.agentdocs/public-data-handoff.md`` 一致）：

- 只用 **USDT 线性永续自身** 的日线 OHLCV 与真实 funding；不使用现货收益配永续费率。
- 冻结 **2023-01-01 时点成立的流动性 cohort**：枚举完整归档目录（含退市符号），
  以 2022-09~12 的真实成交额与覆盖筛出 top-N 标准 USDT 永续，之后退市者保留、
  不补新人；BTC 作基准额外纳入，不挤占名额。
- 时间：归档 bar 的 ``open_time D`` 映射为标签 ``date = D + 1 天``（bar_end）；
  ``available_at = date``（= close_time + 1ms）。执行延迟由配置用整根日线保证严格晚于
  signal（见 ``execution_delay_days``），本模块只负责如实落时间戳。
- 退市：``delisting_date = 最后一根真实 bar 的 date``（不提前、不假装公告已知），
  仅用于之后剔除；结算口径由下游按最后 close 处理，另做零回收敏感性。
- ``market``/``unlocks`` 为空表（schema 齐全、零行），不造市值与解锁。
"""

from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .archive import (
    BinanceVisionArchive,
    read_funding_zip,
    read_klines_zip,
)
from .schema import DataBundle

STABLE_BASES = {
    "USDC",
    "BUSD",
    "TUSD",
    "DAI",
    "FDUSD",
    "USDP",
    "USDD",
    "PYUSD",
    "USTC",
    "EUR",
}
PERP_RE = re.compile(r"^[A-Z0-9]{2,20}USDT$")
MULTIPLIER_PREFIXES = ("1000", "1000000", "1M")

#: 身份复用/改名风险：归档把不同代币接在同一 symbol 下。不做“用未来价格猜”的自动分段，
#: 直接按已知理由静态排除，并把理由写进 cohort 文件（不按表现挑选）。
IDENTITY_RISK_SYMBOLS: dict[str, str] = {
    "LUNAUSDT": "旧 LUNA（后更名 LUNC）与 Terra 2.0 LUNA 共用 symbol，归档序列跨 rename",
    "LUNA2USDT": "LUNA2 为过渡 symbol，与 LUNAUSDT 存在同一资产双记录",
}

QUALITY_COLUMNS = [
    "symbol",
    "n_bars",
    "first_date",
    "last_date",
    "missing_months",
    "n_gap_gt_1d",
    "n_zero_volume",
    "n_bad_ohlc",
    "n_funding_events",
    "n_funding_interval_ne_8",
    "n_funding_raw",
    "n_funding_missing_days",
    "n_funding_after_price_end",
    "n_zero_volume_tail",
    "n_segments",
    "delisted",
    "role",
]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _month_range(start: str, end: str) -> list[str]:
    first = pd.Period(start, freq="M")
    last = pd.Period(end, freq="M")
    return [str(period) for period in pd.period_range(first, last, freq="M")]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def is_standard_usdt_perp(symbol: str) -> bool:
    """标准 USDT 永续：结尾 USDT、非乘数合约、非稳定币标的。"""

    if not PERP_RE.fullmatch(symbol):
        return False
    if symbol.startswith(MULTIPLIER_PREFIXES):
        return False
    base = symbol[: -len("USDT")]
    return base not in STABLE_BASES


# --------------------------------------------------------------------------- #
# cohort
# --------------------------------------------------------------------------- #
def select_liquidity_cohort(
    archive: BinanceVisionArchive,
    *,
    start: str = "2022-09",
    end: str = "2022-12",
    top_n: int = 30,
    benchmark: str = "BTCUSDT",
    min_months: int | None = None,
    min_dec_days: int = 25,
    min_dec_quote_usd: float = 1_000_000.0,
) -> dict:
    """按 2022-09~12 的真实成交额/覆盖冻结初始流动性 cohort。

    选择规则全部来自归档数据：四个月 key 齐全（暖启动 ≥90 天覆盖）、
    2022-12 至少 ``min_dec_days`` 个交易日、成交额下限，最后按 2022-12
    ``quote_volume`` 合计降序取前 ``top_n``。不按未来表现、不按当前名单。
    """

    months = _month_range(start, end)
    if min_months is None:
        min_months = len(months)
    symbols = [
        s for s in archive.list_symbols("um", "klines") if is_standard_usdt_perp(s)
    ]
    excluded_identity = {
        s: IDENTITY_RISK_SYMBOLS[s] for s in symbols if s in IDENTITY_RISK_SYMBOLS
    }
    symbols = [s for s in symbols if s not in IDENTITY_RISK_SYMBOLS]
    if excluded_identity:
        print(f"[cohort] 身份复用静态排除：{sorted(excluded_identity)}", flush=True)
    print(
        f"[cohort] 标准 USDT 永续候选 {len(symbols)} 个，检查 {len(months)} 个月覆盖…",
        flush=True,
    )

    def _months(symbol: str) -> list[str] | None:
        try:
            return archive.list_months(symbol, "um", "klines")
        except Exception:  # noqa: BLE001 - 单符号目录失败不终止整体
            return None

    with ThreadPoolExecutor(max_workers=archive.max_workers) as pool:
        month_map = dict(zip(symbols, pool.map(_months, symbols)))

    coverage: list[tuple[str, int]] = []
    failed_listing = 0
    for symbol in symbols:
        available = month_map.get(symbol)
        if available is None:
            failed_listing += 1
            continue
        covered = [m for m in months if m in set(available)]
        if len(covered) >= min_months:
            coverage.append((symbol, len(covered)))
    print(
        f"[cohort] 覆盖达标 {len(coverage)} 个（目录检查失败 {failed_listing} 个）",
        flush=True,
    )

    specs = [(symbol, months[-1]) for symbol, _ in coverage]
    fetched = archive.fetch_many(specs)
    rows: list[dict] = []
    for symbol, n_months in coverage:
        item = fetched.get((symbol, months[-1]))
        if isinstance(item, Exception):
            rows.append(
                {
                    "symbol": symbol,
                    "status": f"fetch_failed:{type(item).__name__}",
                    "months": n_months,
                    "dec_days": 0,
                    "dec_quote_usd": 0.0,
                }
            )
            continue
        dec = read_klines_zip(item.path)
        dec_days = int(dec["close"].notna().sum())
        dec_quote = float(pd.to_numeric(dec["quote_volume"], errors="coerce").sum())
        status = "ok"
        if dec_days < min_dec_days:
            status = "insufficient_dec_days"
        elif not np.isfinite(dec_quote) or dec_quote < min_dec_quote_usd:
            status = "below_volume_floor"
        rows.append(
            {
                "symbol": symbol,
                "status": status,
                "months": n_months,
                "dec_days": dec_days,
                "dec_quote_usd": dec_quote,
            }
        )
    print(f"[cohort] 2022-12 成交额已取回 {len(rows)} 个", flush=True)

    eligible = [r for r in rows if r["status"] == "ok"]
    eligible.sort(key=lambda r: (-r["dec_quote_usd"], r["symbol"]))
    selected = [r["symbol"] for r in eligible[:top_n]]
    if benchmark and benchmark not in selected and benchmark in symbols:
        selected = selected + [benchmark]

    snapshot_hash = _sha256_text("\n".join(sorted(symbols)))
    payload = {
        "cohort_id": f"liq_adv_{start}_{end}_top{top_n}",
        "rule": (
            "uma archive full enumeration; standard USDT perp only; "
            f"{len(months)} monthly keys present; 2022-12 quote_volume top{top_n}; "
            "benchmark added outside the pool; no future-performance ranking"
        ),
        "as_of": f"{end}-31",
        "window": {"start": start, "end": end},
        "top_n": top_n,
        "benchmark": benchmark,
        "n_archive_symbols": len(symbols),
        "n_eligible": len(eligible),
        "selected": selected,
        "benchmark_extra": benchmark not in [r["symbol"] for r in eligible[:top_n]],
        "stats": {r["symbol"]: r for r in rows if r["symbol"] in set(selected)},
        "archive_symbols_sha256": snapshot_hash,
        "generated_at": _utc_now(),
        "exclusions": {
            "non_standard": "1000*/1000000*/1M* 乘数合约与稳定币标的",
            "identity": excluded_identity,
            "coverage": f"需 {len(months)} 个月 key 全覆盖（暖启动≥90天）",
            "note": "静态 cohort：后续退市者保留，不补新人；不是全市场动态 top100",
        },
    }
    return payload


def write_cohort(payload: dict, path: str | Path) -> dict[str, str]:
    """落盘 cohort 与 sha256（同一内容重复写不改变 hash）。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = canonical_json(payload)
    target.write_text(text, encoding="utf-8")
    digest = _sha256_text(text)
    sidecar = target.with_suffix(target.suffix + ".sha256")
    sidecar.write_text(digest + "\n", encoding="utf-8")
    return {
        "path": str(target),
        "sha256": digest,
        "bytes": str(len(text.encode("utf-8"))),
    }


def load_cohort(path: str | Path) -> dict:
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"cohort 文件不存在：{target}")
    payload = json.loads(target.read_text(encoding="utf-8"))
    sidecar = target.with_suffix(target.suffix + ".sha256")
    if not sidecar.is_file():
        raise FileNotFoundError(f"cohort 缺少 sha256 校验：{sidecar}")
    expected = sidecar.read_text(encoding="utf-8").strip()
    actual = _sha256_text(target.read_text(encoding="utf-8"))
    if expected != actual:
        raise ValueError(f"cohort sha256 不一致：{target}")
    return payload


# --------------------------------------------------------------------------- #
# bundle
# --------------------------------------------------------------------------- #
@dataclass
class QualityReport:
    symbols: pd.DataFrame
    checks: dict = field(default_factory=dict)
    missing: dict = field(default_factory=dict)
    archive: dict = field(default_factory=dict)
    generated_at: str = field(default_factory=_utc_now)

    def frame(self) -> pd.DataFrame:
        return self.symbols


def _empty_market() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.Series(dtype="datetime64[ns, UTC]"),
            "symbol": pd.Series(dtype="object"),
            "circ_mcap": pd.Series(dtype="float64"),
            "sector": pd.Series(dtype="object"),
            "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
        }
    )


def _empty_unlocks() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.Series(dtype="datetime64[ns, UTC]"),
            "symbol": pd.Series(dtype="object"),
            "unlock_amount_next_30d": pd.Series(dtype="float64"),
            "circ_supply": pd.Series(dtype="float64"),
            "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
        }
    )


def _perp_bars(
    archive: BinanceVisionArchive,
    symbol: str,
    months: list[str],
    missing: dict,
) -> pd.DataFrame:
    fetched = archive.fetch_many([(symbol, month) for month in months])
    frames = []
    absent = []
    for month in months:
        item = fetched.get((symbol, month))
        if isinstance(item, Exception) or item is None:
            absent.append(month)
            continue
        frame = read_klines_zip(item.path)
        if not frame.empty:
            frames.append(frame)
    if absent:
        missing[symbol] = {"klines_months": absent}
    if not frames:
        return pd.DataFrame()
    bars = pd.concat(frames, ignore_index=True)
    bars = bars.drop_duplicates("open_time", keep="last").sort_values("open_time")
    bars = bars[bars["close"].notna() & (bars["close"] > 0)]
    bars = bars.reset_index(drop=True)
    # 归档异常：退市/改名后 Binance 仍可能继续输出“零成交额 + 常数收盘”的空 bar。
    # 这些 bar 不是可交易价格，不能当收益或成交价：截断到最后一根真实成交（volume>0）的 bar。
    volume = pd.to_numeric(bars["quote_volume"], errors="coerce").fillna(0.0)
    positive = np.flatnonzero((volume > 0).to_numpy())
    if positive.size and positive[-1] < len(bars) - 1:
        tail = len(bars) - 1 - int(positive[-1])
        bars = bars.iloc[: int(positive[-1]) + 1].reset_index(drop=True)
        missing.setdefault(symbol, {})["zero_volume_tail_days"] = tail
    elif positive.size == 0:
        missing.setdefault(symbol, {})["zero_volume_tail_days"] = len(bars)
        return pd.DataFrame()
    return bars


def _funding_events(
    archive: BinanceVisionArchive,
    symbol: str,
    months: list[str],
    missing: dict,
) -> pd.DataFrame:
    fetched = archive.fetch_many(
        [(symbol, month) for month in months], kind="fundingRate"
    )
    frames = []
    absent = []
    for month in months:
        item = fetched.get((symbol, month))
        if isinstance(item, Exception) or item is None:
            absent.append(month)
            continue
        frame = read_funding_zip(item.path)
        if not frame.empty:
            frame.attrs["path"] = str(item.path)
            frames.append(frame)
    existing = missing.setdefault(symbol, {})
    if absent:
        existing["funding_months"] = absent
    if not frames:
        return pd.DataFrame(), {}
    raw = pd.concat(frames, ignore_index=True)
    events = raw.drop_duplicates("calc_time", keep="last").sort_values("calc_time")
    interval = pd.to_numeric(events["funding_interval_hours"], errors="coerce")
    interval = interval.where(interval > 0, 8.0)
    # 现金流口径：保留每个真实结算事件与该事件原始费率，绝不删除非 8h 事件。
    events = events.assign(
        funding_rate_8h=pd.to_numeric(events["last_funding_rate"], errors="coerce"),
        funding_interval_hours=interval,
        rate_per_8h=pd.to_numeric(events["last_funding_rate"], errors="coerce")
        * 8.0
        / interval,
    )
    raw_day = (
        raw.assign(day=raw["calc_time"].dt.floor("D"))
        .groupby("day")["last_funding_rate"]
        .sum()
    )
    got_day = (
        events.assign(day=events["calc_time"].dt.floor("D"))
        .groupby("day")["funding_rate_8h"]
        .sum()
    )
    aligned = raw_day.reindex(got_day.index)
    max_day_diff = float((aligned - got_day).abs().max()) if len(got_day) else 0.0
    first_day = pd.Timestamp(events["calc_time"].min()).floor("D")
    last_day = pd.Timestamp(events["calc_time"].max()).floor("D")
    expected = pd.date_range(first_day, last_day, freq="D")
    missing_days = sorted(set(expected) - set(got_day.index))
    audit = {
        "raw_events": len(raw),
        "ingested_events": len(events),
        "dropped_duplicates": int(len(raw) - len(events)),
        "series_sha256": hashlib.sha256(
            "|".join(f"{v:.8f}" for v in events["funding_rate_8h"]).encode()
        ).hexdigest()[:16],
        "first_path": str(frames[0].attrs.get("path", "")),
        "max_day_total_diff": max_day_diff,
        "n_days": len(got_day),
        "missing_days": [str(day.date()) for day in missing_days[:200]],
        "n_missing_days": len(missing_days),
        "interval_counts": {
            str(float(k)): int(v)
            for k, v in events["funding_interval_hours"].value_counts().items()
        },
    }
    return events.reset_index(drop=True), audit


def _execution_audit(prices: pd.DataFrame, delay_days: int) -> dict:
    """核对“执行时点严格晚于信号可得时刻”：逐 bar 取 T+delay 的 open 时间戳。

    这是研究口径自检：`available_at(T) = bar_end(T)`，执行 bar 的 open 必须晚于它。
    结果写入质量报告，报告只把它当研究观测假设，不宣称实测发布延迟。
    """

    frame = prices[["symbol", "date", "bar_open_time", "available_at"]].copy()
    frame = frame.sort_values(["symbol", "date"], kind="stable")
    frame["exec_date"] = frame["date"] + pd.Timedelta(days=int(delay_days))
    lookup = frame.set_index(["symbol", "date"])["bar_open_time"]
    index = pd.MultiIndex.from_arrays([frame["symbol"], frame["exec_date"]])
    frame["exec_time"] = lookup.reindex(index).to_numpy()
    valid = frame["exec_time"].notna()
    if not valid.any():
        return {"n_checked": 0, "strictly_later": False, "delay_days": int(delay_days)}
    delta_hours = (
        frame.loc[valid, "exec_time"] - frame.loc[valid, "available_at"]
    ).dt.total_seconds() / 3600.0
    return {
        "n_checked": int(valid.sum()),
        "delay_days": int(delay_days),
        "min_delay_hours": round(float(delta_hours.min()), 3),
        "median_delay_hours": round(float(delta_hours.median()), 3),
        "strictly_later": bool(delta_hours.min() > 0),
        "note": "研究观测假设；不是实测交易所发布延迟",
    }


def build_bundle(
    archive: BinanceVisionArchive,
    cohort: dict,
    *,
    start: str = "2022-09",
    end: str = "2025-12",
    delist_grace_days: int = 3,
    execution_delay_days: int = 2,
    max_gap_days: int = 1,
) -> tuple[DataBundle, QualityReport]:
    """按冻结 cohort 构建 PIT bundle；空表不造数。

    ``execution_delay_days`` 必须 ≥2：bar_end 语义下 open[T+1] 与 close[T] 是同一时刻，
    只有 T+2 才严格晚于 available_at；否则直接拒绝构建。
    """

    if int(execution_delay_days) < 2:
        raise ValueError(
            "execution_delay_days 必须 ≥2（bar_end 语义下 delay=1 为同刻成交，"
            f"违反执行严格晚于 signal availability）；实际 {execution_delay_days}"
        )

    months = _month_range(start, end)
    selected = list(dict.fromkeys(cohort["selected"]))
    benchmark = cohort.get("benchmark")
    if benchmark and benchmark not in selected:
        selected.append(benchmark)

    price_frames: list[pd.DataFrame] = []
    deriv_frames: list[pd.DataFrame] = []
    meta_rows: list[dict] = []
    quality_rows: list[dict] = []
    funding_audits: dict = {}
    segment_breaks: list[dict] = []
    missing: dict = {}
    end_ts = pd.Timestamp(f"{end}-01", tz="UTC") + pd.offsets.MonthEnd(0)
    grace = pd.Timedelta(days=int(delist_grace_days))

    for symbol in selected:
        bars = _perp_bars(archive, symbol, months, missing)
        if bars.empty:
            quality_rows.append(
                {
                    col: (symbol if col == "symbol" else np.nan)
                    for col in QUALITY_COLUMNS
                }
            )
            continue
        # bar_end 标签：open_time D -> date D+1d 00:00
        date = bars["open_time"].dt.floor("D") + pd.Timedelta(days=1)
        prices = pd.DataFrame(
            {
                "date": date,
                "symbol": symbol,
                "open": bars["open"].astype(float),
                "high": bars["high"].astype(float),
                "low": bars["low"].astype(float),
                "close": bars["close"].astype(float),
                "volume_usd": bars["quote_volume"].astype(float),
                "available_at": date,
                "bar_open_time": bars["open_time"],
                "bar_close_time": bars["close_time"],
            }
        )
        price_frames.append(prices)

        events, funding_audit = _funding_events(archive, symbol, months, missing)
        if not events.empty:
            last_price_date = pd.Timestamp(prices["date"].max())
            after = events[events["calc_time"] > last_price_date + pd.Timedelta(days=1)]
            funding_audit.update(
                price_last=str(last_price_date.date()),
                funding_last=str(events["calc_time"].max().date()),
                n_after_price_end=len(after),
                tail_rate_unique=int(after["funding_rate_8h"].nunique()),
                tail_constant_placeholder=bool(
                    len(after) > 3 and after["funding_rate_8h"].nunique() == 1
                ),
            )
        funding_audits[symbol] = funding_audit
        if not events.empty:
            deriv = pd.DataFrame(
                {
                    "date": events["calc_time"],
                    "symbol": symbol,
                    "funding_rate_8h": events["funding_rate_8h"].astype(float),
                    "open_interest_usd": np.nan,
                    "available_at": events["calc_time"],
                    "funding_interval_hours": events["funding_interval_hours"].astype(
                        float
                    ),
                    "rate_per_8h": events["rate_per_8h"].astype(float),
                }
            )
            deriv_frames.append(deriv)

        index = pd.DatetimeIndex(prices["date"])
        step = index.to_series().diff()
        break_positions = np.flatnonzero(
            (step > pd.Timedelta(days=max_gap_days)).to_numpy()
        )
        segment_bounds = [0, *break_positions.tolist(), len(prices)]
        segments = [
            (segment_bounds[k], segment_bounds[k + 1])
            for k in range(len(segment_bounds) - 1)
        ]
        gap_breaks = []
        for start_i, stop_i in segments:
            segment = prices.iloc[start_i:stop_i]
            seg_end = pd.Timestamp(segment["date"].max())
            listing_date = pd.Timestamp(segment["bar_open_time"].min()).floor("D")
            base_meta = {
                "symbol": symbol,
                "listing_date": listing_date,
                "perp_listing_date": listing_date,
                "delisting_date": pd.NaT,
                "is_stablecoin": False,
                "is_wrapped": False,
                "available_at": listing_date,
            }
            meta_rows.append(base_meta)
            last_base_meta = base_meta
            later_segment = stop_i < len(prices)
            if later_segment:
                jump = float(segment["close"].iloc[-1] / prices["close"].iloc[stop_i])
                gap_breaks.append(
                    {
                        "symbol": symbol,
                        "segment_end": str(seg_end.date()),
                        "next_start": str(
                            pd.Timestamp(prices["date"].iloc[stop_i]).date()
                        ),
                        "price_ratio": jump,
                        "unit_jump_suspected": bool(jump > 2.0 or jump < 0.5),
                    }
                )
                # 断档旧段：以最后 close 结算（保守，不把跳变当收益）。
                meta_rows.append(
                    {**base_meta, "delisting_date": seg_end, "available_at": seg_end}
                )
        last_date = pd.Timestamp(prices["date"].max())
        first_date = pd.Timestamp(prices["date"].min())
        delisted = bool(last_date < end_ts - grace)
        if delisted:
            # 退市版本在“观测到序列结束”的日期才可见，不把末根 bar 当已知公告。
            meta_rows.append(
                {
                    **last_base_meta,
                    "delisting_date": last_date,
                    "available_at": last_date,
                }
            )

        bad_ohlc = int(
            (
                (prices["high"] < prices["low"])
                | (prices["high"] < prices[["open", "close"]].max(axis=1))
                | (prices["low"] > prices[["open", "close"]].min(axis=1))
            ).sum()
        )
        audit = funding_audits.get(symbol, {})
        quality_rows.append(
            {
                "symbol": symbol,
                "n_bars": len(prices),
                "first_date": first_date,
                "last_date": last_date,
                "missing_months": len(missing.get(symbol, {}).get("klines_months", [])),
                "n_gap_gt_1d": len(gap_breaks),
                "n_zero_volume": int((prices["volume_usd"] <= 0).sum()),
                "n_bad_ohlc": bad_ohlc,
                "n_funding_events": int(0 if events.empty else len(events)),
                "n_funding_interval_ne_8": int(
                    0 if events.empty else (events["funding_interval_hours"] != 8).sum()
                ),
                "n_funding_raw": int(audit.get("raw_events", 0)),
                "n_funding_missing_days": len(audit.get("missing_days", [])),
                "n_funding_after_price_end": int(audit.get("n_after_price_end", 0)),
                "n_zero_volume_tail": int(
                    missing.get(symbol, {}).get("zero_volume_tail_days", 0)
                ),
                "n_segments": len(segments),
                "delisted": delisted,
                "role": "benchmark" if symbol == benchmark else "pool",
            }
        )
        segment_breaks.extend(gap_breaks)

    if not price_frames:
        raise RuntimeError("没有可用价格数据，无法构建 bundle")

    prices = pd.concat(price_frames, ignore_index=True)
    derivs = (
        pd.concat(deriv_frames, ignore_index=True)
        if deriv_frames
        else pd.DataFrame(
            {
                "date": pd.Series(dtype="datetime64[ns, UTC]"),
                "symbol": pd.Series(dtype="object"),
                "funding_rate_8h": pd.Series(dtype="float64"),
                "open_interest_usd": pd.Series(dtype="float64"),
                "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
                "funding_interval_hours": pd.Series(dtype="float64"),
                "rate_per_8h": pd.Series(dtype="float64"),
            }
        )
    )
    meta = pd.DataFrame(meta_rows)
    bundle = DataBundle(
        prices=prices,
        market=_empty_market(),
        derivs=derivs,
        meta=meta,
        unlocks=_empty_unlocks(),
    )

    quality = pd.DataFrame(quality_rows, columns=QUALITY_COLUMNS)
    execution_delay = int(
        cohort.get("execution_delay_days", execution_delay_days)
    )  # cohort 里没有时用传入配置
    execution_audit = _execution_audit(bundle.prices, execution_delay)
    checks = {
        "n_symbols": int(quality["symbol"].nunique()),
        "n_price_rows": len(prices),
        "date_min": str(bundle.prices["date"].min()),
        "date_max": str(bundle.prices["date"].max()),
        "n_funding_rows": len(derivs),
        "n_delisted": int(quality["delisted"].sum()),
        "n_gap_symbols": int((quality["n_gap_gt_1d"] > 0).sum()),
        "n_bad_ohlc": int(quality["n_bad_ohlc"].sum()),
        "n_zero_volume_tail_symbols": int((quality["n_zero_volume_tail"] > 0).sum()),
        "zero_volume_tail_days_total": int(quality["n_zero_volume_tail"].sum()),
        "n_funding_after_price_end_symbols": int(
            (quality["n_funding_after_price_end"] > 0).sum()
        ),
        "empty_market": bool(bundle.market.empty),
        "empty_unlocks": bool(bundle.unlocks.empty),
        "execution_after_available": bool(
            (bundle.prices["available_at"] >= bundle.prices["date"]).all()
        ),
        "execution_delay_days_hint": execution_delay,
        "strictly_later_than_signal": bool(execution_audit["strictly_later"]),
        "execution_audit": execution_audit,
        "funding_audit": funding_audits,
        "funding_missing_days_total": int(
            sum(item.get("n_missing_days", 0) for item in funding_audits.values())
        ),
        "segment_breaks": segment_breaks,
        "n_segment_breaks": len(segment_breaks),
        "funding_note": (
            "全部真实结算事件均保留；funding_rate_8h 为事件原始费率（现金流），"
            "rate_per_8h 仅用于因子归一；missing_days 为质量告警，不等于 0 费率"
        ),
        "terminal_truncated_symbols": sorted(
            quality.loc[quality["delisted"].astype(bool), "symbol"].tolist()
        ),
        "terminal_note": (
            "序列早于样本末端结束的 symbol 按最后 close 结算（保守）；"
            "可能是改名/迁移（如 MATIC->POL、EOS->A），未纳入后继合约"
        ),
    }
    return bundle, QualityReport(
        symbols=quality,
        checks=checks,
        missing=missing,
        archive=archive.asdict(),
    )


# --------------------------------------------------------------------------- #
# 冻结配置
# --------------------------------------------------------------------------- #
def freeze_config(
    config: dict,
    out_dir: str | Path,
    *,
    refreeze: bool = False,
    allow_new_version: bool = False,
    run_id: str | None = None,
) -> dict:
    """把配置规范化落盘并计算 hash；历史版本永不覆盖。

    变更规则：

    - 同一 hash：直接复用当前冻结文件。
    - 不同 hash 且 ``allow_new_version``：旧版本归档到 ``config_versions/``，
      版本号 +1，``config_history.json`` 追加记录；否则拒绝（防止静默覆盖）。
    """

    target = Path(out_dir) / "config_frozen.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    history_path = target.parent / "config_history.json"
    versions_dir = target.parent / "config_versions"
    versions_dir.mkdir(parents=True, exist_ok=True)
    text = canonical_json(config)
    digest = _sha256_text(text)
    sidecar = target.with_suffix(".json.sha256")

    history: list[dict] = []
    if history_path.is_file():
        history = json.loads(history_path.read_text(encoding="utf-8"))
    current = next((item for item in history if item.get("sha256") == digest), None)
    existing_digest = None
    if target.is_file():
        existing_digest = _sha256_text(target.read_text(encoding="utf-8"))

    if existing_digest == digest:
        if current is None:
            current = {
                "version": f"v{len(history) + 1}",
                "sha256": digest,
                "frozen_at": _utc_now(),
                "path": str(target),
                "run_ids": [run_id] if run_id else [],
            }
            history.append(current)
            history_path.write_text(canonical_json(history), encoding="utf-8")
            (
                versions_dir / f"config_{current['version']}_{digest[:12]}.json"
            ).write_text(text, encoding="utf-8")
        elif run_id and run_id not in current.setdefault("run_ids", []):
            current["run_ids"].append(run_id)
            history_path.write_text(canonical_json(history), encoding="utf-8")
        return {
            "path": str(target),
            "sha256": digest,
            "version": current["version"],
            "frozen_at": "existing",
        }

    if existing_digest is not None and not (refreeze or allow_new_version):
        raise RuntimeError(
            "配置已冻结且与新配置不一致："
            f"{target} (sha256={existing_digest[:12]}...) vs 当前 ({digest[:12]}...)。"
            "如确需变更请显式 allow_new_version=True，旧版本会归档且不可覆盖。"
        )

    if existing_digest is not None and refreeze:
        # 显式 refreeze 也保留旧版本，不静默丢弃。
        old_text = target.read_text(encoding="utf-8")
        old_digest = _sha256_text(old_text)
        if not any(item.get("sha256") == old_digest for item in history):
            old_version = f"v{len(history) + 1}"
            history.append(
                {
                    "version": old_version,
                    "sha256": old_digest,
                    "frozen_at": _utc_now(),
                    "path": str(
                        versions_dir / f"config_{old_version}_{old_digest[:12]}.json"
                    ),
                    "run_ids": [],
                    "note": "refreeze 前归档",
                }
            )
            (versions_dir / f"config_{old_version}_{old_digest[:12]}.json").write_text(
                old_text, encoding="utf-8"
            )

    version = f"v{len(history) + 1}"
    entry = {
        "version": version,
        "sha256": digest,
        "frozen_at": _utc_now(),
        "path": str(target),
        "run_ids": [run_id] if run_id else [],
    }
    history.append(entry)
    target.write_text(text, encoding="utf-8")
    sidecar.write_text(digest + "\n", encoding="utf-8")
    (versions_dir / f"config_{version}_{digest[:12]}.json").write_text(
        text, encoding="utf-8"
    )
    history_path.write_text(canonical_json(history), encoding="utf-8")
    return {
        "path": str(target),
        "sha256": digest,
        "version": version,
        "frozen_at": entry["frozen_at"],
    }


def load_frozen_signature(out_dir: str | Path) -> dict:
    target = Path(out_dir) / "config_frozen.json"
    sidecar = target.with_suffix(".json.sha256")
    if not target.is_file() or not sidecar.is_file():
        return {}
    text = target.read_text(encoding="utf-8")
    return {"path": str(target), "sha256": _sha256_text(text)}


__all__ = [
    "QUALITY_COLUMNS",
    "QualityReport",
    "build_bundle",
    "canonical_json",
    "freeze_config",
    "is_standard_usdt_perp",
    "load_cohort",
    "load_frozen_signature",
    "select_liquidity_cohort",
    "write_cohort",
]
