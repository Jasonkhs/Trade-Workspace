"""独立手算信号、成交与结算，不使用真实行情或终审结果。"""

import numpy as np
import pandas as pd
import pytest

from src.backtest import Backtester
from src.data_loader import build_universe, load_panel, restrict
from src.orchestrator import load_config


@pytest.fixture
def market():
    dates = pd.date_range("2023-01-01", periods=8)
    close = pd.DataFrame(100.0, index=dates, columns=range(12))
    # t=0、2 发信号；1→3、3→5 持仓。0、2、4 的价格不应成为成交价。
    close.iloc[0] = 400
    close.iloc[2] = 80
    close.iloc[3, 6:] = 110
    close.iloc[4] = 500
    close.iloc[5, :6] = 120
    close.iloc[5, 6:] = 110
    funding = close * 0
    funding.iloc[1, 6:] = 0.5  # 开仓日前后结算边界
    funding.iloc[2:4, :6] = [[0.001] * 6, [0.002] * 6]
    funding.iloc[2:4, 6:] = [[0.004] * 6, [0.005] * 6]
    funding.iloc[4:6, :6] = [[0.05] * 6, [0.07] * 6]
    funding.iloc[4:6, 6:] = [[0.03] * 6, [0.04] * 6]
    factor = pd.DataFrame([range(12)] * len(dates), index=dates)
    factor.iloc[2] *= -1
    cfg = {
        "data": {"bars_per_year": 365},
        "backtest": {
            "rebalance_bars": 2,
            "n_groups": 2,
            "fee_bps": 6,
            "slippage_bps": 4,
            "decay_horizons": [1, 2, 4],
        },
    }
    return {"close": close, "funding_rate": funding}, factor, cfg


def test_delayed_fill_reversal_and_full_round_trip_cost(market):
    data, factor, cfg = market
    metrics = Backtester(data, cfg).metrics(factor, "2023-01-01", "2023-01-06")
    assert metrics["n_obs"] == 2
    # 两期多空各一单位，毛利 10% + 20%；首开 2、反向 4、末平 2。
    annualize = 365 / 2 / 2
    gross = 0.10 + 0.20
    funding = (0.009 - 0.003) + (0.12 - 0.07)
    fees = (2 + 4 + 2) * 0.001
    assert metrics["gross_ann_return"] == pytest.approx(gross * annualize)
    assert metrics["funding_ann_cost"] == pytest.approx(funding * annualize)
    assert metrics["transaction_ann_cost"] == pytest.approx(fees * annualize)
    assert metrics["net_ann_return"] == pytest.approx(
        (gross - funding - fees) * annualize
    )


def test_future_prices_and_funding_cannot_change_any_train_result(market):
    data, factor, cfg = market
    period = ("2023-01-01", "2023-01-06")
    bt = Backtester(data, cfg)
    metrics, decay = bt.metrics(factor, *period), bt.ic_decay(factor, *period)
    data["close"].iloc[6:] = np.arange(1, 13) ** 3
    data["funding_rate"].iloc[6:] = np.arange(12)
    shifted = Backtester(data, cfg)
    assert shifted.metrics(factor, *period) == metrics
    assert shifted.ic_decay(factor, *period) == decay


@pytest.mark.parametrize(
    "field,day,count",
    [
        ("close", 2, "missing_exit_count"),  # 持有期间断档
        ("close", 3, "missing_exit_count"),
        ("funding_rate", 2, "missing_funding_count"),
        ("funding_rate", 3, "missing_funding_count"),
    ],
)
def test_missing_held_quote_or_settlement_cannot_be_valued_as_zero(
    market, field, day, count
):
    data, factor, cfg = market
    data[field].iloc[day, 11] = np.nan
    metrics = Backtester(data, cfg).metrics(factor, "2023-01-01", "2023-01-06")
    assert metrics[count] >= 1
    assert metrics["net_ann_return"] is None


