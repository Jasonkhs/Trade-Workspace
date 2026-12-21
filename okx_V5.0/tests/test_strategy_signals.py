"""M03 对训练时点、均线与目标语义做可计算的反例检查。"""

from datetime import UTC, datetime, timedelta

import pytest

from v5.data import PERP, SPOT, DataEngine
from v5.data.contracts import HOUR, stamp
from v5.strategy import (
    ema_direction,
    ema_signal,
    estimate,
    generate_signals,
    history_view,
    rolling_splits,
    scenario_events,
    scenario_round,
    training_manifest,
)

T = datetime(2026, 1, 1, 10, tzinfo=UTC)


def sample(end, value, *, sample_id=None, delay=0, direction=1):
    return {
        "sample_id": sample_id or stamp(end),
        "instrument_id": PERP,
        "horizon": "1h",
        "direction": direction,
        "feature_cutoff": stamp(end - HOUR - timedelta(minutes=2)),
        "entry_time": stamp(end - HOUR),
        "label_end": stamp(end),
        "available_at": stamp(end + timedelta(minutes=delay)),
        "return": value,
        "return_definition": "simple_gross_decimal_1h",
    }


def labels():
    return [
        sample(T - i * HOUR, value)
        for i, value in zip((3, 2, 1, 0), (0.0, 0.0, 0.02, 0.02), strict=True)
    ]


def test_m03_a1_t05_causal_history_forecast_and_features(tmp_path):
    """M03-A1 T05 极端未来点不改变已冻结输入、信号、预测和缺证原因。"""
    engine = DataEngine(tmp_path / "study.db")

    def prices(end, value):
        return scenario_events(end, instrument_id=SPOT, price=str(value))[2]

    engine.ingest([prices(T - i * HOUR, 50000 - i) for i in range(49, -1, -1)])
    bars = engine.get_bars([SPOT], "1h", T - 51 * HOUR, T, T + timedelta(seconds=10))

    def evaluate(rows):
        return [
            history_view(rows, T - i * HOUR + timedelta(seconds=5)) for i in range(50)
        ]

    before = evaluate(bars)
    features = engine.get_features(
        [SPOT], ["close", "return_1h"], T + timedelta(seconds=4)
    )
    engine.ingest([prices(T + HOUR, 5000000)])
    revised = engine.get_bars([SPOT], "1h", T - 51 * HOUR, T + HOUR, T + 2 * HOUR)
    assert len(revised) == len(bars) + 1
    assert before == evaluate(revised)
    assert features == engine.get_features(
        [SPOT], ["close", "return_1h"], T + timedelta(seconds=4)
    )
    assert before[0]["direction"] == 1 and before[-1]["status"] == "NO_NEW_DECISION"
    signal = scenario_round(tmp_path / "view.db", T)["signal"]

    def fit(rows):
        return estimate(
            [signal], rows, T + timedelta(seconds=9), min_samples=4, block_length=2
        )["forecast"]

    assert fit(labels()) == fit([*labels(), sample(T + HOUR, 0.2)])


def test_m03_a2_t05_cutoff_filters_future_and_unpublished_labels():
    """M03-A2 T05 标签结束与标签已发布两个条件缺一不可。"""
    rows = [
        sample(T + timedelta(minutes=15), 0.5, sample_id="future"),
        sample(T - timedelta(minutes=5), 0.1, sample_id="late", delay=8),
        *labels(),
    ]
    body = training_manifest(rows, T, instrument_id=PERP, direction=1)
    assert body["included"] == labels()
    assert body["excluded"] == [
        {"sample_id": "future", "reason": "LABEL_NOT_ENDED"},
        {"sample_id": "late", "reason": "LABEL_NOT_PUBLISHED"},
    ]
    splits = list(
        rolling_splits(
            rows + [sample(T + HOUR, 0.1, sample_id="next")],
            [T, T + 2 * HOUR],
            validation_hours=1,
        )
    )
    assert set(splits[0]["purged"]) == {"late", "future"}
    assert splits[0]["validation"] == ["next"]
    assert all(key in splits[1]["train"] for key in ("future", "late", "next"))


def test_m03_a3_t30_bootstrap_mean_standard_error_and_insufficient(tmp_path):
    """M03-A3 T30 块均值 0、0.01、0.02 对应 0.01 的样本标准差。"""
    signal = scenario_round(tmp_path / "view.db", T)["signal"]

    def fit(rows):
        return estimate(
            [signal],
            rows,
            T + timedelta(seconds=8),
            min_samples=4,
            block_length=2,
            draws=[[0, 0], [0, 1], [1, 1]],
        )

    result = fit(labels())
    assert result["forecast"]["expected_return"] == [0.01]
    assert result["forecast"]["expected_return_se"] == [0.01]
    assert result["forecast"]["horizon"] == "1h"
    assert result["forecast"]["instrument_ids"] == [PERP]
    assert result["evidence"][PERP]["base"]["replicate_means"] == [0.0, 0.01, 0.02]
    insufficient = fit(labels()[:3] + [sample(T + HOUR, 0.20)])
    assert insufficient["forecast"] is None
    assert insufficient["reasons"] == [f"{PERP}:INSUFFICIENT_SAMPLES"]
    with pytest.raises(ValueError, match="期限"):
        estimate(
            [{**signal, "holding_horizon": "1d"}], labels(), T + timedelta(seconds=10)
        )


