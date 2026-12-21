import sys
import os
import pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from execution.order_state import transition
from execution.reconciliation import compare_positions
from risk.position_manager import calculate_notional
from risk.risk_manager import RiskManager
from monitoring.market_monitor import validate_ohlcv_bar
from backtest.cost_model import round_trip_cost_pct, net_return
from backtest.backtest_engine import run_signal_backtest
from backtest.performance import summarize
from backtest.data_loader import (
    align_funding_events_to_bars, align_ohlcv_frames, clean_ohlcv_frame,
    load_ohlcv_csv,
)
from strategies.trend_following import generate_signals
from strategies.alpha_factors import (
    FACTOR_COLS, _capped_simplex_weights, rolling_ic_weights, build_factors,
    execution_aligned_forward_return,
)
from strategies.signal_engine import generate_factor_signals
from unittest.mock import patch

def test_order_state_transition():
    assert transition("created", "submitted") == "submitted"

def test_invalid_order_transition_rejected():
    try:
        transition("filled", "submitted")
        assert False
    except ValueError:
        assert True

def test_position_reconciliation():
    assert compare_positions({"BTC": 1}, {"BTC": 1}) == []
    assert compare_positions({"BTC": 1}, {"BTC": 0})

def test_minimum_lot_skips():
    r = calculate_notional(100, .01, .002, min_notional=1000)
    assert r.notional == 0

def test_non_positive_net_edge_blocked():
    ok, reason = RiskManager().approve(100, 0, 0, 10, -0.001)
    assert not ok and reason == "non_positive_expected_net_return"


def test_non_finite_risk_input_blocked():
    ok, reason = RiskManager().approve(100, 0, 0, float("nan"), .01)
    assert not ok and reason == "non_finite_risk_input"

def test_market_bar_validation():
    assert validate_ohlcv_bar({"open":1,"high":2,"low":.5,"close":1.5,"volume":10})[0]
    assert not validate_ohlcv_bar({"open":1,"high":.5,"low":.2,"close":1.5,"volume":10})[0]

def test_cost_model():
    c = round_trip_cost_pct(.0005, .0002, .0002, .0001)
    assert abs(net_return(.01, c) - .0085) < 1e-9

def test_ema_strategy_signal_is_used_next_bar_and_costs_follow_turnover():
    bars = generate_signals(
        pd.DataFrame({"close": [10, 10, 10, 12, 14, 16]}),
        fast=2, slow=3,
    )
    assert set(bars.signal.unique()).issubset({-1, 0, 1})
    result = run_signal_backtest(
        bars.assign(open=bars.close, signal=1), fee_pct=.001,
        entry_slippage_pct=.002, exit_slippage_pct=.003,
    )
    assert result.position.iloc[0] == 0
    assert result.execution_cost.iloc[1] == .003
    assert result.cost.iloc[1] == .003


def test_capped_factor_weights_sum_to_one_without_exceeding_cap():
    weights = _capped_simplex_weights([100] + [1] * 9, upper=.25)
    assert abs(float(weights.sum()) - 1.0) < 1e-12
    assert weights.max() <= .25 + 1e-12


def test_factor_ic_weights_do_not_use_unmatured_future_labels():
    import numpy as np
    rng = np.random.default_rng(17)
    n = 80
    frame = pd.DataFrame({"open": 100 * np.exp(np.cumsum(rng.normal(0, .01, n)))})
    for col in FACTOR_COLS:
        frame[col] = rng.normal(size=n)
    changed = frame.copy()
    changed.loc[60:, "open"] *= 3.0
    a = rolling_ic_weights(frame, horizon=3, lookback=20, min_obs=10)
    b = rolling_ic_weights(changed, horizon=3, lookback=20, min_obs=10)
    weight_columns = ["w_" + col for col in FACTOR_COLS]
    assert np.allclose(a.loc[40, weight_columns], b.loc[40, weight_columns])
    assert not a.loc[12, "alpha_ready"]
    assert a.loc[13, "alpha_ready"]


def test_alpha_ready_requires_minimum_matured_pairs_for_every_factor():
    import numpy as np
    n, valid_start, horizon, min_obs = 28, 8, 2, 5
    frame = pd.DataFrame({"open": np.linspace(100, 130, n)})
    for col in FACTOR_COLS:
        values = np.arange(n, dtype=float)
        values[:valid_start] = np.nan
        frame[col] = values
    result = rolling_ic_weights(frame, horizon=horizon, lookback=12, min_obs=min_obs)
    expected_first_ready = valid_start + horizon + min_obs
    assert not result.loc[expected_first_ready - 1, "alpha_ready"]
    assert result.loc[expected_first_ready, "alpha_ready"]
    assert result.index[result.alpha_ready][0] == expected_first_ready


