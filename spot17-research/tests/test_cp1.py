"""Pure synthetic unit & negative regression tests for C-P1 engine, metrics, and gates."""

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
from spot17.metrics import (
    compute_deflated_sharpe_ratio,
    compute_pnl_attribution_and_hhi,
    evaluate_f01_c_gates,
    metrics_from_result,
)
from spot17.strategies import C01DualMomVolTarget, C02RegimeInVolDDThrottle


def _make_synthetic_dataset(
    *,
    n_days: int = 160,
    jump_day: int | None = None,
    zero_vol_day: int | None = None,
    anomaly_day: int | None = None,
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

    drifts = (0.0025, 0.0015, 0.0008, -0.0005)
    for si in range(n_sym):
        px = 100.0
        for d in range(n_days):
            day_ts = INNER_START_MS + d * 86_400_000
            daily_mult = math.exp(drifts[si] + 0.015 * math.sin((d + si * 7) * 0.35))
            if jump_day is not None and d == jump_day and si == 0:
                daily_mult = 2.0  # Instantaneous +100% unwarned jump!
            day_open = px
            day_close = px * daily_mult
            for hh in range(24):
                h = d * 24 + hh
                frac0 = hh / 24.0
                frac1 = (hh + 1) / 24.0
                op = day_open + (day_close - day_open) * frac0
                cl = day_open + (day_close - day_open) * frac1
                op_d = Decimal(f"{op:.6f}")
                cl_d = Decimal(f"{cl:.6f}")
                open_dec[si][h] = op_d
                close_dec[si][h] = cl_d
                if zero_vol_day is not None and d == zero_vol_day and hh == 0:
                    all_zero_vol[si][h] = 1
                if anomaly_day is not None and d == anomaly_day and hh == 0:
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
    "strategy", [C01DualMomVolTarget(), C02RegimeInVolDDThrottle()]
)
def test_prefix_zero_diff_and_double_ledger_and_jump_zero_touch(strategy) -> None:
    ds = _make_synthetic_dataset(n_days=160, jump_day=120)
    cfg = BacktestConfig(cost_one_way_bps=10, delay_minutes=0, warmup_days=90)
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


def test_delay_60m_and_capacity_clipping_and_anomaly_skip() -> None:
    ds = _make_synthetic_dataset(n_days=150, zero_vol_day=105, anomaly_day=110)
    s = C01DualMomVolTarget()

    res_60 = run_backtest(
        ds, s, BacktestConfig(cost_one_way_bps=10, delay_minutes=60, warmup_days=90)
    )
    assert res_60.double_ledger_passed is True
    assert res_60.margin_touch_count == 0

    res_cap = run_backtest(
        ds,
        s,
        BacktestConfig(
            cost_one_way_bps=10, delay_minutes=0, capacity_pct=0.25, warmup_days=90
        ),
    )
    assert res_cap.capacity_clipped_trades > 0
    assert res_cap.min_cash_dec >= Decimal("0")

    res_anom = run_backtest(
        ds,
        s,
        BacktestConfig(
            cost_one_way_bps=10,
            skip_anomaly_hours=True,
            warmup_days=90,
            execution_causality_mode="legacy_cp1_hour_flag",
        ),
    )
    assert res_anom.anomaly_skipped_trades > 0


def test_dsr_exact_and_edge_cases() -> None:
    # Single series -> NOT judgable
    single = compute_deflated_sharpe_ratio({"C01": [0.001, -0.0005, 0.002, 0.001, 0.0]})
    assert single["judgable"] is False

    # Degenerate zero-variance series -> NOT judgable
    degen = compute_deflated_sharpe_ratio(
        {"C01": [0.0] * 10, "C02": [0.001, -0.001] * 5}
    )
    assert degen["judgable"] is False

    # Valid N=2 series: strong positive drift should have high DSR
    rets_good = [0.003 + 0.001 * ((i % 3) - 1) for i in range(400)]
    rets_weak = [0.0001 + 0.005 * ((i % 3) - 1) for i in range(400)]
    dsr = compute_deflated_sharpe_ratio({"C01": rets_good, "C02": rets_weak})
    assert dsr["judgable"] is True
    assert dsr["results"]["C01"]["dsr"] > 0.99
    assert dsr["results"]["C02"]["dsr"] < dsr["results"]["C01"]["dsr"]


def test_gate_evaluator_rejects_drop_top1_failure_and_mdd_breach() -> None:
    ds = _make_synthetic_dataset(n_days=140)
    res = run_backtest(ds, C01DualMomVolTarget(), BacktestConfig(cost_one_way_bps=10))
    m = metrics_from_result(res)
    attr = compute_pnl_attribution_and_hhi(res.symbol_pnl_dec)
    assert len(attr["top1_symbols"]) == 1

    good_m = {
        **m,
        "net_annualized_return_pct": 12.0,
        "max_drawdown_hourly_pct": 10.0,
        "daily_avg_gross_turnover_pct": 5.0,
        "margin_touch_count": 0,
        "double_ledger_passed": True,
    }
    bad_drop1 = {**good_m, "net_annualized_return_pct": 3.5}
    gv = evaluate_f01_c_gates(
        metrics_1x=good_m,
        metrics_2x=good_m,
        drop_top1_1x=bad_drop1,
        drop_top1_2x=bad_drop1,
        prefix_check={"passed": True},
        dsr_1x_entry={"judgable": True, "dsr": 0.99},
        dsr_2x_entry={"judgable": True, "dsr": 0.98},
    )
    assert gv["all_passed"] is False
    assert "drop_top1_1x_gt_4pct" in gv["failed_gates"]
    assert "drop_top1_2x_gt_4pct" in gv["failed_gates"]

    bad_mdd = {**good_m, "max_drawdown_hourly_pct": 15.01}
    gv2 = evaluate_f01_c_gates(
        metrics_1x=bad_mdd,
        metrics_2x=good_m,
        drop_top1_1x=good_m,
        drop_top1_2x=good_m,
        prefix_check={"passed": True},
        dsr_1x_entry={"judgable": True, "dsr": 0.99},
        dsr_2x_entry={"judgable": True, "dsr": 0.98},
    )
    assert gv2["all_passed"] is False
    assert "max_dd_1x_le_15pct" in gv2["failed_gates"]
