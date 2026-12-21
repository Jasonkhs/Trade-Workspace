# 独立审查者新增：公开真实数据基线契约回归测试（本地 fixture，无网络）。
#
# 覆盖（与 .agentdocs/public-independent-audit.md 对应）：
# 1. 归档解析：K 线表头/毫秒-微秒、资金费率 2/3 列格式；
# 2. 校验纪律：sha256 缓存命中复验、坏 ZIP/缺 CHECKSUM 必须抛 ChecksumError，绝不静默；
# 3. 时间口径：bar_end 标签（date = open_time + 1d）、available_at = date、
#    执行 open[T+2] 严格晚于信号可得时刻（回测引擎层验证）；
# 4. funding 现金流：引擎必须对 derivs 中【全部】结算事件计费（含 4h 区间事件），
#    不得只对 8h 计费——这是 P1 缺陷的回归锁；ingest 当前剔除非 8h 事件并计数，
#    该行为被 pin 住以便修复后更新；
# 5. 冻结 cohort：只用归档枚举 + 2022-09~12 窗口信息，排除身份复用/乘数/稳定币；
# 6. 退市：在最后一根 bar 之后才按最后 close 结算 + 1% 成本，不提前、不凭空消失；
# 7. 不造数：market/unlocks 空表、available_at 无缺失。

from __future__ import annotations

import hashlib
import shutil
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from backtest import run_backtest
from data.archive import (
    BinanceVisionArchive,
    ChecksumError,
    read_funding_zip,
    read_klines_zip,
)
from data.ingest import (
    _funding_events,
    build_bundle,
    is_standard_usdt_perp,
    select_liquidity_cohort,
)
from data.pit import PITDataLoader
from data.schema import DataBundle