def test_m03_a4_t35_explicit_exit_keep_or_missing(tmp_path):
    """M03-A4 T35 目标零不会被缺数据或 HOLD 隐式触发。"""
    db = tmp_path / "view.db"
    zero = scenario_round(db, T, direction=0)
    hold = scenario_round(db, T, mode="hold")
    missing = scenario_round(db, T, mode="missing")
    assert zero["status"] == "TARGET" and zero["signal"]["direction"] == 0
    assert zero["signal"]["trade_plan"][PERP]["exit_signal"] is True
    assert hold["status"] == "HOLD" and hold["signal"] is None
    assert missing["status"] == "NO_NEW_DECISION" and missing["signal"] is None
    quote_gap = scenario_round(tmp_path / "gap.db", T, include_quote=False)
    assert quote_gap["signal"] is None and quote_gap["forecast"] is None
    assert any("ask_price:MISSING" in x for x in quote_gap["reasons"])
    empty = {**zero["features"], "values": {"close": None}}
    assert (
        generate_signals(
            zero["market"],
            empty,
            T + timedelta(seconds=6),
            direction=1,
            stop_price="49000",
        )["status"]
        == "NO_NEW_DECISION"
    )


def test_ema_compat_and_missing_window(tmp_path):
    assert ema_direction(["1"] * 47) is None
    assert ema_direction(["2"] * 48) == 0
    assert ema_direction([str(i) for i in range(1, 49)]) == 1
    assert ema_direction([str(i) for i in range(48, 0, -1)]) == 0
    assert ema_direction(["1", "1", "3"], fast=2, slow=3) == 1
    assert ema_direction(["3", "3", "1"], fast=2, slow=3) == 0
    db = tmp_path / "view.db"
    engine = DataEngine(db)
    view = scenario_round(db, T, instrument_id=SPOT)
    cutoff = T + timedelta(seconds=7)

    def ema():
        return ema_signal(
            engine, view["market"], view["features"], cutoff, stop_fraction="0.02"
        )

    assert ema()["status"] == "NO_NEW_DECISION"
    engine.ingest(
        [
            scenario_events(T - i * HOUR, instrument_id=SPOT, price=str(50000 - i))[2]
            for i in range(47, 0, -1)
        ]
    )
    assert ema()["signal"]["direction"] == 1
    assert ema()["signal"]["trade_plan"][SPOT]["stop_price"] == "49000.00"


def test_t30_daily_ranking_and_unsupported_price_order(tmp_path):
    """T30 拒绝直接将日频排名送入小时策略。"""
    view = scenario_round(tmp_path / "view.db", T)
    daily = {**view["features"], "lookback_definition": {"timeframe": "1d"}}
    assert (
        generate_signals(
            view["market"],
            daily,
            T + timedelta(seconds=7),
            direction=1,
            stop_price="49000",
        )["status"]
        == "NO_NEW_DECISION"
    )
    wrong = scenario_round(tmp_path / "short.db", T, direction=-1, stop_price="49000")
    assert wrong["signal"] is None
    correct = scenario_round(tmp_path / "short.db", T, direction=-1, stop_price="51000")
    assert correct["signal"]["direction"] == -1


def test_t05_history_bound_before_signal_and_forecast(tmp_path):
    """T05 归档信号须绑定真实历史指纹，错方向和未来时点不能进入本次输入。"""
    work = DataEngine(tmp_path / "history.db")
    work.ingest(
        [
            scenario_events(T - i * HOUR, instrument_id=SPOT, price=str(50000 - i))[2]
            for i in range(48)
        ]
    )
    cutoff = T + timedelta(seconds=4)
    bars = work.get_bars([SPOT], "1h", T - 48 * HOUR, T, cutoff)
    history = history_view(bars, cutoff)
    path = tmp_path / "decisions.db"
    result = scenario_round(path, T, history=history, instrument_id=SPOT)
    assert result["signal"]["source_versions"]["ema_history"] == history["content_hash"]
    assert result["signal"]["strategy_version"] == history["strategy_version"]
    with pytest.raises(ValueError, match="指纹"):
        scenario_round(path, T, history={**history, "content_hash": "changed"})
    with pytest.raises(ValueError, match="方向"):
        scenario_round(path, T, history=history, direction=0)
    with pytest.raises(ValueError, match="截止后"):
        scenario_round(path, T, history=history_view(bars, T + timedelta(seconds=60)))
    missing = history_view([], cutoff)
    no_view = scenario_round(
        path, T, history=missing, direction=None, mode="missing", instrument_id=SPOT
    )
    assert "HISTORY_GAP_OR_WARMUP" in no_view["reasons"] and no_view["signal"] is None
