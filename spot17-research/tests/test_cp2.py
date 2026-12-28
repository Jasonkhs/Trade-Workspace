"""Pure synthetic regression tests for C-P2 strict_ex_ante causality, C03/C04, and verdict derivation."""

from __future__ import annotations

from decimal import Decimal
import math

import pytest

from spot17.backtest import (
    BacktestConfig,
    PanelDataset,
    build_dataset_from_arrays,
    run_backtest,
    verify_prefix_zero_diff,
)
from spot17.contract import HOUR_MS, INNER_START_MS
from spot17.strategies import C03DualMomVol8DDThrottle, C04DualMomBreadthDDThrottle
from spot17.verify_cp2 import derive_cp2_verdict


def _make_cp2_dataset(
    *,
    n_days: int = 160,
    jump_day: int | None = None,
    expost_exec_hour_zero_vol_day: int | None = None,
    expost_exec_hour_anomaly_day: int | None = None,
    prior_hour_anomaly_day: int | None = None,
) -> PanelDataset:
    symbols = ("AAA-USDT", "BBB-USDT", "CCC-USDT", "DDD-USDT")
    total_hours = n_days * 24
    n_sym = len(symbols)
    status = [["complete"] * total_hours for _ in range(n_sym)]
    open_dec: list[list[Decimal | None]] = [[None] * total_hours for _ in range(n_sym)]
    close_dec: list[list[Decimal | None]] = [[None] * total_hours for _ in range(n_sym)]
    vol_quote = [[1_000_000.0] * total_hours for _ in range(n_sym)]
    all_zero_vol = [[0] * total_hours for _ in range(n_sym)]
    has_anomaly = [[0] * total_hours for _ in range(n_sym)]
    slices: dict[tuple[int, int, int], tuple[Decimal, float, Decimal, float]] = {}

    drifts = (0.0025, 0.0018, 0.0012, 0.0006)
    for si in range(n_sym):
        px = 100.0
        for d in range(n_days):
            day_ts = INNER_START_MS + d * 86_400_000
            daily_mult = math.exp(drifts[si] + 0.014 * math.sin((d + si * 5) * 0.35))
            if jump_day is not None and d == jump_day and si == 0:
                daily_mult = 2.0
            day_open = px
            day_close = px * daily_mult
            for hh in range(24):
                h = d * 24 + hh
                op = day_open + (day_close - day_open) * (hh / 24.0)
                cl = day_open + (day_close - day_open) * ((hh + 1) / 24.0)
                open_dec[si][h] = Decimal(f"{op:.6f}")
                close_dec[si][h] = Decimal(f"{cl:.6f}")
                if (
                    expost_exec_hour_zero_vol_day is not None
                    and d == expost_exec_hour_zero_vol_day
                    and hh == 0
                ):
                    all_zero_vol[si][h] = 1
                if (
                    expost_exec_hour_anomaly_day is not None
                    and d == expost_exec_hour_anomaly_day
                    and hh == 0
                ):
                    has_anomaly[si][h] = 1
                if (
                    prior_hour_anomaly_day is not None
                    and d == prior_hour_anomaly_day - 1
                    and hh == 23
                ):
                    has_anomaly[si][h] = 1
            for dmin in (0, 1, 5, 60):
                px_sl = Decimal(f"{day_open * (1.0 + dmin * 0.0001):.6f}")
                vq_sl = Decimal("5000.000000")
                slices[(si, day_ts, dmin)] = (px_sl, float(px_sl), vq_sl, float(vq_sl))
            px = day_close

    return build_dataset_from_arrays(
        symbols=symbols,
        start_ms=INNER_START_MS,
        total_hours=total_hours,
        status=status,
        open_dec=open_dec,
        close_dec=close_dec,
        vol_quote_flt=vol_quote,
        all_zero_vol=all_zero_vol,
        has_anomaly=has_anomaly,
        rebalance_slices=slices,
    )


@pytest.mark.parametrize(
    "strategy", [C03DualMomVol8DDThrottle(), C04DualMomBreadthDDThrottle()]
)
def test_cp2_strict_ex_ante_ignores_expost_exec_hour_flags(strategy) -> None:
    """Prove strict_ex_ante NEVER looks at ex-post full-hour all_zero_vol/has_anomaly of h_exec."""
    ds_clean = _make_cp2_dataset(n_days=145)
    ds_expost_mutated = _make_cp2_dataset(
        n_days=145,
        expost_exec_hour_zero_vol_day=100,
        expost_exec_hour_anomaly_day=102,
    )
    cfg_strict = BacktestConfig(
        cost_one_way_bps=10,
        skip_anomaly_hours=True,
        execution_causality_mode="strict_ex_ante",
    )
    res_clean = run_backtest(ds_clean, strategy, cfg_strict)
    res_mut = run_backtest(ds_expost_mutated, strategy, cfg_strict)

    # Bit-for-bit identical equity and trade count -> ZERO intra-hour lookahead!
    assert res_clean.hourly_equity_dec == res_mut.hourly_equity_dec
    assert res_clean.trade_count == res_mut.trade_count
    assert res_mut.anomaly_skipped_trades == 0

    # Prior closed hour (h_exec - 1) anomaly IS observed and skipped ex-ante
    ds_prior = _make_cp2_dataset(n_days=145, prior_hour_anomaly_day=91)
    res_prior = run_backtest(ds_prior, strategy, cfg_strict)
    assert res_prior.anomaly_skipped_trades > 0


@pytest.mark.parametrize(
    "strategy", [C03DualMomVol8DDThrottle(), C04DualMomBreadthDDThrottle()]
)
def test_cp2_prefix_zero_diff_double_ledger_and_jump_zero_touch(strategy) -> None:
    ds = _make_cp2_dataset(n_days=160, jump_day=120)
    cfg = BacktestConfig(
        cost_one_way_bps=10,
        delay_minutes=0,
        warmup_days=90,
        execution_causality_mode="strict_ex_ante",
    )
    res = run_backtest(ds, strategy, cfg)

    assert res.double_ledger_passed is True
    assert res.double_ledger_max_rel_err <= 1e-8
    assert res.margin_touch_count == 0
    assert res.min_cash_dec >= Decimal("0")
    assert res.max_gross_weight_observed <= 1.0 + 1e-9

    cutoff_ms = INNER_START_MS + 130 * 24 * HOUR_MS
    pcheck = verify_prefix_zero_diff(ds, strategy, cfg, cutoff_ms, res)
    assert pcheck["passed"] is True
    assert pcheck["mismatch_hours"] == 0
    assert pcheck["max_abs_equity_diff"] == "0"


def test_derive_cp2_verdict_picks_highest_2x_cagr_passing_candidate() -> None:
    cands_none = {
        "C03": {
            "gate_verdict": {"all_passed": False},
            "cost_tiers": {"2x": {"net_annualized_return_pct": 10.0}},
        },
        "C04": {
            "gate_verdict": {"all_passed": False},
            "cost_tiers": {"2x": {"net_annualized_return_pct": 8.0}},
        },
    }
    assert derive_cp2_verdict(cands_none) == (
        "ARCHIVE_C_P2_NO_PASSING_CANDIDATE",
        None,
    )

    cands_both = {
        "C03": {
            "gate_verdict": {"all_passed": True},
            "cost_tiers": {"2x": {"net_annualized_return_pct": 8.5}},
        },
        "C04": {
            "gate_verdict": {"all_passed": True},
            "cost_tiers": {"2x": {"net_annualized_return_pct": 9.2}},
        },
    }
    assert derive_cp2_verdict(cands_both) == ("PASS_CANDIDATE_FOUND", "C04")
