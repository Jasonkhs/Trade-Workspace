"""Pure synthetic pre-unseal tests for C-P4A cold start, PSR, veto gates, and .m1 round-trip."""

from __future__ import annotations

from compression import zstd
from decimal import Decimal
import math

from spot17.backtest import (
    BacktestConfig,
    build_dataset_from_arrays,
    run_backtest,
    verify_prefix_zero_diff,
)
from spot17.contract import HOUR_MS, MINUTE_MS
from spot17.outer_panel import (
    DAY_MS,
    M1_FORMAT,
    M1_MAGIC,
    OUTER_START_MS,
    UPSTREAM_FORM_PIN,
    _canonical_encoded,
    _dpapi_protect_for_tests,
    _packet_key,
    _sha256_bytes,
    unpack_outer_m1_bytes,
)
from spot17.run_cp4a import (
    compute_probabilistic_sharpe,
    derive_cp4a_verdict,
    evaluate_cp4a_gates,
)
from spot17.strategies import C05DualMomVol8DDThrottleWeekly


def _make_friday_outer_dataset(warmup_days: int = 100, eval_days: int = 90):
    """Build synthetic stitched inner-tail + outer starting on Friday 2025-11-21T00:00Z."""
    symbols = ("AAA-USDT", "BBB-USDT", "CCC-USDT", "DDD-USDT")
    n_days = warmup_days + eval_days
    total_hours = n_days * 24
    start_ms = OUTER_START_MS - warmup_days * DAY_MS
    n_sym = len(symbols)
    status = [["complete"] * total_hours for _ in range(n_sym)]
    open_dec: list[list[Decimal | None]] = [[None] * total_hours for _ in range(n_sym)]
    close_dec: list[list[Decimal | None]] = [[None] * total_hours for _ in range(n_sym)]
    vol_quote = [[1_000_000.0] * total_hours for _ in range(n_sym)]
    all_zero_vol = [[0] * total_hours for _ in range(n_sym)]
    has_anomaly = [[0] * total_hours for _ in range(n_sym)]
    slices: dict[tuple[int, int, int], tuple[Decimal, float, Decimal, float]] = {}

    drifts = (0.0020, 0.0015, 0.0010, 0.0005)
    for si in range(n_sym):
        px = 100.0
        for d in range(n_days):
            day_ts = start_ms + d * DAY_MS
            mult = math.exp(drifts[si] + 0.012 * math.sin((d + si * 3) * 0.3))
            day_open = px
            day_close = px * mult
            for hh in range(24):
                h = d * 24 + hh
                op = day_open + (day_close - day_open) * (hh / 24.0)
                cl = day_open + (day_close - day_open) * ((hh + 1) / 24.0)
                open_dec[si][h] = Decimal(f"{op:.6f}")
                close_dec[si][h] = Decimal(f"{cl:.6f}")
            for dmin in (0, 1, 5, 60):
                px_sl = Decimal(f"{day_open:.6f}")
                vq_sl = Decimal("50000.000000")
                slices[(si, day_ts, dmin)] = (px_sl, float(px_sl), vq_sl, float(vq_sl))
            px = day_close

    return build_dataset_from_arrays(
        symbols=symbols,
        start_ms=start_ms,
        total_hours=total_hours,
        status=status,
        open_dec=open_dec,
        close_dec=close_dec,
        vol_quote_flt=vol_quote,
        all_zero_vol=all_zero_vol,
        has_anomaly=has_anomaly,
        rebalance_slices=slices,
    )


def test_cp4a_friday_outer_cold_start_holds_cash_until_monday_and_charges_entry() -> (
    None
):
    ds = _make_friday_outer_dataset(warmup_days=100, eval_days=90)
    strategy = C05DualMomVol8DDThrottleWeekly()
    cfg = BacktestConfig(
        cost_one_way_bps=10,
        warmup_days=100,
        execution_causality_mode="strict_ex_ante",
        rebalance_weekday_utc=0,
    )
    res = run_backtest(ds, strategy, cfg)

    # First 3 days (Fri Nov 21, Sat Nov 22, Sun Nov 23) MUST hold 100% USDT cash (0 return, 0 turnover)
    assert res.daily_ts[0] == OUTER_START_MS
    for idx in (0, 1, 2):
        assert res.daily_gross_turnover[idx] == 0.0
        assert res.daily_returns[idx] == 0.0
        assert res.daily_equity_dec[idx] == Decimal("10000.00000000")

    # Day 3 is Monday 2025-11-24 -> first entry executes and charges cost & turnover!
    assert res.daily_gross_turnover[3] > 0.0
    assert res.total_cost_dec > Decimal("0")
    assert res.double_ledger_passed is True
    assert res.margin_touch_count == 0

    cutoff_ms = OUTER_START_MS + 45 * 24 * HOUR_MS
    pcheck = verify_prefix_zero_diff(ds, strategy, cfg, cutoff_ms, res)
    assert pcheck["passed"] is True
    assert pcheck["max_abs_equity_diff"] == "0"