def test_unfilled_order_cannot_redirect_weight_to_lower_ranked_asset(market):
    data, factor, cfg = market
    cfg["backtest"]["n_groups"] = 3
    # 最高组 8..11 中第 11 号无法成交。若按未来可用性重排，第 7 号会混入。
    data["close"].iloc[1, 11] = np.nan
    data["close"].iloc[3, 7] = 1000
    metrics = Backtester(data, cfg).metrics(factor, "2023-01-01", "2023-01-04")
    assert metrics["unfilled_entry_count"] == 1
    assert metrics["gross_ann_return"] == pytest.approx(0.10 * 3 / 4 * 365 / 2)


@pytest.mark.parametrize("volume", [0.0, np.nan])
def test_pilot_requires_execution_evidence_even_if_close_is_present(market, volume):
    data, factor, cfg = market
    cfg["data"]["kind"] = "crypto_pilot"
    for field in ("volume", "quote_volume"):
        data[field] = data["close"].copy()
        data[field].iloc[1, 11] = volume
    metrics = Backtester(data, cfg).metrics(factor, "2023-01-01", "2023-01-04")
    assert metrics["unfilled_entry_count"] == 1
    assert metrics["first_unfilled_entry"] == {
        "signal_date": "2023-01-01",
        "date": "2023-01-02",
        "symbol": "11",
    }


@pytest.mark.parametrize("field", ["close", "quote_volume"])
def test_universe_requires_unbroken_history_and_uses_no_future(field):
    dates = pd.date_range("2023-01-01", periods=20)
    close = pd.DataFrame(1.0, index=dates, columns=["A", "B"])
    volumes = close.copy()
    volumes["A"] = 2.0
    data = {"close": close, "quote_volume": volumes}
    data[field].iloc[12, 0] = np.nan
    cfg = {"data": {"min_listing_days": 3, "liquidity_window": 3, "universe_top_n": 1}}
    universe = build_universe(data, cfg)
    assert universe["A"].iloc[11:16].tolist() == [True, False, False, False, True]
    assert universe["B"].iloc[12:15].all()
    prefix = build_universe({k: v.iloc[:12] for k, v in data.items()}, cfg)
    pd.testing.assert_frame_equal(universe.iloc[:12], prefix)


def test_parquet_read_filters_keep_warmup_and_exclude_holdout_before_loading(
    tmp_path, monkeypatch
):
    dates = pd.date_range("2023-01-01", periods=20)
    frame = pd.DataFrame({"A": np.arange(1.0, 21.0)}, index=dates)
    for field in ["close", "quote_volume"]:
        frame.to_parquet(tmp_path / f"{field}.parquet")
    cfg = {
        "data": {
            "dir": ".",
            "warmup_start": "2023-01-02",
            "min_listing_days": 10,
            "liquidity_window": 10,
            "universe_top_n": 1,
        },
        "splits": {
            "train": ["2023-01-12", "2023-01-14"],
            "valid": ["2023-01-15", "2023-01-17"],
            "test": ["2023-01-18", "2023-01-20"],
        },
    }
    read = pd.read_parquet
    reads = []

    def guarded_read(*args, **kwargs):
        assert kwargs.get("filters")
        result = read(*args, **kwargs)
        assert result.index.max() == dates[16]
        reads.append(result.index.min())
        return result

    monkeypatch.setattr(pd, "read_parquet", guarded_read)
    panel = load_panel(cfg, tmp_path)
    visible, pool = restrict(panel, build_universe(panel, cfg), cfg, include_test=False)
    assert reads == [dates[1], dates[1]]
    assert visible["close"].index.equals(dates[1:17])
    assert not pool.loc[:"2023-01-11", "A"].any()
    assert pool.loc["2023-01-12":, "A"].all()


def test_no_positions_are_not_a_measured_zero_return(market):
    data, factor, cfg = market
    metrics = Backtester(data, cfg).metrics(factor * np.nan, "2023-01-01", "2023-01-06")
    assert metrics["valuation_status"] == "no_positions"
    assert metrics["gross_ann_return"] is None
    assert metrics["net_ann_return"] is None