def test_factor_mining_label_matches_next_open_horizon_return():
    opens = pd.Series([10.0, 12.0, 13.0, 15.0, 20.0, 21.0])
    labels = execution_aligned_forward_return(opens, horizon=2)
    assert abs(labels.iloc[0] - (15 / 12 - 1)) < 1e-12
    assert abs(labels.iloc[1] - (20 / 13 - 1)) < 1e-12
    assert pd.isna(labels.iloc[-2])


def test_label_maturity_boundary_ignores_exit_open_until_it_is_observed():
    import numpy as np
    open_prices = np.array([100, 100, 100, 101, 102, 103, 104, 105, 106], dtype=float)
    frame = pd.DataFrame({"open": open_prices})
    for col in FACTOR_COLS:
        frame[col] = np.arange(len(frame), dtype=float)
    changed = frame.copy()
    changed.loc[7, "open"] = 200.0  # Exit open for sample j=4, which matures at signal row i=7.
    before = rolling_ic_weights(frame, horizon=2, lookback=8, min_obs=3)
    before_changed = rolling_ic_weights(changed, horizon=2, lookback=8, min_obs=3)
    assert before.loc[6, "alpha_confidence"] == before_changed.loc[6, "alpha_confidence"]
    assert before.loc[7, "alpha_confidence"] != before_changed.loc[7, "alpha_confidence"]


def test_factor_signal_thresholds_and_unready_rows():
    scored = pd.DataFrame({
        "alpha_score": [.51, .49, -.49, -.51, .9],
        "alpha_ready": [True, True, True, True, False],
    })
    with patch("strategies.signal_engine.make_alpha_frame", return_value=scored):
        result = generate_factor_signals(pd.DataFrame(), long_threshold=.5, short_threshold=-.5)
    assert result.signal.tolist() == [1, 0, 0, -1, 0]
    assert result.signal_reason.iloc[-1] == "factor_warmup"


def test_factor_signal_rejects_non_finite_or_reversed_thresholds():
    with patch("strategies.signal_engine.make_alpha_frame"):
        for long_threshold, short_threshold in [(float("nan"), -.5), (.5, float("inf")), (-.5, .5)]:
            try:
                generate_factor_signals(
                    pd.DataFrame(), long_threshold=long_threshold,
                    short_threshold=short_threshold,
                )
                assert False
            except ValueError:
                pass


def test_factor_ic_rejects_min_obs_larger_than_lookback():
    import numpy as np
    frame = pd.DataFrame({"open": np.arange(1.0, 30.0)})
    for col in FACTOR_COLS:
        frame[col] = np.arange(len(frame), dtype=float)
    try:
        rolling_ic_weights(frame, horizon=2, lookback=10, min_obs=11)
        assert False
    except ValueError:
        pass


def test_factor_builder_sorts_by_timestamp_and_rejects_gaps():
    import numpy as np
    n = 150
    close = np.linspace(100, 120, n)
    bars = pd.DataFrame({
        "ts": np.arange(n, dtype="int64") * 3_600_000,
        "open": close, "high": close * 1.01, "low": close * .99,
        "close": close, "volume": np.ones(n),
    })
    built = build_factors(bars.iloc[::-1].reset_index(drop=True))
    assert built.ts.is_monotonic_increasing
    with_gap = bars.drop(index=50).reset_index(drop=True)
    try:
        build_factors(with_gap)
        assert False
    except ValueError as exc:
        assert "continuous" in str(exc)


def test_real_factor_pipeline_stays_flat_until_features_and_labels_are_ready():
    import numpy as np
    n = 180
    close = 100 * np.exp(np.cumsum(np.sin(np.arange(n) / 9) * .001 + .0001))
    previous = np.r_[close[0], close[:-1]]
    frame = pd.DataFrame({
        "ts": np.arange(n, dtype="int64") * 3_600_000,
        "open": previous,
        "high": np.maximum(previous, close) * 1.002,
        "low": np.minimum(previous, close) * .998,
        "close": close,
        "volume": 100 + np.arange(n) % 17,
    })
    result = generate_factor_signals(
        frame, horizon=2, lookback=40, min_obs=20,
        long_threshold=.2, short_threshold=-.2,
    )
    assert result.signal.isin([-1, 0, 1]).all()
    assert (result.loc[~result.alpha_ready, "signal"] == 0).all()
    assert result.alpha_ready.any()


