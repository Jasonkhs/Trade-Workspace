"""Pure synthetic regression tests for C-P3 weekly Monday cadence, strict_ex_ante, and C05."""

from __future__ import annotations

from decimal import Decimal

from spot17.backtest import BacktestConfig, run_backtest, verify_prefix_zero_diff
from spot17.contract import HOUR_MS, INNER_START_MS
from spot17.strategies import C05DualMomVol8DDThrottleWeekly
from spot17.verify_cp3 import derive_cp3_verdict
from tests.test_cp2 import _make_cp2_dataset

DAY_MS = 86_400_000


def test_c05_weekly_only_trades_on_mondays_and_preserves_prefix_and_ledger() -> None:
    ds = _make_cp2_dataset(n_days=160, jump_day=120)
    strategy = C05DualMomVol8DDThrottleWeekly()
    cfg = BacktestConfig(
        cost_one_way_bps=10,
        delay_minutes=0,
        warmup_days=90,
        execution_causality_mode="strict_ex_ante",
        rebalance_weekday_utc=0,
    )
    res = run_backtest(ds, strategy, cfg)

    assert res.double_ledger_passed is True
    assert res.double_ledger_max_rel_err <= 1e-8
    assert res.margin_touch_count == 0
    assert res.min_cash_dec >= Decimal("0")
    assert res.trade_count > 0

    # Verify ZERO turnover on every non-Monday UTC day!
    for day_ts, gross_to in zip(res.daily_ts, res.daily_gross_turnover):
        weekday = ((day_ts // DAY_MS) + 3) % 7
        if weekday != 0:
            assert gross_to == 0.0

    cutoff_ms = INNER_START_MS + 130 * 24 * HOUR_MS
    pcheck = verify_prefix_zero_diff(ds, strategy, cfg, cutoff_ms, res)
    assert pcheck["passed"] is True
    assert pcheck["mismatch_hours"] == 0
    assert pcheck["max_abs_equity_diff"] == "0"


def test_c05_weekly_strict_ex_ante_ignores_exec_hour_expost_flags() -> None:
    ds_clean = _make_cp2_dataset(n_days=145)
    # Day 93 (2022-04-04) is a Monday UTC
    ds_mut = _make_cp2_dataset(
        n_days=145,
        expost_exec_hour_zero_vol_day=93,
        expost_exec_hour_anomaly_day=100,
    )
    strategy = C05DualMomVol8DDThrottleWeekly()
    cfg = BacktestConfig(
        cost_one_way_bps=10,
        skip_anomaly_hours=True,
        execution_causality_mode="strict_ex_ante",
        rebalance_weekday_utc=0,
    )
    r_clean = run_backtest(ds_clean, strategy, cfg)
    r_mut = run_backtest(ds_mut, strategy, cfg)
    assert r_clean.hourly_equity_dec == r_mut.hourly_equity_dec
    assert r_clean.trade_count == r_mut.trade_count


def test_derive_cp3_verdict() -> None:
    assert derive_cp3_verdict(
        {
            "C05": {
                "gate_verdict": {"all_passed": False},
                "cost_tiers": {"2x": {"net_annualized_return_pct": 9.0}},
            }
        }
    ) == ("ARCHIVE_C_P3_NO_PASSING_CANDIDATE", None)

    assert derive_cp3_verdict(
        {
            "C05": {
                "gate_verdict": {"all_passed": True},
                "cost_tiers": {"2x": {"net_annualized_return_pct": 9.0}},
            }
        }
    ) == ("PASS_CANDIDATE_FOUND", "C05")