@pytest.fixture
def dated_contracts():
    # 只有事件时刻来自公开试点配置，所有价格与成交量均为构造数据。
    cfg = load_config("configs/crypto_pilot.yaml")
    dates = pd.date_range("2024-02-01", "2024-06-30")
    names = [f"C{i}USDT" for i in range(10)] + ["OCEANUSDT", "WAVESUSDT"]
    close = pd.DataFrame(100.0, index=dates, columns=names)
    data = {
        "close": close,
        "volume": close * 2,
        "quote_volume": close * 200,
        "funding_rate": close * 0,
    }
    return cfg, data


@pytest.mark.parametrize(
    "symbol,known,settlement",
    [("WAVESUSDT", 4, 11), ("OCEANUSDT", 21, 25)],
)
def test_announced_delisting_respects_entry_exit_and_last_close(
    dated_contracts, symbol, known, settlement
):
    cfg, data = dated_contracts
    events = {e["symbol"]: e for e in cfg["data"]["contract_events"]}
    event = events[symbol]
    end = f"2024-06-{settlement:02d}"
    assert pd.Timestamp(event["available_at"]) == pd.Timestamp(
        f"2024-06-{known:02d}T00:00:00Z"
    )
    assert pd.Timestamp(event["no_open_at"]) == pd.Timestamp(f"{end}T08:30:00Z")
    assert pd.Timestamp(event["settlement_at"]) == pd.Timestamp(f"{end}T09:00:00Z")
    day = pd.Timestamp(end)
    for horizon in (1, 2):
        cfg["backtest"]["rebalance_bars"] = horizon
        first_blocked = day - pd.Timedelta(days=1 + horizon)
        last_safe = first_blocked - pd.Timedelta(days=1)
        pool = build_universe(data, cfg)
        assert pool.at[last_safe, symbol]
        assert not pool.loc[first_blocked:, symbol].any()
        prefix = build_universe(
            {k: v.loc[:first_blocked] for k, v in data.items()}, cfg
        )
        pd.testing.assert_frame_equal(prefix, pool.loc[:first_blocked])
    # 退市日仍有部分日内成交记录，不能当作当日 24:00 的可交易收盘价。
    bt = Backtester(data, cfg)
    assert pd.isna(bt.entry.at[day - pd.Timedelta(days=1), symbol])


def test_frozen_pilot_rejects_missing_or_changed_announcement(dated_contracts):
    cfg, data = dated_contracts
    events = cfg["data"]["contract_events"]
    events[0]["available_at"] = "2024-06-10T00:00:00Z"
    with pytest.raises(ValueError, match="试点合约事件"):
        build_universe(data, cfg)
    cfg["data"]["contract_events"] = []
    with pytest.raises(ValueError, match="试点合约事件"):
        Backtester(data, cfg)


def test_unannounced_delisting_does_not_rewrite_past_signal(dated_contracts):
    cfg, data = dated_contracts
    cfg["data"]["kind"] = "custom"  # 反事实公告仅用于自定义测试，不改变冻结试点协议
    symbol = "WAVESUSDT"
    event = next(e for e in cfg["data"]["contract_events"] if e["symbol"] == symbol)
    event["available_at"] = "2024-06-10T00:00:00Z"
    pool = build_universe(data, cfg)
    assert pool.loc["2024-06-09", symbol]
    assert not pool.loc["2024-06-10", symbol]
    close = data["close"]
    scores = pd.DataFrame(
        [range(12)] * len(close), index=close.index, columns=close.columns
    )
    metrics = Backtester(data, cfg).metrics(
        scores.where(pool), "2024-06-09", "2024-06-11"
    )
    assert metrics["valuation_status"] == "unpriced"
    assert metrics["net_ann_return"] is None
    assert metrics["first_missing_exit"] == {
        "signal_date": "2024-06-09",
        "date": "2024-06-11",
        "symbol": symbol,
    }
