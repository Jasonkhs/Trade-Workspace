"""Independent v2 regression checks with hand-computable outcomes."""

import numpy as np
import pandas as pd
import pytest
from test_public_data_contract import (
    _BundleArchive,
    _kline_zip_for,
    _mini_bundle,
    _mini_config,
    tmp_dir,  # noqa: F401  # pytest fixture
)

from backtest import run_backtest
from data import PITDataLoader


def test_build_bundle_rejects_simultaneous_execution(tmp_dir):  # noqa: F811
    from data.ingest import build_bundle

    archive = _BundleArchive({"AAAUSDT": _kline_zip_for(tmp_dir, "AAAUSDT", 28)})
    with pytest.raises(ValueError):
        build_bundle(
            archive,
            {"selected": ["AAAUSDT"], "benchmark": None},
            start="2023-01",
            end="2023-01",
            execution_delay_days=1,
        )


@pytest.mark.parametrize("short", [False, True])
def test_zero_recovery_settles_actual_units_exactly_once(short):
    bundle = _mini_bundle(n_days=30, delist_day=15)
    bundle.derivs["funding_rate_8h"] = 0.0
    loader = PITDataLoader(bundle)
    scores = pd.DataFrame(
        {
            "AAAUSDT": 1.0,
            "BBBUSDT": 0.5,
            "CCCUSDT": -2.0 if short else 2.0,
            "DDDUSDT": 0.0,
        },
        index=loader.price_dates()[3:],
    )
    cfg = _mini_config()
    cfg["backtest"]["delist_recovery"] = "zero"
    result = run_backtest(loader, scores, cfg, portfolio_method="long_short")
    events = [
        x
        for x in result["diagnostics"]["delist_settlements"]
        if x["symbol"] == "CCCUSDT"
    ]
    assert len(events) == 1
    event = events[0]
    assert event["price"] == 0.0
    assert event["recovery_mode"] == "zero"
    units = event["units"]
    assert units < 0 if short else units > 0
    assert event["settlement_pnl_usd"] == pytest.approx(-units * 100.0)
    assert pd.to_datetime(event["date"], utc=True) > pd.Timestamp(
        "2024-01-16", tz="UTC"
    )
    assert (
        result["positions"]
        .loc[pd.to_datetime(event["date"], utc=True) :, "CCCUSDT"]
        .eq(0)
        .all()
    )


@pytest.mark.parametrize("year,n", [(2024, 366), (2025, 365)])
def test_segment_calendar_returns_include_first_and_last_day(year, n):
    from backtest.metrics import segment_performance

    dates = pd.date_range(f"{year}-01-01", periods=n + 1, tz="UTC")
    daily = np.full(n, 0.0001)
    daily[0], daily[-1] = -0.1, 0.02
    nav = pd.Series(np.r_[100.0, 100.0 * np.cumprod(1 + daily)], index=dates)
    row = segment_performance(nav, {"period": (f"{year}-01-01", f"{year}-12-31")}).loc[
        "period"
    ]
    assert row.n_returns == n
    assert row.total_return == pytest.approx(np.prod(1 + daily) - 1)
    assert row.annualized_return == pytest.approx(np.prod(1 + daily) ** (365 / n) - 1)
    assert row.sharpe == pytest.approx(daily.mean() / daily.std() * np.sqrt(365))
    assert row.start_anchor == f"{year}-01-01"
    assert row.max_drawdown == pytest.approx(-0.1)
