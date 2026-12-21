"""用独立构造的两份合约月档串起校验、日聚合、质量清单与加载。"""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZipFile

import pandas as pd
import pytest

from src import import_crypto as importer
from src.backtest import Backtester
from src.data_loader import build_universe, load_panel, restrict
from src.research_run import panel_digest

KLINES = (
    "open_time,open,high,low,close,volume,close_time,quote_volume,count,"
    "taker_buy_volume,taker_buy_quote_volume,ignore"
)
FUNDING = "calc_time,funding_interval_hours,last_funding_rate"
SYMBOLS = ["AAAUSDT", "BBBUSDT"]
START_MS = int(datetime(2024, 6, 1, tzinfo=UTC).timestamp()) * 1000
DAY_MS = 86_400_000


def checksum(path, *, normalize=False):
    raw = path.read_bytes()
    if normalize:
        raw = raw.replace(b"\r\n", b"\n")
    digest = hashlib.sha256(raw).hexdigest()
    path.with_suffix(path.suffix + ".sha256").write_text(digest, encoding="ascii")


def monthly(source, symbol, kind, header, rows):
    tag = "1d" if kind == "klines" else kind
    path = source / "raw" / "um" / kind / symbol / f"{symbol}-{tag}-2024-06.zip"
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w") as archive:
        archive.writestr(path.stem + ".csv", "\n".join([header, *rows]) + "\n")
    checksum(path)
    return path


@pytest.fixture
def archives(tmp_path, monkeypatch):
    monkeypatch.setattr(importer, "START", "2024-06-01")
    monkeypatch.setattr(importer, "COHORT_SIZE", 2)
    source = tmp_path / "source"
    cohort = source / "frozen" / "cohort_2023.json"
    cohort.parent.mkdir(parents=True)
    body = json.dumps({"as_of": "2022-12-31", "selected": SYMBOLS}, indent=2)
    cohort.write_bytes(body.replace("\n", "\r\n").encode())
    checksum(cohort, normalize=True)
    for symbol in SYMBOLS:
        bars, events = [], []
        for i in range(30):
            start = START_MS + i * DAY_MS
            if symbol == "AAAUSDT" or i != 29:
                # 第 5 日的隐含均价 200 超过最高价，不能猜测实际成交量。
                turnover = 2000 if symbol == "AAAUSDT" and i == 4 else 1010
                bars.append(
                    f"{start},100,105,99,104,10,{start + DAY_MS - 1},"
                    f"{turnover},20,4,408,0"
                )
            for hour, rate in [(0, "0.001"), (8, "-0.0002"), (16, "0.0003")]:
                if symbol == "BBBUSDT" and i == 1 and hour == 8:
                    continue
                events.append(f"{start + 3_600_000 * hour + 7},8,{rate}")
        monthly(source, symbol, "klines", KLINES, bars)
        monthly(source, symbol, "fundingRate", FUNDING, events)
    return source, tmp_path / "pilot"