@pytest.fixture()
def tmp_dir():
    """工作区内自建临时目录（tempfile.mkdtemp 的受限权限在部分环境不可写，故手动建目录）。"""
    import uuid

    root = Path(".tmp_public_tests")
    root.mkdir(exist_ok=True)
    d = root / f"case-{uuid.uuid4().hex[:8]}"
    d.mkdir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _write_zip(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(path.stem + ".csv", text)
    return path


def _ms(ts: pd.Timestamp) -> int:
    return int(ts.value // 1_000_000)


def _us(ts: pd.Timestamp) -> int:
    return int(ts.value // 1_000)


# --------------------------------------------------------------------------- #
# 1. 归档解析
# --------------------------------------------------------------------------- #
def test_klines_zip_ms_no_header(tmp_dir):
    d0 = pd.Timestamp("2024-01-01", tz="UTC")
    rows = []
    for k in range(3):
        t = d0 + pd.Timedelta(days=k)
        rows.append(f"{_ms(t)},100,110,90,105,10,{_ms(t) + 1000},1050,10,5,5,0")
    z = _write_zip(tmp_dir / "SYM-1d-2024-01.zip", "\n".join(rows))
    frame = read_klines_zip(z)
    assert list(frame.columns[:6]) == [
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]
    assert frame["open_time"].iloc[0] == d0
    assert float(frame["close"].iloc[0]) == 105.0


def test_klines_zip_us_with_header(tmp_dir):
    d0 = pd.Timestamp("2023-05-01", tz="UTC")
    header = "open_time,open,high,low,close,volume,close_time,quote_volume,count,taker_buy_volume,taker_buy_quote_volume,ignore"
    rows = [header]
    for k in range(2):
        t = d0 + pd.Timedelta(days=k)
        rows.append(f"{_us(t)},1.0,1.1,0.9,1.05,10,{_us(t) + 1},10.5,3,5,5.2,0")
    z = _write_zip(tmp_dir / "SYM-1d-2023-05.zip", "\n".join(rows))
    frame = read_klines_zip(z)
    assert frame["open_time"].iloc[0] == d0
    assert float(frame["close"].iloc[1]) == 1.05


def test_funding_zip_three_col_mixed_intervals(tmp_dir):
    t = pd.Timestamp("2024-06-01 00:00", tz="UTC")
    rows = [
        f"{_ms(t)},8,0.0001",
        f"{_ms(t + pd.Timedelta(hours=4))},4,0.00005",  # 4h 区间事件是真实结算
        f"{_ms(t + pd.Timedelta(hours=8))},8,0.0002",
    ]
    z = _write_zip(tmp_dir / "SYM-fundingRate-2024-06.zip", "\n".join(rows))
    frame = read_funding_zip(z)
    assert len(frame) == 3
    assert set(frame["funding_interval_hours"]) == {8.0, 4.0}
    assert float(frame.loc[1, "funding_rate_8h"]) == 0.00005


def test_funding_zip_two_col_defaults_interval_8(tmp_dir):
    t = pd.Timestamp("2021-03-01 00:00", tz="UTC")
    rows = [f"{_ms(t)},0.0001", f"{_ms(t + pd.Timedelta(hours=8))},0.0002"]
    z = _write_zip(tmp_dir / "SYM-fundingRate-2021-03.zip", "\n".join(rows))
    frame = read_funding_zip(z)
    assert (frame["funding_interval_hours"] == 8.0).all()
    assert frame["funding_rate_8h"].sum() == pytest.approx(0.0003)


# --------------------------------------------------------------------------- #
# 2. 校验纪律：sha256 必查，坏文件必须失败
# --------------------------------------------------------------------------- #
class _FakeNet:
    def __init__(self, payload: bytes, checksum: str | None):
        self.payload = payload
        self.checksum = checksum
        self.calls: list[str] = []

    def __call__(self, url: str, *, binary: bool = True):
        self.calls.append(url)
        if url.endswith(".CHECKSUM"):
            if self.checksum is None:
                from data.archive import ArchiveError

                raise ArchiveError(f"404 {url}")
            if binary:
                return self.checksum.encode()
            return self.checksum
        return self.payload


def _good_zip_bytes() -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("x.csv", "1,2,3")
    return buf.getvalue()


def test_fetch_verifies_checksum_and_caches(tmp_dir, monkeypatch):
    arch = BinanceVisionArchive(tmp_dir / "raw", min_interval=0.0)
    payload = _good_zip_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    fake = _FakeNet(payload, digest)
    monkeypatch.setattr(arch, "_get", fake)

    first = arch.fetch("AAABBBUSDT", "2024-05")
    assert first.sha256 == digest
    assert first.from_cache is False
    # 缓存命中不触网
    n_calls = len(fake.calls)
    second = arch.fetch("AAABBBUSDT", "2024-05")
    assert second.from_cache is True
    assert len(fake.calls) == n_calls


def test_fetch_checksum_mismatch_raises(tmp_dir, monkeypatch):
    arch = BinanceVisionArchive(tmp_dir / "raw", min_interval=0.0)
    payload = _good_zip_bytes()
    wrong = "0" * 64
    monkeypatch.setattr(arch, "_get", _FakeNet(payload, wrong))
    with pytest.raises(ChecksumError):
        arch.fetch("AAABBBUSDT", "2024-05")


def test_fetch_missing_checksum_raises(tmp_dir, monkeypatch):
    arch = BinanceVisionArchive(tmp_dir / "raw", min_interval=0.0)
    payload = _good_zip_bytes()
    monkeypatch.setattr(arch, "_get", _FakeNet(payload, None))
    with pytest.raises(ChecksumError):
        arch.fetch("AAABBBUSDT", "2024-05")


def test_corrupted_cache_is_not_silently_reused(tmp_dir, monkeypatch):
    arch = BinanceVisionArchive(tmp_dir / "raw", min_interval=0.0)
    payload = _good_zip_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    fake = _FakeNet(payload, digest)
    monkeypatch.setattr(arch, "_get", fake)
    arch.fetch("AAABBBUSDT", "2024-05")

    # 破坏缓存内容：sha 不再匹配 sidecar，必须重新走网络校验路径
    dest = (
        tmp_dir / "raw" / "um" / "klines" / "AAABBBUSDT" / "AAABBBUSDT-1d-2024-05.zip"
    )
    dest.write_bytes(b"corrupted")
    calls_before = len(fake.calls)
    item = arch.fetch("AAABBBUSDT", "2024-05")
    assert item.from_cache is False
    assert len(fake.calls) > calls_before  # 重新下载并校验，而不是复用坏文件


# --------------------------------------------------------------------------- #
# 3. cohort：只用 2022 窗口与归档枚举，静态排除身份复用
# --------------------------------------------------------------------------- #
class _FakeArchive:
    """离线归档：记录请求，返回受控目录与月档。"""

    def __init__(self, symbols: list[str], months: dict[str, list[str]], dec_zip: Path):
        self.symbols = symbols
        self.months = months
        self.dec_zip = dec_zip
        self.listed_months_calls: list[str] = []
        self.fetched_specs: list[tuple[str, str]] = []
        self.max_workers = 1

    def list_symbols(self, market="um", kind="klines", interval="1d"):
        return sorted(self.symbols)

    def list_months(self, symbol, market="um", kind="klines", interval="1d"):
        self.listed_months_calls.append(symbol)
        return self.months.get(symbol, [])

    def fetch_many(self, specs, *, market="um", kind="klines"):
        self.fetched_specs.extend(specs)

        class _F:
            path = str(self.dec_zip)

        out = {}
        for sym, month in specs:
            out[(sym, month)] = _F()
        return out


def _dec_zip(tmp_dir) -> Path:
    d = pd.Timestamp("2022-12-01", tz="UTC")
    rows = []
    for k in range(30):
        t = d + pd.Timedelta(days=k)
        rows.append(
            f"{_ms(t)},1,1.1,0.9,1.05,10,{_ms(t) + 1000},{(k + 1) * 100000},10,5,5,0"
        )
    return _write_zip(tmp_dir / "dec.zip", "\n".join(rows))


def test_select_liquidity_cohort_uses_only_2022_window(tmp_dir):
    dec = _dec_zip(tmp_dir)
    symbols = [
        "GOODUSDT",
        "LUNAUSDT",
        "LUNA2USDT",
        "1000SHIBUSDT",
        "1000000PEPEUSDT",
        "USDCUSDT",
        "BTCUSDT",
        "BBBUSDT",
    ]
    months = {
        "GOODUSDT": ["2022-09", "2022-10", "2022-11", "2022-12"],
        "LUNAUSDT": ["2022-09", "2022-10", "2022-11", "2022-12"],
        "BTCUSDT": ["2022-09", "2022-10", "2022-11", "2022-12"],
        "BBBUSDT": ["2022-09", "2022-10"],  # 覆盖不足，应剔除
        "1000SHIBUSDT": ["2022-09", "2022-10", "2022-11", "2022-12"],
        "USDCUSDT": ["2022-09", "2022-10", "2022-11", "2022-12"],
    }
    arch = _FakeArchive(symbols, months, dec)
    payload = select_liquidity_cohort(arch, start="2022-09", end="2022-12", top_n=5)

    # 只请求 2022-09~12 的目录与 2022-12 的成交额，不允许触碰 2023+
    assert set(arch.fetched_specs) == {(s, "2022-12") for s in ("GOODUSDT", "BTCUSDT")}
    assert "LUNAUSDT" not in payload["selected"]
    assert "LUNA2USDT" not in payload["selected"]
    assert "1000SHIBUSDT" not in payload["selected"]
    assert "USDCUSDT" not in payload["selected"]
    assert "BBBUSDT" not in payload["selected"]  # 覆盖不足剔除，不假装满 90 天
    assert "GOODUSDT" in payload["selected"]
    assert "BTCUSDT" in payload["selected"]
    assert "LUNAUSDT" in payload["exclusions"]["identity"]
    assert "LUNA2USDT" in payload["exclusions"]["identity"]


def test_is_standard_usdt_perp_filters():
    assert is_standard_usdt_perp("BTCUSDT")
    assert not is_standard_usdt_perp("1000PEPEUSDT")
    assert not is_standard_usdt_perp("1MBABYDOGEUSDT")
    assert not is_standard_usdt_perp("USDCUSDT")
    assert not is_standard_usdt_perp("ETHBTC")
    assert not is_standard_usdt_perp("ETHUSDT_240628")


# --------------------------------------------------------------------------- #
# 4. bundle：bar_end 标签 / available_at / 空表不造数 / 退市 metadata 不前视
# --------------------------------------------------------------------------- #
def _kline_zip_for(tmp_dir, symbol: str, n_days: int, start="2023-01-01") -> Path:
    d0 = pd.Timestamp(start, tz="UTC")
    rows = []
    for k in range(n_days):
        t = d0 + pd.Timedelta(days=k)
        rows.append(
            f"{_ms(t)},100,110,90,105,{10 + k},{_ms(t) + 86_399_999},{(k + 1) * 1e6},10,5,5,0"
        )
    return _write_zip(tmp_dir / f"{symbol}-1d.zip", "\n".join(rows))


class _BundleArchive:
    def __init__(
        self, zips: dict[str, Path], funding_zips: dict[str, Path] | None = None
    ):
        self.zips = zips
        self.funding_zips = funding_zips or {}
        self.max_workers = 1

    def asdict(self) -> dict:
        return {"root": "fake", "min_interval": 0.0, "n_requests": 0, "n_cache_hits": 0}

    def fetch_many(self, specs, *, market="um", kind="klines"):
        src = self.zips if kind == "klines" else self.funding_zips
        out = {}
        for sym, month in specs:
            if sym in src:

                class _F:
                    path = str(src[sym])

                out[(sym, month)] = _F()
            else:
                out[(sym, month)] = None
        return out


def test_build_bundle_bar_end_labels_and_empty_tables(tmp_dir):
    zip_path = _kline_zip_for(tmp_dir, "AAAUSDT", 28)
    arch = _BundleArchive({"AAAUSDT": zip_path})
    cohort = {"selected": ["AAAUSDT"], "benchmark": None}
    bundle, report = build_bundle(arch, cohort, start="2023-01", end="2023-01")

    prices = bundle.prices
    # open_time D -> date D+1d 00:00（bar_end 标签），available_at = date
    assert prices["date"].iloc[0] == pd.Timestamp("2023-01-02", tz="UTC")
    assert (prices["available_at"] == prices["date"]).all()
    assert (prices["available_at"] >= prices["date"]).all()
    # 空表不造数
    assert bundle.market.empty and "circ_mcap" in bundle.market.columns
    assert bundle.unlocks.empty and "circ_supply" in bundle.unlocks.columns
    checks = report.checks
    assert checks["empty_market"] and checks["empty_unlocks"]
    assert checks["n_bad_ohlc"] == 0
    # 28 根 bar（标签到 2023-01-29），距 end=2023-01 末端不足 3 天宽限 → 未退市
    assert bundle.meta["delisting_date"].isna().all()


def test_build_bundle_delisting_meta_not_lookahead(tmp_dir):
    # 序列提前结束（2023-01 的 20 根），end=2023-05 → 退市
    zip_path = _kline_zip_for(tmp_dir, "AAAUSDT", 20)
    arch = _BundleArchive({"AAAUSDT": zip_path})
    cohort = {"selected": ["AAAUSDT"], "benchmark": None}
    bundle, _ = build_bundle(arch, cohort, start="2023-01", end="2023-05")
    meta = bundle.meta
    delisted = meta[meta["delisting_date"].notna()]
    assert len(delisted) == 1
    row = delisted.iloc[0]
    last_label = pd.Timestamp("2023-01-21", tz="UTC")
    assert row["delisting_date"] == last_label
    # 退市版本的 available_at = 序列结束日，不在末根 bar 之前可知
    assert row["available_at"] == last_label
    # 基线版本（无退市）保留，历史样本不按最终存活状态过滤
    assert (meta["delisting_date"].isna()).any()


# --------------------------------------------------------------------------- #
# 5. ingest funding：全部真实事件及原始结算费率必须保留
# --------------------------------------------------------------------------- #
def test_funding_events_retains_all_original_settlement_rates(tmp_dir):
    t0 = pd.Timestamp("2024-06-01 00:00", tz="UTC")
    rows = []
    # 两天：每天 3 个 8h 事件 + 3 个 4h 事件
    for day in range(2):
        base = t0 + pd.Timedelta(days=day)
        for h in (0, 8, 16):
            rows.append(f"{_ms(base + pd.Timedelta(hours=h))},8,0.0001")
        for h in (4, 12, 20):
            rows.append(f"{_ms(base + pd.Timedelta(hours=h))},4,0.00005")
    z = _write_zip(tmp_dir / "SYM-fundingRate.zip", "\n".join(rows))

    class _Arch:
        max_workers = 1

        def fetch_many(self, specs, *, market="um", kind="fundingRate"):
            class _F:
                path = str(z)

            return {spec: _F() for spec in specs}

    missing: dict = {}
    events, audit = _funding_events(_Arch(), "SYMUSDT", ["2024-06"], missing)
    assert audit["raw_events"] == audit["ingested_events"] == 12
    assert audit["max_day_total_diff"] == 0
    # 每个真实事件只保留一次，4h 原始费率不能丢弃或按8h放大后计现金流。
    assert len(events) == 12
    assert set(events["funding_interval_hours"]) == {4.0, 8.0}
    assert not missing.get("SYMUSDT", {}).get("funding_interval_dropped", 0)
    raw = read_funding_zip(z)
    assert len(raw) == 12
    assert events["funding_rate_8h"].sum() == pytest.approx(0.0009)
    np.testing.assert_allclose(events["rate_per_8h"], 0.0001)
    np.testing.assert_allclose(
        events.loc[events.funding_interval_hours == 4, "funding_rate_8h"], 0.00005
    )


# --------------------------------------------------------------------------- #
# 6. 引擎层：funding 现金流必须覆盖 derivs 中全部事件；执行严格晚于可得
# --------------------------------------------------------------------------- #
def _mini_bundle(n_days=30, delist_day=None):
    symbols = ["AAAUSDT", "BBBUSDT", "CCCUSDT", "DDDUSDT"]
    d0 = pd.Timestamp("2024-01-01", tz="UTC")
    price_rows, deriv_rows, meta_rows = [], [], []
    for sym in symbols:
        for k in range(n_days):
            bar_open = d0 + pd.Timedelta(days=k)
            label = bar_open + pd.Timedelta(days=1)
            if delist_day and sym == "CCCUSDT" and k >= delist_day:
                continue
            close = 100.0
            price_rows.append(
                {
                    "date": label,
                    "symbol": sym,
                    "open": 100.0,
                    "high": 100.0,
                    "low": 100.0,
                    "close": close,
                    "volume_usd": 5e6,
                    "available_at": label,
                    "bar_open_time": bar_open,
                    "bar_end": label,
                }
            )
            # 事件在 bar 内：8h 事件（AAA）与 4h 事件（BBB）都是真实结算
            intervals = [8, 8, 8] if sym != "BBBUSDT" else [4, 4, 4, 4, 4, 4]
            rate = 0.001 if sym != "BBBUSDT" else 0.0002
            for step, _hours in enumerate(intervals):
                calc = bar_open + pd.Timedelta(hours=step * 24 / len(intervals))
                deriv_rows.append(
                    {
                        "date": calc,
                        "symbol": sym,
                        "funding_rate_8h": rate,
                        "open_interest_usd": np.nan,
                        "available_at": calc,
                    }
                )
        listing = d0
        base = {
            "symbol": sym,
            "listing_date": listing,
            "perp_listing_date": listing,
            "delisting_date": pd.NaT,
            "is_stablecoin": False,
            "is_wrapped": False,
            "available_at": listing,
        }
        meta_rows.append(base)
        if delist_day and sym == "CCCUSDT":
            last_label = d0 + pd.Timedelta(days=delist_day)  # 最后 bar 的标签
            meta_rows.append(
                {**base, "delisting_date": last_label, "available_at": last_label}
            )
    return DataBundle(
        prices=pd.DataFrame(price_rows),
        market=pd.DataFrame(
            {
                "date": pd.Series(dtype="datetime64[ns, UTC]"),
                "symbol": pd.Series(dtype=object),
                "circ_mcap": pd.Series(dtype=float),
                "sector": pd.Series(dtype=object),
                "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
            }
        ),
        derivs=pd.DataFrame(deriv_rows),
        meta=pd.DataFrame(meta_rows),
        unlocks=pd.DataFrame(
            {
                "date": pd.Series(dtype="datetime64[ns, UTC]"),
                "symbol": pd.Series(dtype=object),
                "unlock_amount_next_30d": pd.Series(dtype=float),
                "circ_supply": pd.Series(dtype=float),
                "available_at": pd.Series(dtype="datetime64[ns, UTC]"),
            }
        ),
    )


def _mini_config():
    return {
        "universe": {
            "top_n": 10,
            "rank_by": "adv_usd",
            "min_adv_usd": 1.0,
            "adv_window_days": 5,
            "min_listing_days": 0,
        },
        "backtest": {
            "rebalance_days": 7,
            "execution_delay": 2,
            "fee_bps": 0,
            "slippage_bps": 0,
            "impact_coef": 0.0,
            "initial_nav": 1_000_000.0,
            "min_trade_usd": 0.01,
            "market_symbols": ["AAAUSDT"],
        },
        "risk": {},
        "optimize": {},
    }


def test_engine_charges_all_funding_events_present_in_derivs():
    bundle = _mini_bundle()
    loader = PITDataLoader(bundle)
    dates = loader.price_dates()
    scores = pd.DataFrame(
        {"AAAUSDT": 2.0, "BBBUSDT": 0.0, "CCCUSDT": 1.0, "DDDUSDT": 1.0},
        index=dates[3:],
    )
    result = run_backtest(loader, scores, _mini_config(), portfolio_method="long_short")
    ledger = result["ledger"]

    # 逐日重算应计现金流：-Σ(权重×NAV×当日全部事件费率之和)（4h 事件也必须计入）
    derivs = bundle.derivs.copy()
    derivs["label"] = derivs["date"].dt.ceil("1D")
    rate_sum = (
        derivs.groupby(["label", "symbol"])["funding_rate_8h"].sum().unstack("symbol")
    )
    nav = ledger["nav"]
    positions = result["positions"]
    expected = pd.Series(0.0, index=ledger.index)
    for day in ledger.index:
        if day not in rate_sum.index:
            continue
        for sym in positions.columns:
            if sym not in rate_sum.columns:
                continue
            w = float(positions.loc[day, sym])
            n = float(nav.loc[day])
            expected.loc[day] -= w * n * float(rate_sum.loc[day, sym])
    actual = ledger["funding_pnl"].fillna(0.0)
    mask = expected.abs() > 1e-9
    assert mask.any(), "测试数据应产生 funding 现金流"
    # AAA 多头付正费率、BBB 空头收正费率：现金流非零且与全部事件一致
    np.testing.assert_allclose(
        actual[mask].to_numpy(),
        expected[mask].to_numpy(),
        rtol=1e-6,
        atol=1e-6,
    )
    # 多头付正费率 → AAA 的 funding 现金流应为负贡献
    assert float(actual.sum()) < 0


def test_execution_at_open_two_labels_after_signal():
    bundle = _mini_bundle()
    loader = PITDataLoader(bundle)
    dates = loader.price_dates()
    scores = pd.DataFrame(
        {"AAAUSDT": 2.0, "BBBUSDT": 1.0, "CCCUSDT": 0.5, "DDDUSDT": 0.0},
        index=dates[3:],
    )
    result = run_backtest(loader, scores, _mini_config(), portfolio_method="long_only")
    trades = result["trades"]
    assert len(trades) > 0
    delta = (trades["date"] - trades["decision_date"]).dropna().unique()
    # 执行 = open[decision_label + 2]：比决策标签晚整整 2 根，严格晚于信号可得
    assert set(delta.tolist()) <= {pd.Timedelta(days=2)}
    price = bundle.prices.set_index(["date", "symbol"])["open"]
    for row in trades.itertuples():
        exec_label = row.date
        decision_avail = bundle.prices["available_at"][
            (bundle.prices["date"] == row.decision_date)
            & (bundle.prices["symbol"] == row.symbol)
        ]
        actual_open = bundle.prices.set_index(["date", "symbol"]).loc[
            (exec_label, row.symbol), "bar_open_time"
        ]
        assert actual_open > decision_avail.iloc[0]
        assert row.price == pytest.approx(
            float(price.loc[(exec_label, row.symbol)]), rel=1e-9
        )


def test_delisted_symbol_settles_after_last_bar_at_last_close():
    # CCC 的数据在第 15 天结束；多空组合持有其空头，序列结束后必须真实结算
    bundle = _mini_bundle(n_days=30, delist_day=15)
    loader = PITDataLoader(bundle)
    dates = loader.price_dates()
    scores = pd.DataFrame(
        {"AAAUSDT": 2.0, "BBBUSDT": 1.0, "CCCUSDT": 0.0, "DDDUSDT": 0.5},
        index=dates[3:],
    )
    result = run_backtest(loader, scores, _mini_config(), portfolio_method="long_short")
    trades = result["trades"]
    settlements = trades[trades["reason"] == "delist_settlement"]
    ccc = settlements[settlements["symbol"] == "CCCUSDT"]
    assert len(ccc) == 1
    row = ccc.iloc[0]
    last_label = pd.Timestamp("2024-01-16", tz="UTC")  # 第 15 根 bar（0 起）的标签
    # 结算发生在最后一根 bar 之后，不在其当天或之前“提前”结算
    assert row["date"] > last_label
    # 价格 = 最后一根真实 close，成本 = 1% × |名义|
    last_close = 100.0
    assert row["price"] == pytest.approx(last_close, rel=1e-9)
    assert row["fee_usd"] == pytest.approx(0.01 * abs(row["notional_usd"]), rel=1e-9)
    # 持仓没有凭空消失：结算后权重归零，且结算前一直有敞口
    positions = result["positions"]["CCCUSDT"]
    assert float(positions.loc[:last_label].abs().max()) > 0
    assert float(positions.loc[row["date"] :].abs().max()) == 0.0


def test_execution_audit_rejects_same_instant_open():
    from data.ingest import _execution_audit

    prices = _mini_bundle().prices
    assert _execution_audit(prices, 2)["strictly_later"] is True
    assert _execution_audit(prices, 1)["strictly_later"] is False
