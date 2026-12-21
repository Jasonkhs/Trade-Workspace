"""独立测试者 v3 回归：PIT 断档结算、零成交 bar 禁止成交、无价日不计资金费。

对应 .agentdocs/public-fix-handoff.md §6.7 的 P1 核查（v2 结果作废的三个原因）：

1. 同一 symbol 存在多个 PIT meta 版本 + 中途断档时，第一段持仓必须按“当日可见”的
   ``delisting_date`` 在末根 bar 之后的首个无价日结算一次；不得被最终版本
   （``delisting_date=NaT``）覆盖，从而以陈旧价格穿越 gap，并在 gap 里按陈旧价格
   产生资金费现金流。
2. 有 open 但 ``volume_usd<=0`` 的 bar 不允许开仓/平仓产生市场成交
   （``delist_settlement`` 结算记录是记账，不算市场成交）。
3. 无价格日不得用陈旧价格造资金费现金流；跳过资金费必须有显式诊断记录
   （v3 口径：记录而非假装支付）。

全部用例只用本地合成 ``DataBundle`` + ``run_backtest``：无网络、无真实回测、
不读凭据、不改业务代码。断言的是**正确行为**，若实现不满足会失败（不 pin 现状）：
第 4 个用例当前失败即已报告的 P2 缺陷（缺“资金费因缺价跳过”的显式诊断），
实现方补上诊断后自动转绿。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from test_public_data_contract import _mini_config

from backtest import run_backtest
from data import DataBundle
from data.pit import PITDataLoader

UTC = "UTC"
D0 = pd.Timestamp("2024-01-01", tz="UTC")  # 第 0 根 bar 的 open 时刻
N_DAYS = 30  # 标签 2024-01-02 .. 2024-01-31
DECISION_START = 4  # ADV 要 5 个有效成交额观测，第 5 个标签起才有决策
FUNDING_RATE = 0.0001  # 每个 08:00/16:00 真实结算事件的原始费率
REBALANCE_DAYS = 7


def _label(k: int) -> pd.Timestamp:
    """bar 序号 k（bar_open = D0 + k 天）对应的 bar_end 决策标签。"""

    return D0 + pd.Timedelta(days=k + 1)


def _price_row(
    symbol: str,
    k: int,
    *,
    close: float = 100.0,
    volume: float = 5e6,
) -> dict:
    """一根完整日线；open=high=low=close 便于手算，volume 可置 0 造零成交 bar。"""

    label = _label(k)
    return {
        "date": label,
        "symbol": symbol,
        "open": float(close),
        "high": float(close),
        "low": float(close),
        "close": float(close),
        "volume_usd": float(volume),
        "available_at": label,
        "bar_open_time": D0 + pd.Timedelta(days=k),
        "bar_end": label,
    }


def _funding_rows(symbol: str, days: list[int], *, rate: float) -> list[dict]:
    """每个 bar 的 08:00 / 16:00 两个真实结算事件（ceil 到该 bar 的标签日）。"""

    rows = []
    for k in days:
        bar_open = D0 + pd.Timedelta(days=k)
        for hours in (8, 16):
            calc = bar_open + pd.Timedelta(hours=hours)
            rows.append(
                {
                    "date": calc,
                    "symbol": symbol,
                    "funding_rate_8h": float(rate),
                    "open_interest_usd": np.nan,
                    "available_at": calc,
                }
            )
    return rows


def _meta_row(
    symbol: str,
    *,
    listing: pd.Timestamp,
    delisting: pd.Timestamp = pd.NaT,
    available_at: pd.Timestamp | None = None,
) -> dict:
    return {
        "symbol": symbol,
        "listing_date": listing,
        "perp_listing_date": listing,
        "delisting_date": delisting,
        "is_stablecoin": False,
        "is_wrapped": False,
        "available_at": listing if available_at is None else available_at,
    }


def _empty_market() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.Series(dtype="datetime64[ns, UTC]"),
            "symbol": pd.Series(dtype=object),
            "circ_mcap": pd.Series(dtype=float),
            "sector": pd.Series(dtype=object),
            "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
        }
    )


def _empty_unlocks() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.Series(dtype="datetime64[ns, UTC]"),
            "symbol": pd.Series(dtype=object),
            "unlock_amount_next_30d": pd.Series(dtype=float),
            "circ_supply": pd.Series(dtype=float),
            "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
        }
    )


def _bundle(prices: list[dict], derivs: list[dict], meta: list[dict]) -> DataBundle:
    return DataBundle(
        prices=pd.DataFrame(prices),
        market=_empty_market(),
        derivs=pd.DataFrame(derivs),
        meta=pd.DataFrame(meta),
        unlocks=_empty_unlocks(),
    )


def _decision_labels(loader: PITDataLoader) -> pd.DatetimeIndex:
    """引擎实际会决策的标签（start = 第 5 个标签，每 7 天一次，delay=2）。"""

    return loader.price_dates()[DECISION_START::REBALANCE_DAYS]


def _market_trades(trades: pd.DataFrame) -> pd.DataFrame:
    """剔除退市结算记账，只保留真实市场成交。"""

    return trades[trades["reason"] != "delist_settlement"]


def _funding_skip_entries(diagnostics: dict, symbol: str) -> list[dict]:
    """收集“资金费因缺价被跳过”的显式记录（不限定实现用的键名）。"""

    entries: list[dict] = []
    for key, value in diagnostics.items():
        if "fund" not in str(key).lower() or not isinstance(value, list):
            continue
        entries.extend(
            item
            for item in value
            if isinstance(item, dict) and str(item.get("symbol", "")) == symbol
        )
    return entries


# --------------------------------------------------------------------------- #
# 1. 多版本 PIT meta + 中途断档：第一段在首个无价日结算恰一次
# --------------------------------------------------------------------------- #
def test_pit_meta_gap_settles_first_segment_once():
    prices, derivs, meta = [], [], []
    listed = D0 - pd.Timedelta(days=120)
    for symbol in ("AAAUSDT", "BBBUSDT", "CCCUSDT"):
        for k in range(N_DAYS):
            prices.append(_price_row(symbol, k))
            derivs.extend(_funding_rows(symbol, [k], rate=0.0))
        meta.append(_meta_row(symbol, listing=listed))

    segment_a = list(range(10))  # 标签 01-02..01-11
    gap_days = list(range(10, 15))  # 2024-01-12..01-16 完全没有 bar
    segment_b = list(range(15, N_DAYS))  # 标签 01-17..01-31（价格跳变到 200）
    for k in segment_a:
        prices.append(_price_row("GAPUSDT", k, close=100.0))
    for k in segment_b:
        prices.append(_price_row("GAPUSDT", k, close=200.0))
    for k in segment_a + gap_days + segment_b:
        derivs.extend(_funding_rows("GAPUSDT", [k], rate=FUNDING_RATE))

    # 同一 symbol 三个 PIT 版本：存活 → 第一段结束（断档）→ 断档后重新上市（NaT）
    meta.append(_meta_row("GAPUSDT", listing=listed))
    meta.append(
        _meta_row(
            "GAPUSDT", listing=listed, delisting=_label(9), available_at=_label(9)
        )
    )
    meta.append(
        _meta_row("GAPUSDT", listing=listed, delisting=pd.NaT, available_at=_label(15))
    )
    bundle = _bundle(prices, derivs, meta)
    loader = PITDataLoader(bundle)

    # fixture 守卫：最终版本确实不再标记退市，否则本用例抓不到“用最终版本”的缺陷
    versions = bundle.meta[bundle.meta["symbol"] == "GAPUSDT"].sort_values(
        "available_at"
    )
    assert len(versions) == 3
    assert pd.isna(versions.iloc[-1]["delisting_date"])
    # 同一时刻的 PIT 视图必须是“段末退市”，而不是最终版本的 NaT
    visible = loader.meta_asof(_label(10))
    assert visible.loc[visible["symbol"] == "GAPUSDT", "delisting_date"].iloc[0] == (
        _label(9)
    )

    scores = pd.DataFrame(
        {"GAPUSDT": 3.0, "AAAUSDT": 2.0, "BBBUSDT": 0.5, "CCCUSDT": -2.0},
        index=_decision_labels(loader),
    )
    assert list(scores.index)[:2] == [_label(4), _label(11)]
    result = run_backtest(loader, scores, _mini_config(), portfolio_method="long_short")
    positions = result["positions"]
    ledger = result["ledger"]
    gap_labels = pd.date_range("2024-01-12", periods=5, tz=UTC)

    settlements = [
        event
        for event in result["diagnostics"]["delist_settlements"]
        if event["symbol"] == "GAPUSDT"
    ]
    assert len(settlements) == 1, f"断档第一段应结算恰一次，实际 {settlements}"
    event = settlements[0]
    assert event["date"] == "2024-01-12", "结算日 = 末根 bar(01-11) 的下一无价日"
    assert event["recovery_mode"] == "last_close"
    assert event["last_close"] == pytest.approx(100.0)
    assert event["price"] == pytest.approx(100.0)
    assert event["units"] == pytest.approx(5_000.0)  # 0.5·1e6/100
    assert event["settlement_pnl_usd"] == pytest.approx(0.0)

    # 结算前最后一段仍持仓；结算后整个 gap 不再持仓（没有陈旧价穿越）
    assert positions.loc[_label(9), "GAPUSDT"] > 0
    assert (positions.loc[gap_labels, "GAPUSDT"] == 0).all()

    # gap 内无价即不可成交：只有结算记账，没有市场成交
    market = _market_trades(result["trades"])
    in_gap = market[market["symbol"] == "GAPUSDT"]
    assert in_gap[in_gap["date"].isin(gap_labels)].empty

    # gap 内 GAPUSDT 确有正费率事件，但组合无持仓/无价 → 不得产生资金费现金流
    gap_events = bundle.derivs[
        (bundle.derivs["symbol"] == "GAPUSDT")
        & (bundle.derivs["date"].dt.ceil("1D").isin(gap_labels))
    ]
    assert gap_events["funding_rate_8h"].sum() > 0
    assert (ledger.loc[gap_labels, "funding_pnl"] == 0.0).all()

    # 新段按“新上市”重新入池，而不是被永久停用；也不产生第二次结算
    assert positions.loc[pd.Timestamp("2024-01-29", tz=UTC), "GAPUSDT"] > 0
    assert len(settlements) == 1


# --------------------------------------------------------------------------- #
# 2. 有 open 但 volume=0 的 bar：不能开仓、也不能平仓产生市场成交
# --------------------------------------------------------------------------- #
ZERO_K = 13  # 标签 2024-01-15：open/close 都在，volume_usd 可为 0


def _zero_volume_case(*, zero_volume: bool) -> DataBundle:
    prices, derivs, meta = [], [], []
    listed = D0 - pd.Timedelta(days=120)
    for symbol in ("ZOPEN", "ZCLOSE", "AAAUSDT"):
        for k in range(N_DAYS):
            blank = zero_volume and symbol != "AAAUSDT" and k == ZERO_K
            prices.append(_price_row(symbol, k, volume=0.0 if blank else 5e6))
            derivs.extend(_funding_rows(symbol, [k], rate=0.0))
        meta.append(_meta_row(symbol, listing=listed))
    return _bundle(prices, derivs, meta)


def test_zero_volume_bar_blocks_open_and_close():
    bundle = _zero_volume_case(zero_volume=True)
    loader = PITDataLoader(bundle)

    labels = _decision_labels(loader)
    # 决策 01-06 → 执行 01-08 建多头；决策 01-13 → 执行 01-15 被零成交 bar 拦住；
    # 决策 01-20 → 执行 01-22 换仓成功（阻塞只作用于当期，不是永久停用）。
    scores = pd.DataFrame(
        {
            "ZOPEN": [0.5, 3.0, 3.0, 3.0],
            "ZCLOSE": [3.0, 0.0, 0.0, 0.0],
            "AAAUSDT": [0.0, 0.0, 0.0, 0.0],
        },
        index=labels,
    )
    assert list(labels) == [
        pd.Timestamp("2024-01-06", tz=UTC),
        pd.Timestamp("2024-01-13", tz=UTC),
        pd.Timestamp("2024-01-20", tz=UTC),
        pd.Timestamp("2024-01-27", tz=UTC),
    ]
    result = run_backtest(loader, scores, _mini_config(), portfolio_method="long_only")
    positions = result["positions"]
    trades = result["trades"]
    zero_label = _label(ZERO_K)

    # 零成交 bar 上 open 是有限价格，所以引擎必须显式拦截（而不是走 untraded）
    zero_bar = bundle.prices[
        (bundle.prices["symbol"] == "ZCLOSE") & (bundle.prices["date"] == zero_label)
    ].iloc[0]
    assert np.isfinite(zero_bar["open"]) and zero_bar["volume_usd"] == 0.0

    assert positions.loc[_label(6), "ZCLOSE"] > 0  # 01-08 已建仓
    assert positions.loc[zero_label, "ZCLOSE"] > 0  # 零成交，不能平仓
    assert positions.loc[zero_label, "ZOPEN"] == 0  # 零成交，不能开仓
    assert trades[trades["date"] == zero_label].empty

    # 通用不变量：任何市场成交都必须落在 volume_usd > 0 的 bar 上
    volume = bundle.prices.set_index(["date", "symbol"])["volume_usd"]
    market = _market_trades(trades)
    assert not market.empty
    for row in market.itertuples():
        assert volume.loc[(row.date, row.symbol)] > 0

    blocked = result["diagnostics"].get("zero_volume_blocked", [])
    assert any(
        entry["date"] == "2024-01-15" and {"ZOPEN", "ZCLOSE"} <= set(entry["symbols"])
        for entry in blocked
    ), f"零成交 bar 必须记录显式诊断，实际 {blocked}"

    # 零成交只拦当期：价格/成交恢复后按目标换仓
    assert positions.loc[pd.Timestamp("2024-01-22", tz=UTC), "ZOPEN"] > 0
    assert positions.loc[pd.Timestamp("2024-01-22", tz=UTC), "ZCLOSE"] == 0

    # 阳性对照：把该 bar 的成交额恢复，同一换仓恰好发生在 01-15，
    # 证明上面的“没有任何成交”不是打分/日期错位造成的空断言。
    control = _zero_volume_case(zero_volume=False)
    control_result = run_backtest(
        PITDataLoader(control), scores, _mini_config(), portfolio_method="long_only"
    )
    control_trades = control_result["trades"]
    assert not control_trades[control_trades["date"] == zero_label].empty
    assert control_result["positions"].loc[zero_label, "ZOPEN"] > 0
    assert control_result["positions"].loc[zero_label, "ZCLOSE"] == 0


# --------------------------------------------------------------------------- #
# 3. 无价格日：不得用陈旧价格造资金费现金流，且要留下显式诊断
# --------------------------------------------------------------------------- #
def _halt_bundle() -> tuple[DataBundle, pd.DatetimeIndex]:
    """HALT 在标签 01-14..01-17 没有任何 bar（停牌/断档但不退市），费率仍为正。"""

    prices, derivs, meta = [], [], []
    listed = D0 - pd.Timedelta(days=120)
    halt_days = list(range(12, 16))  # 标签 2024-01-14..01-17
    for symbol in ("HALT", "AAAUSDT", "BBBUSDT"):
        for k in range(N_DAYS):
            if symbol == "HALT" and k in halt_days:
                continue
            prices.append(_price_row(symbol, k))
        rate = FUNDING_RATE if symbol == "HALT" else 0.0
        for k in range(N_DAYS):
            derivs.extend(_funding_rows(symbol, [k], rate=rate))
        meta.append(_meta_row(symbol, listing=listed))
    bundle = _bundle(prices, derivs, meta)
    return bundle, pd.date_range("2024-01-14", periods=4, tz=UTC)


@pytest.fixture(scope="module")
def halt_run() -> tuple[DataBundle, dict, pd.DatetimeIndex]:
    bundle, halt_labels = _halt_bundle()
    loader = PITDataLoader(bundle)
    scores = pd.DataFrame(
        {"HALT": 3.0, "AAAUSDT": 2.0, "BBBUSDT": 0.0},
        index=_decision_labels(loader),
    )
    result = run_backtest(loader, scores, _mini_config(), portfolio_method="long_short")
    return bundle, result, halt_labels


def test_missing_price_day_skips_stale_price_funding(halt_run):
    bundle, result, halt_labels = halt_run
    positions = result["positions"]
    ledger = result["ledger"]

    # 前提：HALT 在这些无价日仍有真实结算事件（正费率），且组合确实还持仓
    halt_events = bundle.derivs[
        (bundle.derivs["symbol"] == "HALT")
        & (bundle.derivs["date"].dt.ceil("1D").isin(halt_labels))
    ]
    assert halt_events["funding_rate_8h"].sum() > 0
    assert (positions.loc[halt_labels, "HALT"] > 0).all(), "无价日本应仍持有陈旧仓位"

    # 不得用陈旧价格（100）造资金费现金流：当日该标的费率非零但必须按 0 计
    assert (ledger.loc[halt_labels, "funding_pnl"] == 0.0).all(), (
        "无价格日不得以陈旧价格计资金费："
        f"{ledger.loc[halt_labels, 'funding_pnl'].to_dict()}"
    )
    # 反事实：按陈旧价计费每天至少流出这些钱，说明上面的 0 不是“费率本来就是 0”
    events = halt_events.assign(label=halt_events["date"].dt.ceil("1D"))
    day_rate = events.groupby("label")["funding_rate_8h"].sum().reindex(halt_labels)
    would_charge = (
        positions.loc[halt_labels, "HALT"] * ledger.loc[halt_labels, "nav"] * day_rate
    )
    assert (would_charge > 0).all()
    # 陈旧盯市本身要留痕（这不是资金费诊断，只是持仓无价的事实记录）
    assert (ledger.loc[halt_labels, "stale_marks"] >= 1).all()


def test_missing_price_day_funding_skip_is_reported(halt_run):
    _, result, halt_labels = halt_run
    diagnostics = result["diagnostics"]
    entries = _funding_skip_entries(diagnostics, "HALT")
    assert entries, (
        "无价日被跳过的资金费必须有显式诊断记录（v3 口径：记录而非假装支付），"
        "否则无法区分“费率确实为 0”与“因缺价跳过”；"
        f"当前 diagnostics 键：{sorted(diagnostics)}"
    )
    reported = {str(pd.Timestamp(entry["date"]).date()) for entry in entries}
    missing = sorted({str(day.date()) for day in halt_labels} - reported)
    assert not missing, f"诊断缺少这些无价日：{missing}"