def test_verified_month_to_pilot_and_back(archives, monkeypatch):
    source, output = archives
    # 放一个无效的下一月占位文件，读取它或校验其摘要都应当失败。
    future = source / "raw" / "um" / "klines" / "AAAUSDT" / "AAAUSDT-1d-2024-07.zip"
    future.write_bytes(b"holdout-placeholder")
    original = Path.open

    def guard(path, *args, **kwargs):
        if source in path.parents:
            assert "-2024-07" not in path.name
            assert kwargs.get("mode", args[0] if args else "r") in {"r", "rb"}
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    result = importer.import_crypto(source, output)
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert result == manifest == importer.import_crypto(source, output)
    assert manifest["kind"] == "crypto_pilot" and manifest["research_only"] is True
    assert manifest["symbols"] == SYMBOLS
    assert manifest["timezone"] == "UTC" and manifest["end"] == "2024-06-30"
    assert manifest["cohort"]["checksum_mode"] == "LF"
    assert manifest["cohort"]["raw_sha256"] != manifest["cohort"]["sha256"]
    assert len(manifest["archives"]) == 4
    for archive in manifest["archives"]:
        raw = (source / archive["path"]).read_bytes()
        assert archive["sha256"] == hashlib.sha256(raw).hexdigest()
    for name, digest in manifest["sha256"].items():
        assert digest == hashlib.sha256((output / name).read_bytes()).hexdigest()

    quality = json.loads((output / "quality.json").read_text(encoding="utf-8"))
    assert quality["days"] == 30
    assert quality["kline_rows"] == 59
    assert quality["missing_cells"]["funding_rate"] == 1
    assert quality["issue_counts"] == {
        "missing_kline": 1,
        "incomplete_funding": 1,
        "invalid_turnover": 1,
    }
    events = pd.read_parquet(output / "funding_events.parquet")
    assert len(events) == quality["funding_events"] == 179
    assert events["calc_time_ms"].min() == START_MS + 7

    cfg = {
        "data": {"dir": output.name, "kind": "crypto_pilot", "require_funding": True},
        "splits": {
            "train": ["2024-06-01", "2024-06-15"],
            "valid": ["2024-06-16", "2024-06-30"],
            "test": ["2024-07-01", "2024-07-10"],
        },
    }
    panel = load_panel(cfg, output.parent)
    assert set(panel) == {
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "taker_buy_ratio",
        "funding_rate",
    }
    assert panel["close"].index.equals(pd.date_range("2024-06-01", periods=30))
    assert list(panel["close"].columns) == SYMBOLS
    assert pd.isna(panel["close"].iloc[-1, 1])  # 缺失最后一日仍保留该合约
    assert pd.isna(panel["volume"].iloc[4, 0])
    assert pd.isna(panel["quote_volume"].iloc[4, 0])
    assert panel["taker_buy_ratio"].iloc[0, 0] == pytest.approx(0.4)
    assert panel["funding_rate"].iloc[0, 0] == pytest.approx(0.0011)
    assert pd.isna(panel["funding_rate"].iloc[1, 1])
    # 有成交笔数和价格证据时可估值，但量额异常当日不得成为候选信号。
    cfg["data"].update(
        min_listing_days=1, liquidity_window=1, universe_top_n=2, bars_per_year=365
    )
    cfg["backtest"] = {
        "rebalance_bars": 1,
        "n_groups": 2,
        "fee_bps": 5,
        "slippage_bps": 5,
        "decay_horizons": [1],
    }
    visible, universe = restrict(
        panel, build_universe(panel, cfg), cfg, include_test=False
    )
    assert not universe.iloc[4, 0]
    assert panel_digest(visible) != panel_digest(dict(visible))
    assert Backtester(visible, cfg).fwd[1].iloc[2, 0] == 0
    assert pd.isna(Backtester(dict(visible), cfg).fwd[1].iloc[2, 0])
    with pytest.raises(ValueError):
        load_panel(cfg, output.parent, include_test=True)
    (output / "funding_events.parquet").write_bytes(b"modified")
    with pytest.raises(ValueError, match="SHA"):
        load_panel(cfg, output.parent)
    with pytest.raises(FileExistsError):
        importer.import_crypto(source, output)


def test_import_preserves_settlements_at_an_ambiguous_funding_boundary(archives):
    source, output = archives
    # 首日 20 点声明 4 小时间隔。次日 04 点才出现第一笔，无法排除零点漏档。
    rows = []
    for day in range(30):
        step, first = (4, 0) if day == 0 else (8, 4)
        for hour in range(first, 24, step):
            timestamp = START_MS + DAY_MS * day + 3_600_000 * hour + 7
            rows.append(f"{timestamp},{step},0.0001")
    monthly(source, "AAAUSDT", "fundingRate", FUNDING, rows)
    importer.import_crypto(source, output)

    quality = json.loads((output / "quality.json").read_text(encoding="utf-8"))
    reason = "ambiguous_funding_boundary"
    assert quality["issue_counts"][reason] == 1
    assert [r for r in quality["issues"] if r["reason"] == reason] == [
        {"symbol": "AAAUSDT", "date": "2024-06-02", "reason": reason}
    ]
    rates = pd.read_parquet(output / "funding_rate.parquet")["AAAUSDT"]
    assert rates.iloc[0] == pytest.approx(0.0006)
    assert rates[rates.isna()].index.tolist() == [pd.Timestamp("2024-06-02")]
    assert rates.iloc[2] == pytest.approx(0.0003)
    events = pd.read_parquet(output / "funding_events.parquet")
    begin = START_MS + DAY_MS
    affected = events[
        events["symbol"].eq("AAAUSDT")
        & events["calc_time_ms"].between(begin, begin + DAY_MS - 1)
    ]
    assert affected["calc_time_ms"].tolist() == [
        begin + h * 3_600_000 + 7 for h in (4, 12, 20)
    ]
    assert affected["funding_interval_hours"].tolist() == [8] * 3
    assert affected["last_funding_rate"].tolist() == pytest.approx([0.0001] * 3)


@pytest.mark.parametrize("target", ["cohort_2023.json", "AAAUSDT-1d-2024-06.zip"])
def test_mismatched_input_checksum_cannot_publish_partial_pilot(archives, target):
    source, output = archives
    path = next(source.rglob(target))
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA"):
        importer.import_crypto(source, output)
    assert not output.exists()