def test_cp4a_psr_and_veto_gates_counterexamples() -> None:
    rets_pos = [0.002 + 0.001 * ((i % 3) - 1) for i in range(397)]
    psr = compute_probabilistic_sharpe(rets_pos, annual_hurdle_rate=0.0)
    assert psr["judgable"] is True
    assert psr["underpowered_lt_180d"] is False
    assert psr["psr"] > 0.99

    good = {
        "net_annualized_return_pct": 10.0,
        "total_return_pct": 10.9,
        "max_drawdown_hourly_pct": 9.5,
        "daily_avg_gross_turnover_pct": 1.8,
        "margin_touch_count": 0,
        "double_ledger_passed": True,
    }
    ok_p = {"passed": True}
    gv_ok = evaluate_cp4a_gates(
        metrics_1x=good,
        metrics_2x=good,
        cash4_total_return_pct=4.36,
        drop_top1_1x=good,
        drop_top1_2x=good,
        prefix_1x=ok_p,
        prefix_2x=ok_p,
    )
    assert derive_cp4a_verdict(gv_ok) == (
        "PASS_OUTER_C05_ELIGIBLE_FOR_TRACK_B_PAPER_ONLY",
        "C05",
    )

    # Boundary rejections: Drop-Top-1 = 4.00%, MDD = 15.01%, unresumed halt veto
    gv_drop = evaluate_cp4a_gates(
        metrics_1x=good,
        metrics_2x=good,
        cash4_total_return_pct=4.36,
        drop_top1_1x=good,
        drop_top1_2x={**good, "net_annualized_return_pct": 4.0},
        prefix_1x=ok_p,
        prefix_2x=ok_p,
    )
    assert derive_cp4a_verdict(gv_drop) == ("ARCHIVE_C_OUTER_FAIL", None)
    assert "drop_top1_2x_gt_4pct" in gv_drop["failed_gates"]

    gv_halt = evaluate_cp4a_gates(
        metrics_1x=good,
        metrics_2x=good,
        cash4_total_return_pct=4.36,
        drop_top1_1x=good,
        drop_top1_2x=good,
        prefix_1x=ok_p,
        prefix_2x=ok_p,
        unresumed_halt_veto_triggered=True,
        unresumed_halt_conservative_passed=False,
    )
    assert derive_cp4a_verdict(gv_halt) == ("ARCHIVE_C_OUTER_FAIL", None)
    assert "delisting_or_unresumed_halt_conservative_veto" in gv_halt["failed_gates"]


def test_outer_m1_dpapi_zstd_unpack_roundtrip() -> None:
    identity = {
        "zone": "outer",
        "kind": "trade",
        "instrument": "BTC-USDT",
        "start": OUTER_START_MS,
        "stop": OUTER_START_MS + 2 * MINUTE_MS,
    }
    rows = [
        [str(OUTER_START_MS), "100", "101", "99", "100.5", "2", "2", "200.5", "1"],
        [
            str(OUTER_START_MS + MINUTE_MS),
            "100.5",
            "102",
            "100",
            "101",
            "3",
            "3",
            "303",
            "1",
        ],
    ]
    rows_sha = _sha256_bytes(_canonical_encoded(rows))
    columns = [
        [1, 1],
        ["100", "100.5"],
        ["101", "102"],
        ["99", "100"],
        ["100.5", "101"],
        ["2", "3"],
        ["2", "3"],
        ["200.5", "303"],
        ["1", "1"],
    ]
    raw = _canonical_encoded(
        {"id": identity, "meta": {}, "rows_sha256": rows_sha, "columns": columns}
    )
    compressed = zstd.compress(raw, level=5)
    key = _packet_key(M1_FORMAT, identity)
    binding = _canonical_encoded([UPSTREAM_FORM_PIN, "outer", key])
    protected = _dpapi_protect_for_tests(compressed, binding)
    payload = M1_MAGIC + bytes.fromhex(_sha256_bytes(protected)) + protected

    unpacked_rows, unpacked_sha = unpack_outer_m1_bytes(payload, identity)
    assert unpacked_rows == rows
    assert unpacked_sha == rows_sha
