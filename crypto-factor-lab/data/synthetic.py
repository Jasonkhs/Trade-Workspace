"""固定种子合成数据生成器。

生成的数据刻意包含研究链路必须处理的现实特征：

- UTC 日线：``date`` 是已收盘日线的 bar_end 决策标签（UTC 00:00），
  默认 ``available_at = date``，因此信号在 T 就能看到 ``close[T]``。
- 随机上市（含样本开始前已上市与样本内新上市）、随机退市，退市前先有公告，
  退市日保留一根可结算的“回收价”日线（含接近归零的清算样本），之后不再交易。
- 稳定币与包装币（由 ``is_stablecoin`` / ``is_wrapped`` 标记，而非按名字猜）。
- 市值晚发布（默认 ``date + 6h`` 才可见，标签 T 只能看到更早一期市值）并带后续修订版本。
- 资金费率事件：每个 UTC 日 00/08/16 共三次真实时刻，与近期动量相关；结算即公开。
- 解锁日程：解锁事件日的记录在事件之前公布（``available_at`` 早于 ``date``），
  部分日程公布较晚，便于构造“未来计划已知 / 尚未公布”的对照。

- 固定包含一个明确的 BTC 基准（默认 ``BTC``）：其收益就是生成器的共同市场因子，
  其余标的围绕该基准取 beta；BTC 非稳定币/非包装币、全样本存活、上市历史 >= 90 天、
  永续合约在样本开始前上线（因此全程 ``shortable``）。其余随机币仍保留随机上市、
  退市与样本内新上线永续的样本。

固定 ``seed`` 时输出逐字节可复现。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .schema import DataBundle

SECTORS: tuple[str, ...] = ("L1", "L2", "DeFi", "AI", "Meme", "GameFi")

PRICE_COLUMNS = [
    "date",
    "symbol",
    "open",
    "high",
    "low",
    "close",
    "volume_usd",
    "available_at",
]
MARKET_COLUMNS = ["date", "symbol", "circ_mcap", "sector", "available_at"]
DERIVS_COLUMNS = [
    "date",
    "symbol",
    "funding_rate_8h",
    "open_interest_usd",
    "available_at",
]
META_COLUMNS = [
    "symbol",
    "listing_date",
    "perp_listing_date",
    "delisting_date",
    "is_stablecoin",
    "is_wrapped",
    "delist_reason",
    "delist_recovery_price",
    "available_at",
]
UNLOCK_COLUMNS = [
    "date",
    "symbol",
    "unlock_amount_next_30d",
    "circ_supply",
    "available_at",
]


@dataclass(frozen=True)
class SyntheticParams:
    """合成器参数（全部来自配置，禁止散落硬编码）。"""

    seed: int = 20261126
    start_date: str = "2022-01-03"
    n_days: int = 420
    n_symbols: int = 110
    n_stablecoins: int = 4
    n_wrapped: int = 4
    symbol_prefix: str = "SYN"
    btc_symbol: str = "BTC"
    benchmark_listing_days: int = 1000
    prelisting_share: float = 0.65
    delisting_rate: float = 0.16
    perp_share: float = 0.78
    unlock_share: float = 0.60
    market_daily_vol: float = 0.035
    sector_daily_vol: float = 0.02
    crash_windows: int = 4
    mcap_publication_lag_hours: int = 6
    funding_publication_lag_minutes: int = 0
    revision_rate: float = 0.02
    announce_lead_days: tuple[int, int] = (4, 10)
    unlock_lead_days: tuple[int, int] = (5, 60)
    recovery_range: tuple[float, float] = (0.002, 0.25)
    min_life_days: int = 45

    @classmethod
    def from_config(cls, config: dict | None) -> SyntheticParams:
        """从完整配置或 ``synthetic`` 子配置构造参数。"""

        section = _synthetic_section(config)
        fields = {item.name for item in cls.__dataclass_fields__.values()}
        known = {key: value for key, value in section.items() if key in fields}
        if "announce_lead_days" in known:
            known["announce_lead_days"] = tuple(known["announce_lead_days"])
        if "unlock_lead_days" in known:
            known["unlock_lead_days"] = tuple(known["unlock_lead_days"])
        if "recovery_range" in known:
            known["recovery_range"] = tuple(known["recovery_range"])
        params = cls(**known)
        if params.n_days < 60:
            raise ValueError("synthetic.n_days 至少 60，建议 240~500")
        if params.n_symbols < 10:
            raise ValueError("synthetic.n_symbols 至少 10，建议 100~120")
        if params.n_stablecoins + params.n_wrapped + 1 > params.n_symbols:
            raise ValueError("n_symbols 必须至少容纳 1 个 BTC 基准 + 稳定币 + 包装币")
        if params.btc_symbol == f"{params.symbol_prefix}001":
            raise ValueError("btc_symbol 不能与随机币命名冲突（前缀 + 001）")
        return params


def _synthetic_section(config: dict | None) -> dict:
    if config is None:
        return {}
    if "synthetic" in config and isinstance(config["synthetic"], dict):
        return config["synthetic"]
    data_section = config.get("data")
    if isinstance(data_section, dict) and isinstance(
        data_section.get("synthetic"), dict
    ):
        return data_section["synthetic"]
    return {
        key: value
        for key, value in config.items()
        if key != "seed" or isinstance(value, int)
    }


@dataclass
class SymbolSpec:
    """单个标的的生存与参数设定（仅在生成器内部使用）。"""

    symbol: str
    kind: str
    sector: str
    sector_idx: int
    listing_idx: int
    initial_price: float
    initial_mcap: float
    adv_usd: float
    beta: float = 0.0
    sector_beta: float = 0.0
    idio_vol: float = 0.03
    drift: float = 0.0
    oi_ratio: float = 0.05
    delist_idx: int | None = None
    announce_idx: int | None = None
    perp_idx: int | None = None
    recovery: float = 0.0
    unlock_events: list[tuple[int, float, int]] = field(default_factory=list)


def _sub_rng(seed: int, *keys: int) -> np.random.Generator:
    return np.random.default_rng(np.random.SeedSequence(seed, spawn_key=keys))


def _simulate_market(
    params: SyntheticParams, rng: np.random.Generator, dates: pd.DatetimeIndex
) -> tuple[np.ndarray, np.ndarray]:
    """共同市场因子（波动聚集 + 若干下跌窗口）与板块因子。"""

    n = len(dates)
    base = max(params.market_daily_vol, 1e-4)
    shocks = rng.standard_t(4, size=n) / np.sqrt(2.0)
    log_vol = np.full(n, np.log(base))
    for t in range(1, n):
        log_vol[t] = (
            0.94 * log_vol[t - 1] + 0.06 * np.log(base) + 0.10 * abs(shocks[t - 1])
        )
    drift = np.zeros(n)
    for _ in range(max(int(params.crash_windows), 0)):
        start = int(rng.integers(20, max(21, n - 20)))
        length = int(rng.integers(4, 12))
        drift[start : start + length] -= float(rng.uniform(0.008, 0.02))
        log_vol[start : start + length] += 0.35
    market = np.exp(log_vol) * shocks + drift
    sector = rng.normal(0.0, params.sector_daily_vol, size=(n, len(SECTORS)))
    return market, sector


def _build_specs(
    params: SyntheticParams, rng: np.random.Generator, dates: pd.DatetimeIndex
) -> list[SymbolSpec]:
    """构造上市/退市/合约上线/解锁日程；退市公告一定早于退市日。"""

    n = len(dates)
    normal_quota = params.n_symbols - 1 - params.n_stablecoins - params.n_wrapped
    if normal_quota < 1:
        raise ValueError(
            "至少需要 1 个随机币，请检查 n_symbols/n_stablecoins/n_wrapped"
        )

    benchmark = _base_spec(params, rng, params.btc_symbol, "benchmark", 0, n)
    specs: list[SymbolSpec] = [benchmark]

    for i in range(params.n_symbols - 1):
        symbol = f"{params.symbol_prefix}{i + 1:03d}"
        if i < params.n_stablecoins:
            kind = "stablecoin"
        elif i < params.n_stablecoins + params.n_wrapped:
            kind = "wrapped"
        else:
            kind = "normal"

        spec = _base_spec(params, rng, symbol, kind, i + 1, n)
        if kind == "normal":
            _assign_delisting(params, rng, spec, n)
            _assign_perp(params, rng, spec)
            _assign_unlocks(params, rng, spec, n)
        elif kind == "wrapped":
            _assign_perp(params, rng, spec)
        specs.append(spec)

    _ensure_required_cases(params, rng, specs, n, normal_quota)
    return specs


def _base_spec(
    params: SyntheticParams,
    rng: np.random.Generator,
    symbol: str,
    kind: str,
    index: int,
    n: int,
) -> SymbolSpec:
    if kind == "benchmark":
        listing_idx = -int(params.benchmark_listing_days)
        return SymbolSpec(
            symbol=symbol,
            kind="benchmark",
            sector="Benchmark",
            sector_idx=0,
            listing_idx=listing_idx,
            initial_price=30_000.0,
            initial_mcap=6e11,
            adv_usd=2e9,
            beta=1.0,
            sector_beta=0.0,
            idio_vol=0.0,
            drift=0.0,
            perp_idx=listing_idx + 30,
        )
    if kind == "stablecoin":
        sector, sector_idx = "Stablecoin", 0
        listing_idx = -int(rng.integers(600, 1200))
        initial_price = 1.0
        initial_mcap = float(10 ** rng.uniform(10.5, 11.2))
        adv_usd = float(10 ** rng.uniform(8.0, 9.0))
        return SymbolSpec(
            symbol=symbol,
            kind=kind,
            sector=sector,
            sector_idx=sector_idx,
            listing_idx=listing_idx,
            initial_price=initial_price,
            initial_mcap=initial_mcap,
            adv_usd=adv_usd,
            idio_vol=0.0015,
        )
    if kind == "wrapped":
        listing_idx = -int(rng.integers(400, 1000))
        mcap = float(10 ** rng.uniform(8.7, 9.9))
        price = float(10 ** rng.uniform(0.0, 2.0))
        return SymbolSpec(
            symbol=symbol,
            kind=kind,
            sector="Wrapped",
            sector_idx=0,
            listing_idx=listing_idx,
            initial_price=price,
            initial_mcap=mcap,
            adv_usd=float(10 ** rng.uniform(6.5, 8.0)),
            beta=1.0,
            idio_vol=0.006,
        )

    sector_idx = int(rng.integers(0, len(SECTORS)))
    if rng.random() < params.prelisting_share:
        listing_idx = -int(rng.integers(120, 900))
    else:
        listing_idx = int(rng.integers(20, max(21, n - 140)))
    return SymbolSpec(
        symbol=symbol,
        kind=kind,
        sector=SECTORS[sector_idx],
        sector_idx=sector_idx,
        listing_idx=listing_idx,
        initial_price=float(10 ** rng.uniform(-1.5, 2.0)),
        initial_mcap=float(10 ** rng.uniform(7.0, 10.6)),
        adv_usd=float(10 ** rng.uniform(6.4, 8.3)),
        beta=float(rng.uniform(0.6, 1.6)),
        sector_beta=float(rng.uniform(0.5, 1.5)),
        idio_vol=float(rng.uniform(0.02, 0.055)),
        drift=float(rng.normal(0.0, 0.0008)),
        oi_ratio=float(rng.uniform(0.02, 0.20)),
    )


def _assign_delisting(
    params: SyntheticParams, rng: np.random.Generator, spec: SymbolSpec, n: int
) -> None:
    earliest = max(spec.listing_idx + params.min_life_days, 10)
    latest = n - 3
    if latest <= earliest or rng.random() >= params.delisting_rate:
        return
    spec.delist_idx = int(rng.integers(earliest, latest))
    lead = int(rng.integers(*params.announce_lead_days))
    spec.announce_idx = max(spec.listing_idx + 1, spec.delist_idx - lead)
    spec.recovery = float(rng.uniform(*params.recovery_range))
    if rng.random() < 0.15:
        spec.recovery = float(rng.uniform(0.0005, 0.003))


def _assign_perp(
    params: SyntheticParams, rng: np.random.Generator, spec: SymbolSpec
) -> None:
    if rng.random() >= params.perp_share:
        return
    perp_idx = spec.listing_idx + int(rng.integers(0, 150))
    if spec.delist_idx is not None:
        perp_idx = min(perp_idx, spec.delist_idx - 5)
    if spec.delist_idx is not None and perp_idx >= spec.delist_idx:
        return
    spec.perp_idx = perp_idx


def _assign_unlocks(
    params: SyntheticParams, rng: np.random.Generator, spec: SymbolSpec, n: int
) -> None:
    if rng.random() >= params.unlock_share:
        return
    cursor = max(spec.listing_idx, 0) + int(rng.integers(120, 260))
    while cursor < n + 90:
        lead = int(rng.integers(*params.unlock_lead_days))
        spec.unlock_events.append(
            (int(cursor), float(rng.uniform(0.01, 0.08)), max(0, int(cursor) - lead))
        )
        cursor += int(rng.integers(60, 120))


def _ensure_required_cases(
    params: SyntheticParams,
    rng: np.random.Generator,
    specs: list[SymbolSpec],
    n: int,
    normal_quota: int,
) -> None:
    """确保样本里至少有一条退市、一条近归零清算，避免验收样本缺失。"""

    assert normal_quota > 0
    alive = [s for s in specs if s.kind == "normal" and s.delist_idx is None]
    if not any(s.delist_idx is not None for s in specs) and alive:
        target = alive[0]
        target.delist_idx = n - 20
        target.announce_idx = n - 27
        target.recovery = 0.05
    if not any(s.delist_idx is not None and s.recovery <= 0.01 for s in specs):
        candidates = [s for s in specs if s.delist_idx is not None] or alive[:1]
        if candidates:
            candidates[0].recovery = 0.001
            if candidates[0].delist_idx is None:  # pragma: no cover - 兜底
                candidates[0].delist_idx = n - 20
                candidates[0].announce_idx = n - 27


def _simulate_price_path(
    params: SyntheticParams,
    dates: pd.DatetimeIndex,
    spec: SymbolSpec,
    market_ret: np.ndarray,
    sector_ret: np.ndarray,
    index: int,
) -> dict[str, Any] | None:
    """模拟单个标的的价格路径、成交额、供应量与市值。"""

    n = len(dates)
    start = max(spec.listing_idx, 0)
    end = n - 1 if spec.delist_idx is None else min(spec.delist_idx, n - 1)
    length = end - start + 1
    if length < 3:
        return None

    rng = _sub_rng(params.seed, 2, index)
    system = (
        spec.beta * market_ret[start : end + 1]
        + spec.sector_beta * sector_ret[start : end + 1, spec.sector_idx]
    )
    if spec.kind == "benchmark":
        # BTC 就是共同市场因子本身：其他币以它为基准取 beta
        log_ret = market_ret[start : end + 1].astype(float).copy()
        log_ret[0] = 0.0
    elif spec.kind == "stablecoin":
        log_ret = rng.normal(0.0, 0.0015, length)
        log_ret[0] = 0.0
    elif spec.kind == "wrapped":
        log_ret = 0.5 * system + rng.normal(0.0, 0.006, length)
    else:
        log_ret = spec.drift + system + rng.normal(0.0, spec.idio_vol, length)

    if spec.announce_idx is not None:
        rel = spec.announce_idx - start
        if 0 <= rel < length - 1:
            log_ret[rel : length - 1] -= 0.012

    close = spec.initial_price * np.exp(np.cumsum(log_ret))
    open_ = np.empty(length)
    open_[0] = spec.initial_price * float(np.exp(rng.normal(0.0, 0.01)))
    open_[1:] = close[:-1] * np.exp(
        rng.normal(0.0, max(0.002, 0.2 * spec.idio_vol), length - 1)
    )
    spread = np.abs(rng.normal(0.0, max(0.004, 2.0 * spec.idio_vol), length))
    high = np.maximum(open_, close) * np.exp(spread)
    low = np.minimum(open_, close) * np.exp(-spread)

    if spec.delist_idx is not None and spec.delist_idx >= start:
        previous = close[-2]
        open_[-1] = previous * float(np.exp(rng.normal(-0.2, 0.12)))
        close[-1] = max(previous * spec.recovery, 1e-6)
        high[-1] = max(open_[-1], close[-1]) * (1.0 + abs(rng.normal(0.0, 0.05)))
        low[-1] = min(open_[-1], close[-1]) * (1.0 - abs(rng.normal(0.0, 0.05)))

    low = np.maximum(low, 1e-9)
    volume = (
        spec.adv_usd
        * np.exp(rng.normal(0.0, 0.35, length))
        * (1.0 + 3.0 * np.abs(log_ret))
    )
    if spec.delist_idx is not None and spec.delist_idx >= start:
        volume[-1] *= 3.0

    supply = np.full(length, spec.initial_mcap / spec.initial_price)
    for event_idx, ratio, _ in spec.unlock_events:
        rel = event_idx - start
        if 0 <= rel < length:
            supply[rel:] *= 1.0 + ratio

    return {
        "start": start,
        "end": end,
        "close": close,
        "open": open_,
        "high": high,
        "low": low,
        "volume": volume,
        "supply": supply,
        "mcap": close * supply,
        "last_close": float(close[-1]),
        "last_mcap": float(close[-1] * supply[-1]),
    }


def _price_rows(
    dates: pd.DatetimeIndex, spec: SymbolSpec, path: dict[str, Any]
) -> pd.DataFrame:
    index = np.arange(path["start"], path["end"] + 1)
    day = dates[index]
    return pd.DataFrame(
        {
            "date": day,
            "symbol": spec.symbol,
            "open": np.maximum(path["open"], 1e-9),
            "high": np.maximum(path["high"], 1e-9),
            "low": path["low"],
            "close": path["close"],
            "volume_usd": path["volume"],
            "available_at": day,
        }
    )


def _market_rows(
    params: SyntheticParams,
    dates: pd.DatetimeIndex,
    spec: SymbolSpec,
    path: dict[str, Any],
) -> pd.DataFrame:
    index = np.arange(path["start"], path["end"] + 1)
    day = dates[index]
    lag = pd.Timedelta(hours=params.mcap_publication_lag_hours)
    return pd.DataFrame(
        {
            "date": day,
            "symbol": spec.symbol,
            "circ_mcap": path["mcap"],
            "sector": spec.sector,
            "available_at": day + lag,
        }
    )


def _apply_market_revisions(
    params: SyntheticParams, rng: np.random.Generator, rows: pd.DataFrame
) -> pd.DataFrame:
    """给一小部分市值记录追加更晚发布的修订版本（同 date,symbol 多版本）。"""

    if rows.empty or params.revision_rate <= 0:
        return rows
    mask = rng.random(len(rows)) < params.revision_rate
    if not mask.any():
        return rows
    revised = rows.loc[mask].copy()
    count = int(mask.sum())
    revised["circ_mcap"] = revised["circ_mcap"] * (1.0 + rng.normal(0.0, 0.04, count))
    revised["available_at"] = revised["available_at"] + pd.to_timedelta(
        rng.integers(48, 168, count), unit="h"
    )
    return pd.concat([rows, revised], ignore_index=True)


def _derivs_rows(
    params: SyntheticParams,
    dates: pd.DatetimeIndex,
    spec: SymbolSpec,
    path: dict[str, Any],
    index: int,
) -> pd.DataFrame:
    if spec.perp_idx is None:
        return pd.DataFrame(columns=DERIVS_COLUMNS)
    start = path["start"]
    perp_start = max(spec.perp_idx, start)
    end = path["end"]
    if perp_start >= end:
        return pd.DataFrame(columns=DERIVS_COLUMNS)

    days = np.arange(perp_start, end)
    position = days - start
    close = path["close"]
    momentum = np.array(
        [
            np.log(close[pos] / close[max(pos - 7, 0)]) if pos >= 7 else 0.0
            for pos in position
        ]
    )
    rng = _sub_rng(params.seed, 3, index)
    rate = np.clip(
        0.00008 + 0.03 * momentum + rng.normal(0.0, 0.00025, len(days)), -0.003, 0.003
    )
    open_interest = (
        path["mcap"][position]
        * spec.oi_ratio
        * np.exp(rng.normal(0.0, 0.2, len(days)))
        * (1.0 + 0.5 * momentum)
    )

    offsets = np.array([0, 8, 16], dtype="timedelta64[h]")
    day_ns = (
        dates[days].tz_convert("UTC").tz_localize(None).to_numpy(dtype="datetime64[ns]")
    )
    event_ts = (day_ns[:, None] + offsets[None, :]).reshape(-1)
    stamp = pd.DatetimeIndex(event_ts).tz_localize("UTC")
    lag = pd.Timedelta(minutes=params.funding_publication_lag_minutes)
    return pd.DataFrame(
        {
            "date": stamp,
            "symbol": spec.symbol,
            "funding_rate_8h": np.repeat(rate, 3),
            "open_interest_usd": np.repeat(open_interest, 3),
            "available_at": stamp + lag,
        }
    )


def _unlock_rows(dates: pd.DatetimeIndex, spec: SymbolSpec) -> pd.DataFrame:
    """解锁事件日记录；``available_at`` 为公布时间，早于事件日。"""

    if not spec.unlock_events:
        return pd.DataFrame(columns=UNLOCK_COLUMNS)
    supply = spec.initial_mcap / spec.initial_price
    rows = []
    for event_idx, ratio, announce_idx in sorted(spec.unlock_events):
        announce = dates[0] + pd.Timedelta(days=int(announce_idx))
        event = dates[0] + pd.Timedelta(days=int(event_idx))
        rows.append(
            {
                "date": event,
                "symbol": spec.symbol,
                "unlock_amount_next_30d": float(ratio) * supply,
                "circ_supply": float(supply),
                "available_at": announce,
            }
        )
        supply *= 1.0 + ratio
    return pd.DataFrame(rows)


def _meta_rows(dates: pd.DatetimeIndex, spec: SymbolSpec) -> list[dict[str, Any]]:
    """多版本 meta：上市版本不含退市信息，公告后才新增退市日期。"""

    listing = dates[0] + pd.Timedelta(days=int(spec.listing_idx))
    perp = (
        None
        if spec.perp_idx is None
        else dates[0] + pd.Timedelta(days=int(spec.perp_idx))
    )
    base: dict[str, Any] = {
        "symbol": spec.symbol,
        "listing_date": listing,
        "perp_listing_date": pd.NaT if perp is None else perp,
        "delisting_date": pd.NaT,
        "is_stablecoin": spec.kind == "stablecoin",
        "is_wrapped": spec.kind == "wrapped",
        "delist_reason": None,
        "delist_recovery_price": np.nan,
        "available_at": listing - pd.Timedelta(days=3),
    }
    rows = [dict(base)]
    if spec.delist_idx is not None and spec.announce_idx is not None:
        delist_day = dates[0] + pd.Timedelta(days=int(spec.delist_idx))
        announced = dict(base)
        announced.update(
            {
                "delisting_date": delist_day,
                "delist_reason": "exchange_delisting",
                "available_at": dates[0] + pd.Timedelta(days=int(spec.announce_idx)),
            }
        )
        settled = dict(announced)
        settled.update(
            {
                "delist_reason": "liquidation",
                "delist_recovery_price": float(spec.recovery),
                "available_at": delist_day,
            }
        )
        rows.extend([announced, settled])
    return rows


def _concat(frames: list[pd.DataFrame], columns: list[str]) -> pd.DataFrame:
    usable = [frame for frame in frames if not frame.empty]
    if not usable:
        return pd.DataFrame(columns=columns)
    return pd.concat(usable, ignore_index=True)


def generate_synthetic(config: dict) -> DataBundle:
    """按配置生成完整合成数据包（固定 ``seed`` 可逐字节复现）。"""

    params = SyntheticParams.from_config(config)
    dates = pd.date_range(
        start=pd.Timestamp(params.start_date, tz="UTC"),
        periods=int(params.n_days),
        freq="D",
    )
    market_ret, sector_ret = _simulate_market(params, _sub_rng(params.seed, 0), dates)
    specs = _build_specs(params, _sub_rng(params.seed, 1), dates)
    revision_rng = _sub_rng(params.seed, 4)

    prices, market, derivs, meta, unlocks = [], [], [], [], []
    for index, spec in enumerate(specs):
        path = _simulate_price_path(params, dates, spec, market_ret, sector_ret, index)
        if path is None:  # pragma: no cover - 参数极端时才会发生
            continue
        prices.append(_price_rows(dates, spec, path))
        market.append(
            _apply_market_revisions(
                params, revision_rng, _market_rows(params, dates, spec, path)
            )
        )
        derivs.append(_derivs_rows(params, dates, spec, path, index))
        meta.extend(_meta_rows(dates, spec))
        unlocks.append(_unlock_rows(dates, spec))

    return DataBundle(
        prices=_concat(prices, PRICE_COLUMNS),
        market=_concat(market, MARKET_COLUMNS),
        derivs=_concat(derivs, DERIVS_COLUMNS),
        meta=pd.DataFrame(meta, columns=META_COLUMNS),
        unlocks=_concat(unlocks, UNLOCK_COLUMNS),
    )