@pytest.mark.parametrize(
    "row",
    [
        f"{START_MS},8,0.0001",  # 重复的结算时刻
        f"{START_MS + 30 * DAY_MS},8,0.0001",  # 跨月
        f"{START_MS + DAY_MS},8,NaN",
    ],
)
def test_even_signed_archives_require_unique_finite_in_month_data(tmp_path, row):
    path = monthly(
        tmp_path, "AAAUSDT", "fundingRate", FUNDING, [f"{START_MS},8,0.01", row]
    )
    with pytest.raises(ValueError):
        importer.read_month(path, "fundingRate", "2024-06")


def test_holdout_month_is_rejected_before_any_file_read(tmp_path, monkeypatch):
    def forbid_read(*args, **kwargs):
        pytest.fail("检测到越界归档读取")

    monkeypatch.setattr(Path, "open", forbid_read)
    with pytest.raises(ValueError, match="月份"):
        importer.read_month(tmp_path / "AAAUSDT-1d-2024-07.zip", "klines", "2024-07")


def test_four_hour_funding_includes_all_settlements_without_next_day():
    times = pd.date_range("2024-06-30", periods=6, freq="4h")
    events = pd.DataFrame(
        {"funding_interval_hours": 4, "last_funding_rate": [0.0001] * 6},
        index=times,
    )
    assert importer.daily_funding(events).iloc[0] == pytest.approx(0.0006)
    assert pd.isna(importer.daily_funding(events.iloc[:-1]).iloc[0])


@pytest.mark.parametrize(
    "hours,intervals",
    [
        ([4, 12, 20], [8, 8, 8]),
        ([0, 8, 12, 16, 20], [8, 8, 4, 4, 4]),
    ],
)
def test_complete_shifted_or_changing_funding_schedule(hours, intervals):
    day = pd.Timestamp("2024-06-01")
    times = pd.DatetimeIndex([day + pd.Timedelta(hours=h) for h in hours])
    events = pd.DataFrame(
        {"funding_interval_hours": intervals, "last_funding_rate": 0.0002}, index=times
    )
    assert importer.daily_funding(events).loc[day] == pytest.approx(0.0002 * len(hours))
    assert pd.isna(importer.daily_funding(events.drop(times[1])).loc[day])


def schedule(day, hours, intervals):
    return pd.DataFrame(
        {"funding_interval_hours": intervals, "last_funding_rate": 0.0001},
        index=[
            pd.Timestamp(day) + pd.Timedelta(hours=h, milliseconds=7) for h in hours
        ],
    )


@pytest.mark.parametrize(
    "before,after,complete", [(4, 8, False), (8, 8, True), (8, 4, True)]
)
def test_cross_midnight_funding_uses_only_known_previous_schedule(
    before, after, complete
):
    # 20 点声明 4 小时后应有零点结算，次日改报 8 小时不足以证明当天完整。
    times = {4: range(0, 24, 4), 8: [4, 12, 20]}
    first = schedule("2024-06-01", times[before], before)
    second = schedule("2024-06-02", times[after], after)
    daily = importer.daily_funding(pd.concat([first, second]))
    assert daily.iloc[0] == importer.daily_funding(first).iloc[0]
    if complete:
        assert daily.iloc[1] == pytest.approx(len(second) * 0.0001)
    else:
        assert pd.isna(daily.iloc[1])
        # 边界 4 小时计划本身缺档时，后一天的完整错峰结算独立判断。
        incomplete = first.drop(first.index[2])
        recovered = importer.daily_funding(pd.concat([incomplete, second]))
        assert pd.isna(recovered.iloc[0])
        assert recovered.iloc[1] == pytest.approx(0.0003)


def test_sol_frequency_transitions_sum_events_not_declared_hours():
    # 复现历史结算时刻，费率均为手工设定的 1 bp。两次变更日的声明间隔
    # 之和分别为 28 和 18 小时，但真实结算时刻完整。
    records = [
        schedule("2022-11-09", [0, 8, 16, 20], [8, 8, 8, 4]),
        schedule("2022-11-10", [0, *range(4, 24, 2)], [4] + [2] * 10),
        schedule("2022-11-17", range(0, 24, 2), 2),
        schedule("2022-11-18", [0, 2, 4, 6, 8, 16], [2, 2, 2, 2, 2, 8]),
    ]
    daily = importer.daily_funding(pd.concat(records))
    assert daily.tolist() == pytest.approx([0.0004, 0.0011, 0.0012, 0.0006])