def test_open_to_open_backtest_costs_open_close_and_flip():
    bars = pd.DataFrame({
        "open": [10.0, 11.0, 12.0, 13.0, 14.0],
        "close": [10.0, 100.0, 12.0, 13.0, 14.0],
        "signal": [1, 0, -1, -1, -1],
    })
    result = run_signal_backtest(
        bars, fee_pct=.001, entry_slippage_pct=.002, exit_slippage_pct=.003,
    )
    assert result.position.tolist() == [0, 1, 0, -1, -1]
    assert result.execution_cost.iloc[1] == .003  # one entry side
    assert result.execution_cost.iloc[2] == .004  # one exit side
    assert result.execution_cost.iloc[3] == .003  # new short side after closing long
    assert result.cost.iloc[1] == .003
    assert result.cost.iloc[2] == .004
    assert result.cost.iloc[3] == .003
    assert result.cost.iloc[4] == 0
    assert abs(result.gross_return.iloc[2] - (12 / 11 - 1)) < 1e-12
    assert result.gross_return.iloc[1] == 0  # close[1] spike cannot be captured


def test_open_to_open_backtest_flip_pays_close_and_open_costs():
    bars = pd.DataFrame({"open": [10, 11, 12, 13], "signal": [1, -1, -1, -1]})
    result = run_signal_backtest(
        bars, fee_pct=.001, entry_slippage_pct=.002, exit_slippage_pct=.003,
    )
    assert result.execution_cost.iloc[2] == .007
    assert result.cost.iloc[2] == .007


def test_last_open_execution_is_omitted_without_a_following_return():
    bars = pd.DataFrame({"open": [10, 11, 12], "signal": [0, 1, 1]})
    result = run_signal_backtest(bars)
    assert result.position.iloc[-1] == result.position.iloc[-2]
    assert result.execution_cost.iloc[-1] == 0


def test_directional_funding_rate_sign_and_column_input():
    bars = pd.DataFrame({"open": [10, 11, 12, 13, 14], "signal": [1, 1, -1, -1, -1],
                         "funding": [0.0, .01, .01, .02, .03]})
    by_column = run_signal_backtest(bars, funding_rate_col="funding")
    # The long held at open[2] pays the positive settlement rate.
    assert abs(by_column.funding_cost.iloc[2] - .01) < 1e-12
    # The short held at open[4] receives the positive settlement rate.
    assert abs(by_column.funding_cost.iloc[4] + .03) < 1e-12
    by_parameter = run_signal_backtest(bars, funding_rate_pct=.01)
    assert abs(by_parameter.funding_cost.iloc[2] - .01) < 1e-12
    assert abs(by_parameter.funding_cost.iloc[4] + .01) < 1e-12


def test_csv_loader_preserves_requested_funding_column(tmp_path):
    bars = pd.DataFrame({
        "ts": [0, 3_600_000, 7_200_000],
        "open": [10, 11, 12], "high": [11, 12, 13],
        "low": [9, 10, 11], "close": [10.5, 11.5, 12.5],
        "volume": [1, 1, 1], "funding": [0, .001, 0],
    })
    csv_path = tmp_path / "bars.csv"
    bars.to_csv(csv_path, index=False)
    loaded = load_ohlcv_csv(csv_path, extra_numeric_columns=["funding"])
    assert loaded.funding.tolist() == [0, .001, 0]


def test_csv_loader_rejects_missing_funding_rates_without_dropping_bar(tmp_path):
    bars = pd.DataFrame({
        "ts": [0, 3_600_000, 7_200_000],
        "open": [10, 11, 12], "high": [11, 12, 13],
        "low": [9, 10, 11], "close": [10.5, 11.5, 12.5],
        "volume": [1, 1, 1], "funding": [0, float("nan"), 0],
    })
    csv_path = tmp_path / "missing_funding.csv"
    bars.to_csv(csv_path, index=False)
    try:
        load_ohlcv_csv(csv_path, extra_numeric_columns=["funding"])
        assert False
    except ValueError as exc:
        assert "use 0 outside funding settlement intervals" in str(exc)


def test_csv_loader_rejects_required_ohlcv_as_funding_column(tmp_path):
    csv_path = tmp_path / "required_column.csv"
    pd.DataFrame({
        "ts": [0], "open": [10], "high": [11], "low": [9],
        "close": [10.5], "volume": [1],
    }).to_csv(csv_path, index=False)
    try:
        load_ohlcv_csv(csv_path, extra_numeric_columns=["close"])
        assert False
    except ValueError as exc:
        assert "must not replace required OHLCV" in str(exc)


def test_csv_loader_rejects_missing_or_nonfinite_required_ohlcv(tmp_path):
    base = {"ts": [0, 3_600_000], "open": [10.0, 11.0], "high": [11.0, 12.0],
            "low": [9.0, 10.0], "close": [10.5, 11.5], "volume": [1.0, 1.0]}
    for column, value in [("close", float("nan")), ("volume", float("inf"))]:
        bars = pd.DataFrame(base)
        bars.loc[1, column] = value
        csv_path = tmp_path / f"bad_{column}.csv"
        bars.to_csv(csv_path, index=False)
        try:
            load_ohlcv_csv(csv_path)
            assert False
        except ValueError as exc:
            assert "required OHLCV" in str(exc)


