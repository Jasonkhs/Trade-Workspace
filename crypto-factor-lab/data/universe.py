"""动态币池筛选与逐期审计。

规则按“先可得、再资格、最后排序”的顺序执行，任一标的不满条件即记录唯一主原因
（``reason``），因此审计表既能复现入选名单，也能解释每个标的为什么被剔除。

硬约束：

- 只用 ``as_of`` 当时可见的 meta（退市公告要等 ``available_at`` 之后才生效），
  绝不按最终存活状态全局过滤历史。
- 上市不足 ``min_listing_days`` 的标的不入选；合约上线只决定 ``shortable``，
  是否把“无永续”作为剔除条件由 ``require_perp_listing`` 控制。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .pit import (
    PITDataLoader,
    asof_panel,
    latest_known_panel,
    meta_panel,
    normalize_dates,
)

AUDIT_COLUMNS = [
    "date",
    "symbol",
    "eligible",
    "reason",
    "rank",
    "circ_mcap",
    "adv_usd",
    "listing_age_days",
    "shortable",
    "sector",
    "rank_key",
]


@dataclass(frozen=True)
class UniverseParams:
    """币池参数（来自 ``config['universe']``）。

    ``rank_by`` 决定排序键：

    - ``circ_mcap``（默认）：按最近可见流通市值降序，历史行为不变。
    - ``adv_usd``：无 PIT 市值时的显式流动性池，按 ``adv_window_days`` 平均成交额降序；
      此时 ``missing_market_cap`` 不再是剔除原因，池名应表述为流动性池而非市值池。
    """

    top_n: int = 100
    min_adv_usd: float = 5_000_000.0
    adv_window_days: int = 30
    min_listing_days: int = 90
    exclude_stablecoins: bool = True
    exclude_wrapped: bool = True
    require_perp_listing: bool = False
    rank_by: str = "circ_mcap"
    fixed_members: tuple[str, ...] = ()


def universe_params(config: dict | None) -> UniverseParams:
    """从配置解析币池参数，未知键忽略。"""

    section = dict((config or {}).get("universe", {}))
    fields = {item.name for item in UniverseParams.__dataclass_fields__.values()}
    values = {key: value for key, value in section.items() if key in fields}
    cohort_path = section.get("fixed_members_path")
    if cohort_path and not values.get("fixed_members"):
        path = Path(str(cohort_path))
        if not path.is_file():
            raise FileNotFoundError(f"universe.fixed_members_path 不存在：{path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        values["fixed_members"] = tuple(str(item) for item in payload["selected"])
    if "fixed_members" in values and values["fixed_members"] is not None:
        values["fixed_members"] = tuple(str(item) for item in values["fixed_members"])
    params = UniverseParams(**values)
    if params.rank_by not in {"circ_mcap", "adv_usd"}:
        raise ValueError(
            f"universe.rank_by 只支持 circ_mcap/adv_usd，实际 {params.rank_by!r}"
        )
    return params


def _symbols(loader: PITDataLoader) -> list[str]:
    return loader.symbols()


def _history_dates(
    loader: PITDataLoader, eval_dates: pd.DatetimeIndex, window: int
) -> pd.DatetimeIndex:
    price_dates = loader.price_dates()
    start = eval_dates.min() - pd.Timedelta(days=int(window) + 10)
    history = price_dates[(price_dates >= start) & (price_dates <= eval_dates.max())]
    return history.union(eval_dates).sort_values()


def _latest_sector(
    loader: PITDataLoader, date: pd.Timestamp, symbols: list[str]
) -> pd.Series:
    """板块通常不随时间变化：取截至评估日最近一条 market 记录的 sector。"""

    market = loader.get_table("market", date)
    if market.empty:
        return pd.Series("UNKNOWN", index=symbols, dtype=object)
    latest = market.sort_values("date").drop_duplicates("symbol", keep="last")
    return (
        latest.set_index("symbol")["sector"]
        .reindex(symbols)
        .fillna("UNKNOWN")
        .astype(object)
    )


def _load_panels(
    loader: PITDataLoader, eval_dates: pd.DatetimeIndex, params: UniverseParams
) -> dict[str, pd.DataFrame]:
    symbols = _symbols(loader)
    history = _history_dates(loader, eval_dates, params.adv_window_days)

    price_panels = asof_panel(
        loader.bundle.prices, ["close", "volume_usd"], history, symbols
    )
    window = max(int(params.adv_window_days), 1)
    adv = (
        price_panels["volume_usd"]
        .rolling(window, min_periods=max(5, window // 3))
        .mean()
    )

    mcap_panels = latest_known_panel(
        loader.bundle.market, ["circ_mcap"], eval_dates, symbols
    )
    sector_row = _latest_sector(loader, eval_dates.max(), symbols)
    meta = meta_panel(
        loader.bundle.meta,
        eval_dates,
        symbols,
        [
            "listing_date",
            "perp_listing_date",
            "delisting_date",
            "is_stablecoin",
            "is_wrapped",
        ],
        datetime_columns=("listing_date", "perp_listing_date", "delisting_date"),
    )
    meta_dates = {
        key: meta[key]
        for key in ("listing_date", "perp_listing_date", "delisting_date")
    }
    flags = {
        key: meta[key].astype(object).fillna(False).astype(bool)
        for key in ("is_stablecoin", "is_wrapped")
    }

    return {
        "close": price_panels["close"].reindex(eval_dates),
        "adv": adv.reindex(eval_dates),
        "circ_mcap": mcap_panels["circ_mcap"].reindex(eval_dates),
        "sector": pd.DataFrame(
            np.tile(sector_row.to_numpy(dtype=object), (len(eval_dates), 1)),
            index=eval_dates,
            columns=symbols,
        ),
        "listing_date": meta_dates["listing_date"],
        "perp_listing_date": meta_dates["perp_listing_date"],
        "delisting_date": meta_dates["delisting_date"],
        "is_stablecoin": flags["is_stablecoin"],
        "is_wrapped": flags["is_wrapped"],
    }


def _mark(reason: np.ndarray, mask: np.ndarray, label: str) -> None:
    """给尚未标记原因的标的写入主原因（先到先得，保留首要原因）。"""

    target = mask & (reason == "")
    reason[target] = label


def _naive_ns(series: pd.Series) -> np.ndarray:
    """带时区时间列 -> UTC 朴素 datetime64 数组，供 numpy 比较。"""

    return (
        series.dt.tz_convert("UTC")
        .dt.tz_localize(None)
        .to_numpy(dtype="datetime64[ns]")
    )


def _scalar_ns(value) -> np.datetime64:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert("UTC").tz_localize(None)
    return np.datetime64(stamp)


def _evaluate_date(
    date: pd.Timestamp, panels: dict[str, pd.DataFrame], params: UniverseParams
) -> pd.DataFrame:
    listing = panels["listing_date"].loc[date]
    perp = panels["perp_listing_date"].loc[date]
    delisting = panels["delisting_date"].loc[date]
    stable = panels["is_stablecoin"].loc[date]
    wrapped = panels["is_wrapped"].loc[date]
    close = panels["close"].loc[date]
    adv = panels["adv"].loc[date]
    mcap = panels["circ_mcap"].loc[date]
    sector = panels["sector"].loc[date]

    symbols = close.index.to_numpy()
    count = len(symbols)
    reason = np.full(count, "", dtype=object)
    rank = np.full(count, np.nan, dtype="float64")

    listing_clean = pd.to_datetime(listing, utc=True, errors="coerce")
    perp_clean = pd.to_datetime(perp, utc=True, errors="coerce")
    delist_clean = pd.to_datetime(delisting, utc=True, errors="coerce")
    date_ns = _scalar_ns(date)
    listing_ns = _naive_ns(listing_clean)
    perp_ns = _naive_ns(perp_clean)
    delist_ns = _naive_ns(delist_clean)
    has_listing = ~pd.isna(listing_ns)
    age = (pd.Timestamp(date) - listing_clean).dt.days.to_numpy(dtype="float64")
    shortable = (~pd.isna(perp_ns)) & (perp_ns <= date_ns)

    _mark(reason, ~has_listing, "no_meta")
    _mark(reason, (~pd.isna(delist_ns)) & (delist_ns < date_ns), "delisted")
    _mark(reason, has_listing & (listing_ns > date_ns), "not_listed")
    if params.exclude_stablecoins:
        _mark(reason, stable.to_numpy(dtype=bool), "stablecoin")
    if params.exclude_wrapped:
        _mark(reason, wrapped.to_numpy(dtype=bool), "wrapped")
    _mark(reason, has_listing & (age < params.min_listing_days), "listing_age_lt_min")
    _mark(reason, close.isna().to_numpy(), "no_price_history")
    if params.rank_by == "circ_mcap":
        _mark(reason, mcap.isna().to_numpy(), "missing_market_cap")
    _mark(
        reason,
        adv.isna().to_numpy() | (adv.to_numpy(dtype="float64") < params.min_adv_usd),
        "adv_below_min",
    )
    if params.require_perp_listing:
        _mark(reason, ~shortable, "perp_not_listed")
    if params.fixed_members:
        members = np.isin(symbols, np.asarray(params.fixed_members, dtype=object))
        _mark(reason, ~members, "not_in_frozen_cohort")

    rank_key = (
        mcap.to_numpy(dtype="float64")
        if params.rank_by == "circ_mcap"
        else adv.to_numpy(dtype="float64")
    )
    rank = _assign_rank(rank, reason, rank_key, params.top_n)

    eligible = (reason == "") & (rank <= params.top_n) & np.isfinite(rank)
    _mark(reason, ~eligible & (reason == ""), "rank_beyond_top_n")

    return pd.DataFrame(
        {
            "date": date,
            "symbol": symbols,
            "eligible": eligible,
            "reason": reason,
            "rank": rank,
            "circ_mcap": mcap.to_numpy(dtype="float64"),
            "adv_usd": adv.to_numpy(dtype="float64"),
            "listing_age_days": age,
            "shortable": shortable,
            "sector": sector.to_numpy(dtype=object),
            "rank_key": rank_key,
        }
    )


def _assign_rank(
    rank: np.ndarray, reason: np.ndarray, key: np.ndarray, top_n: int
) -> np.ndarray:
    """在通过资格筛选的标的里按 ``rank_by`` 键降序排名（默认市值，可为 ADV）。"""

    candidates = np.flatnonzero((reason == "") & np.isfinite(key))
    if candidates.size == 0:
        return rank
    order = candidates[np.argsort(-key[candidates], kind="stable")]
    rank[order] = np.arange(1, order.size + 1, dtype="float64")
    return rank


def build_universe_panel(
    loader: PITDataLoader, dates: Iterable, config: dict | None
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """逐期构造币池，返回 ``(eligible 布尔宽表, 审计长表)``。"""

    eval_dates = normalize_dates(dates)
    params = universe_params(config)
    if eval_dates.empty:
        symbols = _symbols(loader)
        empty = pd.DataFrame(False, index=eval_dates, columns=symbols)
        return empty, pd.DataFrame(columns=AUDIT_COLUMNS)

    panels = _load_panels(loader, eval_dates, params)
    audit = pd.concat(
        [_evaluate_date(date, panels, params) for date in eval_dates],
        ignore_index=True,
    )
    audit = audit.sort_values(
        ["date", "eligible", "rank", "symbol"],
        ascending=[True, False, True, True],
        kind="stable",
    ).reset_index(drop=True)

    eligible = (
        audit.pivot(index="date", columns="symbol", values="eligible")
        .reindex(index=eval_dates)
        .fillna(False)
        .astype(bool)
    )
    return eligible, audit


def get_universe(
    loader: PITDataLoader, date: pd.Timestamp, config: dict | None
) -> tuple[list[str], pd.DataFrame]:
    """单期币池：返回按排名排序的标的列表与逐标的审计表。"""

    _eligible, audit = build_universe_panel(loader, [date], config)
    selected = audit.loc[audit["eligible"]].sort_values("rank", kind="stable")
    return selected["symbol"].tolist(), audit