def test_data_cleaner_keeps_confirmed_sorted_bars_and_rejects_gaps():
    bars = pd.DataFrame({
        "ts": [3_600_000, 0, 7_200_000],
        "open": [11, 10, 12], "high": [12, 11, 13],
        "low": [10, 9, 11], "close": [11.5, 10.5, 12.5],
        "volume": [1, 1, 1], "confirm": ["1", "1", "0"],
    })
    cleaned = clean_ohlcv_frame(
        bars, expected_interval_ms=3_600_000, require_contiguous=True,
    )
    assert cleaned.ts.tolist() == [0, 3_600_000]
    gap_bars = bars.iloc[[1, 2]].copy()
    gap_bars["confirm"] = "1"
    try:
        clean_ohlcv_frame(gap_bars, expected_interval_ms=3_600_000,
                          require_contiguous=True)
        assert False
    except ValueError as exc:
        assert "gaps" in str(exc)


def test_iso_timestamps_are_normalized_to_milliseconds():
    frame = pd.DataFrame({
        "ts": ["2024-01-01T00:00:00Z", "2024-01-01T01:00:00Z"],
        "open": [10, 11], "high": [11, 12], "low": [9, 10],
        "close": [10.5, 11.5], "volume": [1, 2],
    })
    result = clean_ohlcv_frame(frame, expected_interval_ms=3_600_000, require_contiguous=True)
    assert result.ts.tolist() == [1_704_067_200_000, 1_704_070_800_000]


def test_factor_mining_honors_iso_end_timestamp():
    from strategies.factor_mining import fetch_history

    class Client:
        def fetch_history_candles(self, inst, bar, start, end):
            assert start == 1_704_067_200_000
            assert end == 1_704_153_600_000
            return pd.DataFrame({
                "ts": [end - 3_600_000], "open": [10], "high": [11],
                "low": [9], "close": [10.5], "volume": [1],
            })

    result = fetch_history("BTC-USDT-SWAP", days=1, end="2024-01-02T00:00:00Z", client=Client())
    assert len(result) == 1


def test_funding_settlements_align_to_exact_bar_open_and_keep_unknown_coverage_nan():
    bars = pd.DataFrame({
        "ts": [0, 3_600_000, 7_200_000, 10_800_000, 14_400_000],
        "open": [10, 11, 12, 13, 14], "high": [11, 12, 13, 14, 15],
        "low": [9, 10, 11, 12, 13], "close": [10.5, 11.5, 12.5, 13.5, 14.5],
        "volume": [1, 2, 3, 4, 5],
    })
    funding = pd.DataFrame({
        "fundingTime": [3_600_000, 10_800_000],
        "realizedRate": [.001, -.002],
    })
    result = align_funding_events_to_bars(bars, funding)
    assert pd.isna(result.funding_rate.iloc[0])
    assert result.funding_rate.iloc[1] == .001
    assert result.funding_rate.iloc[2] == 0
    assert result.funding_rate.iloc[3] == -.002
    assert pd.isna(result.funding_rate.iloc[4])


def test_multi_instrument_alignment_uses_common_timestamps_without_filling():
    def frame(timestamps):
        values = [100 + i for i in range(len(timestamps))]
        return pd.DataFrame({
            "ts": timestamps, "open": values, "high": [x + 1 for x in values],
            "low": [x - 1 for x in values], "close": values,
            "volume": [1] * len(values),
        })

    panel = align_ohlcv_frames({
        "BTC-USDT-SWAP": frame([0, 3_600_000, 7_200_000]),
        "ETH-USDT-SWAP": frame([3_600_000, 7_200_000, 10_800_000]),
    }, expected_interval_ms=3_600_000)
    assert panel.ts.unique().tolist() == [3_600_000, 7_200_000]
    assert len(panel) == 4
    assert panel["instId"].value_counts().to_dict() == {
        "BTC-USDT-SWAP": 2, "ETH-USDT-SWAP": 2,
    }


def test_backtest_api_rejects_funding_rate_column_that_is_ohlcv():
    bars = pd.DataFrame({"open": [10, 11], "close": [10, 11], "signal": [0, 1]})
    try:
        run_signal_backtest(bars, funding_rate_col="close")
        assert False
    except ValueError as exc:
        assert "required OHLCV" in str(exc)


def test_backtest_rejects_non_finite_signal():
    bars = pd.DataFrame({"open": [10, 11], "signal": [1, float("nan")]})
    try:
        run_signal_backtest(bars)
        assert False
    except ValueError:
        pass

def test_performance_drawdown_includes_first_loss():
    stats = summarize([-.1, .05])
    assert stats["max_drawdown"] < 0
