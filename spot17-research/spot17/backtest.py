"""Exact Decimal + float64 double-ledger unlevered spot backtest engine for C-P1."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, getcontext
from pathlib import Path
import sqlite3
from typing import Any

from .contract import (
    DEFAULT_PROJECT_ROOT,
    FROZEN_SPOT_IDS,
    GRID_HOURS,
    HOUR_MS,
    INNER_START_MS,
)
from .protocol import (
    DECIMAL_LEDGER_TOLERANCE,
    INITIAL_CAPITAL,
    REBALANCE_SLICES_REL,
    WARMUP_DAYS,
)
from .strategies import DailyHistoryView

getcontext().prec = 28

DEC_ZERO = Decimal("0")
DEC_ONE = Decimal("1")
DEC_BPS = Decimal("10000")
DAY_MS = 86_400_000


@dataclass(slots=True)
class PanelDataset:
    """In-memory hourly panel + optional 1m rebalance execution slices."""

    symbols: tuple[str, ...]
    start_ms: int
    total_hours: int
    # Per-symbol arrays of length total_hours
    status: tuple[tuple[str, ...], ...]
    open_dec: tuple[tuple[Decimal | None, ...], ...]
    close_dec: tuple[tuple[Decimal | None, ...], ...]
    open_flt: tuple[tuple[float | None, ...], ...]
    close_flt: tuple[tuple[float | None, ...], ...]
    vol_quote_flt: tuple[tuple[float, ...], ...]
    all_zero_vol: tuple[tuple[int, ...], ...]
    has_anomaly: tuple[tuple[int, ...], ...]
    # Daily causal history view
    daily_history: DailyHistoryView
    # Optional 1m rebalance slices: (sym_idx, day_ts, delay_min) -> (open_dec, open_flt, vol_quote_dec, vol_quote_flt)
    rebalance_slices: dict[tuple[int, int, int], tuple[Decimal, float, Decimal, float]]

    def truncate_hours(self, max_hours: int) -> PanelDataset:
        """Return a strict prefix dataset containing ONLY hours [0, max_hours)."""
        if max_hours <= 0 or max_hours > self.total_hours or max_hours % 24 != 0:
            raise ValueError(f"invalid prefix max_hours: {max_hours}")
        max_days = max_hours // 24
        max_ts = self.start_ms + max_hours * HOUR_MS
        truncated_slices = {
            k: v for k, v in self.rebalance_slices.items() if k[1] < max_ts
        }
        dh = DailyHistoryView(
            symbols=self.symbols,
            daily_closes=tuple(s[:max_days] for s in self.daily_history.daily_closes),
            complete_hours_before_day=tuple(
                c[: max_days + 1] for c in self.daily_history.complete_hours_before_day
            ),
            daily_quote_vol=tuple(
                q[:max_days] for q in self.daily_history.daily_quote_vol
            ),
        )
        return PanelDataset(
            symbols=self.symbols,
            start_ms=self.start_ms,
            total_hours=max_hours,
            status=tuple(s[:max_hours] for s in self.status),
            open_dec=tuple(s[:max_hours] for s in self.open_dec),
            close_dec=tuple(s[:max_hours] for s in self.close_dec),
            open_flt=tuple(s[:max_hours] for s in self.open_flt),
            close_flt=tuple(s[:max_hours] for s in self.close_flt),
            vol_quote_flt=tuple(s[:max_hours] for s in self.vol_quote_flt),
            all_zero_vol=tuple(s[:max_hours] for s in self.all_zero_vol),
            has_anomaly=tuple(s[:max_hours] for s in self.has_anomaly),
            daily_history=dh,
            rebalance_slices=truncated_slices,
        )


def build_dataset_from_arrays(
    *,
    symbols: tuple[str, ...],
    start_ms: int,
    total_hours: int,
    status: list[list[str]],
    open_dec: list[list[Decimal | None]],
    close_dec: list[list[Decimal | None]],
    vol_quote_flt: list[list[float]],
    all_zero_vol: list[list[int]],
    has_anomaly: list[list[int]],
    rebalance_slices: dict[tuple[int, int, int], tuple[Decimal, float, Decimal, float]],
) -> PanelDataset:
    """Construct PanelDataset and precompute strictly causal daily history arrays."""
    total_days = total_hours // 24
    n_sym = len(symbols)
    open_flt = tuple(
        tuple(float(v) if v is not None else None for v in row) for row in open_dec
    )
    close_flt = tuple(
        tuple(float(v) if v is not None else None for v in row) for row in close_dec
    )

    daily_closes: list[tuple[float | None, ...]] = []
    complete_before: list[tuple[int, ...]] = []
    daily_qvol: list[tuple[float, ...]] = []

    for i in range(n_sym):
        dc: list[float | None] = []
        dq: list[float] = []
        cb: list[int] = [0]
        cum_complete = 0
        for d in range(total_days):
            h0 = d * 24
            day_qv = 0.0
            for h in range(h0, h0 + 24):
                if status[i][h] == "complete":
                    cum_complete += 1
                day_qv += vol_quote_flt[i][h]
            cb.append(cum_complete)
            last_h = h0 + 23
            if status[i][last_h] == "complete" and close_flt[i][last_h] is not None:
                dc.append(close_flt[i][last_h])
            else:
                dc.append(None)
            dq.append(day_qv)
        daily_closes.append(tuple(dc))
        complete_before.append(tuple(cb))
        daily_qvol.append(tuple(dq))

    dh = DailyHistoryView(
        symbols=symbols,
        daily_closes=tuple(daily_closes),
        complete_hours_before_day=tuple(complete_before),
        daily_quote_vol=tuple(daily_qvol),
    )
    return PanelDataset(
        symbols=symbols,
        start_ms=start_ms,
        total_hours=total_hours,
        status=tuple(tuple(r) for r in status),
        open_dec=tuple(tuple(r) for r in open_dec),
        close_dec=tuple(tuple(r) for r in close_dec),
        open_flt=open_flt,
        close_flt=close_flt,
        vol_quote_flt=tuple(tuple(r) for r in vol_quote_flt),
        all_zero_vol=tuple(tuple(r) for r in all_zero_vol),
        has_anomaly=tuple(tuple(r) for r in has_anomaly),
        daily_history=dh,
        rebalance_slices=rebalance_slices,
    )


def load_panel_dataset(
    *,
    project_root: Path = DEFAULT_PROJECT_ROOT,
    load_slices: bool = True,
) -> PanelDataset:
    """Load read-only hourly_panel.sqlite3 and rebalance_minute_slices.sqlite3."""
    panel_path = project_root / "data" / "c_p0" / "hourly_panel.sqlite3"
    panel_uri = panel_path.resolve().as_uri() + "?mode=ro&immutable=1"

    symbols = FROZEN_SPOT_IDS
    sym_to_idx = {s: i for i, s in enumerate(symbols)}
    n_sym = len(symbols)

    status = [["unlisted"] * GRID_HOURS for _ in range(n_sym)]
    open_dec: list[list[Decimal | None]] = [[None] * GRID_HOURS for _ in range(n_sym)]
    close_dec: list[list[Decimal | None]] = [[None] * GRID_HOURS for _ in range(n_sym)]
    vol_quote_flt = [[0.0] * GRID_HOURS for _ in range(n_sym)]
    all_zero_vol = [[0] * GRID_HOURS for _ in range(n_sym)]
    has_anomaly = [[0] * GRID_HOURS for _ in range(n_sym)]

    conn = sqlite3.connect(panel_uri, uri=True)
    try:
        cur = conn.execute(
            "SELECT inst_id, hour_ts, status, open, close, vol_quote, "
            "all_zero_vol, has_anomaly FROM hourly_panel"
        )
        for (
            inst_id,
            hour_ts,
            st,
            op,
            cl,
            vq,
            azv,
            anom,
        ) in cur:
            si = sym_to_idx[inst_id]
            hi = (hour_ts - INNER_START_MS) // HOUR_MS
            status[si][hi] = st
            if op is not None:
                open_dec[si][hi] = Decimal(op)
            if cl is not None:
                close_dec[si][hi] = Decimal(cl)
            if vq is not None:
                vol_quote_flt[si][hi] = float(vq)
            all_zero_vol[si][hi] = int(azv)
            has_anomaly[si][hi] = int(anom)
    finally:
        conn.close()

    slices: dict[tuple[int, int, int], tuple[Decimal, float, Decimal, float]] = {}
    if load_slices:
        slice_path = project_root / REBALANCE_SLICES_REL
        slice_uri = slice_path.resolve().as_uri() + "?mode=ro&immutable=1"
        sconn = sqlite3.connect(slice_uri, uri=True)
        try:
            scur = sconn.execute(
                "SELECT inst_id, day_ts, delay_min, open, vol_quote "
                "FROM rebalance_slices"
            )
            for inst_id, day_ts, delay_min, op, vq in scur:
                si = sym_to_idx[inst_id]
                op_d = Decimal(op)
                vq_d = Decimal(vq)
                slices[(si, int(day_ts), int(delay_min))] = (
                    op_d,
                    float(op_d),
                    vq_d,
                    float(vq_d),
                )
        finally:
            sconn.close()

    return build_dataset_from_arrays(
        symbols=symbols,
        start_ms=INNER_START_MS,
        total_hours=GRID_HOURS,
        status=status,
        open_dec=open_dec,
        close_dec=close_dec,
        vol_quote_flt=vol_quote_flt,
        all_zero_vol=all_zero_vol,
        has_anomaly=has_anomaly,
        rebalance_slices=slices,
    )


@dataclass(frozen=True, slots=True)
class BacktestConfig:
    cost_one_way_bps: int = 10
    delay_minutes: int = 0
    capacity_pct: float | None = None  # % of 1m vol_quote at execution minute
    skip_anomaly_hours: bool = False
    excluded_symbols: frozenset[str] = frozenset()
    warmup_days: int = WARMUP_DAYS
    initial_capital: Decimal = INITIAL_CAPITAL
    run_float_shadow: bool = True
    # "strict_ex_ante": NEVER reads ex-post full-hour attributes of h_exec (C-P2 default).
    # "legacy_cp1_hour_flag": reproduces archived C-P1 evidence bit-for-bit.
    execution_causality_mode: str = "strict_ex_ante"
    # None = daily rebalance at 00:00 UTC; 0..6 = weekly rebalance on that UTC weekday (0=Monday).
    rebalance_weekday_utc: int | None = None


@dataclass(slots=True)
class BacktestResult:
    strategy_id: str
    strategy_name: str
    config: BacktestConfig
    eval_start_day: int
    eval_end_day: int
    # Exact Decimal end-of-hour equity for every hour in [eval_start_hour, total_hours)
    hourly_equity_dec: list[Decimal]
    hourly_ts: list[int]
    # Exact Decimal end-of-day equity for every day in [eval_start_day, total_days)
    daily_ts: list[int]
    daily_equity_dec: list[Decimal]
    daily_returns: list[float]
    # Daily gross turnover (two-sided traded notional / execution equity) and one-way
    daily_gross_turnover: list[float]
    daily_one_way_turnover: list[float]
    # Exact per-symbol net PnL attribution (telescopes to final_equity - initial_capital)
    symbol_pnl_dec: dict[str, Decimal]
    total_cost_dec: Decimal
    trade_count: int
    capacity_clipped_trades: int
    untradeable_skipped_trades: int
    anomaly_skipped_trades: int
    max_gross_weight_observed: float
    min_cash_dec: Decimal
    margin_touch_count: int
    # Double-ledger reconciliation max relative error
    double_ledger_max_rel_err: float
    double_ledger_passed: bool


def _exec_price_and_vol(
    dataset: PanelDataset,
    sym_idx: int,
    hour_idx: int,
    day_ts: int,
    delay_minutes: int,
) -> tuple[Decimal | None, float | None, Decimal | None, float | None]:
    """Return (open_dec, open_flt, vol_quote_dec, vol_quote_flt) at rebalance execution."""
    if delay_minutes == 0:
        sl = dataset.rebalance_slices.get((sym_idx, day_ts, 0))
        if sl is not None:
            return sl[0], sl[1], sl[2], sl[3]
        op_d = dataset.open_dec[sym_idx][hour_idx]
        op_f = dataset.open_flt[sym_idx][hour_idx]
        return op_d, op_f, None, None
    sl = dataset.rebalance_slices.get((sym_idx, day_ts, delay_minutes))
    if sl is not None:
        return sl[0], sl[1], sl[2], sl[3]
    if delay_minutes == 60 and hour_idx + 1 < dataset.total_hours:
        op_d = dataset.open_dec[sym_idx][hour_idx + 1]
        op_f = dataset.open_flt[sym_idx][hour_idx + 1]
        return op_d, op_f, None, None
    return None, None, None, None


def run_backtest(
    dataset: PanelDataset,
    strategy: Any,
    config: BacktestConfig,
) -> BacktestResult:
    """Execute unlevered spot backtest with exact Decimal + float64 double ledger."""
    n_sym = len(dataset.symbols)
    total_days = dataset.total_hours // 24
    start_day = config.warmup_days
    if start_day >= total_days:
        raise ValueError(f"warmup_days={start_day} >= total_days={total_days}")

    allowed_mask = tuple(s not in config.excluded_symbols for s in dataset.symbols)
    cost_rate_d = Decimal(config.cost_one_way_bps) / DEC_BPS
    cost_rate_f = config.cost_one_way_bps / 10_000.0
    cap_frac_d = (
        Decimal(str(config.capacity_pct)) / Decimal("100")
        if config.capacity_pct is not None
        else None
    )
    cap_frac_f = (
        config.capacity_pct / 100.0 if config.capacity_pct is not None else None
    )
    deadband = float(getattr(strategy, "rebalance_deadband", 0.0))

    # Exact Decimal state
    cash_d = config.initial_capital
    qty_d = [DEC_ZERO] * n_sym
    sym_pnl_d = [DEC_ZERO] * n_sym
    total_cost_d = DEC_ZERO
    min_cash_d = cash_d

    # Independent float64 shadow ledger state
    cash_f = float(config.initial_capital)
    qty_f = [0.0] * n_sym

    last_close_d: list[Decimal | None] = [None] * n_sym
    last_close_f: list[float | None] = [None] * n_sym

    # Seed last_close at end of warmup (hour = start_day * 24 - 1)
    seed_h = start_day * 24 - 1
    for i in range(n_sym):
        for h in range(seed_h, -1, -1):
            if dataset.close_dec[i][h] is not None:
                last_close_d[i] = dataset.close_dec[i][h]
                last_close_f[i] = dataset.close_flt[i][h]
                break

    hourly_equity_dec: list[Decimal] = []
    hourly_ts: list[int] = []
    daily_ts: list[int] = []
    daily_equity_dec: list[Decimal] = []
    daily_returns: list[float] = []
    daily_gross_turnover: list[float] = []
    daily_one_way_turnover: list[float] = []

    peak_eq_f = float(config.initial_capital)
    prev_day_eq_f = float(config.initial_capital)
    max_gross_weight = 0.0
    max_rel_err = 0.0
    trade_count = 0
    capacity_clipped = 0
    untradeable_skipped = 0
    anomaly_skipped = 0
    margin_touch_count = 0

    if config.rebalance_weekday_utc is not None and not (
        0 <= config.rebalance_weekday_utc <= 6
    ):
        raise ValueError(
            f"invalid rebalance_weekday_utc: {config.rebalance_weekday_utc}"
        )

    for d in range(start_day, total_days):
        h0 = d * 24
        day_ts = dataset.start_ms + d * DAY_MS

        # Pure integer UTC weekday: 1970-01-01 was Thursday (3) -> 0=Mon..6=Sun
        utc_weekday = ((day_ts // DAY_MS) + 3) % 7
        is_rebalance_day = (
            config.rebalance_weekday_utc is None
            or utc_weekday == config.rebalance_weekday_utc
        )

        # Causal drawdown strictly up to end of previous hour (t - 1)
        prev_eq_f = cash_f
        for i in range(n_sym):
            if qty_f[i] > 0.0 and last_close_f[i] is not None:
                prev_eq_f += qty_f[i] * last_close_f[i]
        if prev_eq_f > peak_eq_f:
            peak_eq_f = prev_eq_f
        curr_dd = (peak_eq_f - prev_eq_f) / peak_eq_f if peak_eq_f > 0.0 else 0.0

        if not is_rebalance_day:
            daily_gross_turnover.append(0.0)
            daily_one_way_turnover.append(0.0)
            for h in range(h0, h0 + 24):
                eq_d = cash_d
                eq_f = cash_f
                for i in range(n_sym):
                    cl_d = dataset.close_dec[i][h]
                    cl_f = dataset.close_flt[i][h]
                    if cl_d is not None and cl_f is not None:
                        if qty_d[i] > DEC_ZERO and last_close_d[i] is not None:
                            sym_pnl_d[i] += qty_d[i] * (cl_d - last_close_d[i])
                        last_close_d[i] = cl_d
                        last_close_f[i] = cl_f
                    if qty_d[i] > DEC_ZERO:
                        px_d = last_close_d[i]
                        px_f = last_close_f[i]
                        assert px_d is not None and px_f is not None
                        eq_d += qty_d[i] * px_d
                        eq_f += qty_f[i] * px_f
                hourly_equity_dec.append(eq_d)
                hourly_ts.append(dataset.start_ms + h * HOUR_MS)
                if config.run_float_shadow:
                    eq_d_f = float(eq_d)
                    rel_err = abs(eq_d_f - eq_f) / max(1.0, abs(eq_d_f))
                    if rel_err > max_rel_err:
                        max_rel_err = rel_err
            end_day_eq_d = hourly_equity_dec[-1]
            end_day_eq_f = float(end_day_eq_d)
            daily_ts.append(day_ts)
            daily_equity_dec.append(end_day_eq_d)
            daily_returns.append(
                (end_day_eq_f / prev_day_eq_f - 1.0) if prev_day_eq_f > 0.0 else 0.0
            )
            prev_day_eq_f = end_day_eq_f
            continue

        h_exec = h0 + 1 if config.delay_minutes == 60 else h0

        # Strictly causal signal computed at 00:00 UTC using ONLY days < d
        raw_targets = strategy.target_weights(
            d,
            dataset.daily_history,
            allowed_mask=allowed_mask,
            current_drawdown=curr_dd,
        )
        target_w = [0.0] * n_sym
        for i, sym in enumerate(dataset.symbols):
            w = float(raw_targets.get(sym, 0.0))
            if w < 0.0:
                raise ValueError(f"negative target weight forbidden (unlevered): {w}")
            target_w[i] = w
        if sum(target_w) > 1.0 + 1e-12:
            raise ValueError(f"leveraged target weights forbidden: {sum(target_w)}")

        # If 60m delay, mark hour h0 [00:00Z, 01:00Z) with prior positions BEFORE executing at 01:00Z
        if h_exec > h0:
            eq_d = cash_d
            eq_f = cash_f
            for i in range(n_sym):
                cl_d = dataset.close_dec[i][h0]
                cl_f = dataset.close_flt[i][h0]
                if cl_d is not None and cl_f is not None:
                    if qty_d[i] > DEC_ZERO and last_close_d[i] is not None:
                        sym_pnl_d[i] += qty_d[i] * (cl_d - last_close_d[i])
                    last_close_d[i] = cl_d
                    last_close_f[i] = cl_f
                if qty_d[i] > DEC_ZERO:
                    px_d = last_close_d[i]
                    px_f = last_close_f[i]
                    assert px_d is not None and px_f is not None
                    eq_d += qty_d[i] * px_d
                    eq_f += qty_f[i] * px_f
            hourly_equity_dec.append(eq_d)
            hourly_ts.append(dataset.start_ms + h0 * HOUR_MS)
            if config.run_float_shadow:
                eq_d_f = float(eq_d)
                rel_err = abs(eq_d_f - eq_f) / max(1.0, abs(eq_d_f))
                if rel_err > max_rel_err:
                    max_rel_err = rel_err

        # Execution prices & tradeability at rebalance execution hour h_exec
        exec_p_d: list[Decimal | None] = [None] * n_sym
        exec_p_f: list[float | None] = [None] * n_sym
        exec_vq_d: list[Decimal | None] = [None] * n_sym
        exec_vq_f: list[float | None] = [None] * n_sym
        tradeable = [False] * n_sym

        if config.execution_causality_mode not in {
            "strict_ex_ante",
            "legacy_cp1_hour_flag",
        }:
            raise ValueError(
                f"invalid execution_causality_mode: {config.execution_causality_mode}"
            )

        for i in range(n_sym):
            op_d, op_f, vq_d, vq_f = _exec_price_and_vol(
                dataset, i, h0, day_ts, config.delay_minutes
            )
            exec_p_d[i] = op_d
            exec_p_f[i] = op_f
            exec_vq_d[i] = vq_d
            exec_vq_f[i] = vq_f

            if config.execution_causality_mode == "strict_ex_ante":
                # Strictly ex-ante tradeability: ONLY reads prior closed bar (h_exec - 1)
                # and execution-minute opening price; NEVER reads ex-post full-hour
                # status, all_zero_vol, or has_anomaly of h_exec.
                h_prev = h_exec - 1
                is_ok = (
                    allowed_mask[i]
                    and h_prev >= 0
                    and dataset.status[i][h_prev] == "complete"
                    and dataset.all_zero_vol[i][h_prev] == 0
                    and op_d is not None
                    and op_d > DEC_ZERO
                )
                if (
                    is_ok
                    and config.skip_anomaly_hours
                    and dataset.has_anomaly[i][h_prev] == 1
                ):
                    is_ok = False
                    if qty_d[i] > DEC_ZERO or target_w[i] > 0.0:
                        anomaly_skipped += 1
                elif not is_ok and (qty_d[i] > DEC_ZERO or target_w[i] > 0.0):
                    untradeable_skipped += 1
            else:
                is_ok = (
                    allowed_mask[i]
                    and dataset.status[i][h_exec] == "complete"
                    and dataset.all_zero_vol[i][h_exec] == 0
                    and op_d is not None
                    and op_d > DEC_ZERO
                )
                if (
                    is_ok
                    and config.skip_anomaly_hours
                    and dataset.has_anomaly[i][h_exec] == 1
                ):
                    is_ok = False
                    if qty_d[i] > DEC_ZERO or target_w[i] > 0.0:
                        anomaly_skipped += 1
                elif not is_ok and (qty_d[i] > DEC_ZERO or target_w[i] > 0.0):
                    untradeable_skipped += 1
            tradeable[i] = is_ok

        # Pre-rebalance mark-to-market at execution price (or last close if untradeable)
        mtm_p_d: list[Decimal] = [DEC_ZERO] * n_sym
        mtm_p_f: list[float] = [0.0] * n_sym
        eq_exec_d = cash_d
        eq_exec_f = cash_f
        for i in range(n_sym):
            if qty_d[i] > DEC_ZERO:
                px_d = (
                    exec_p_d[i]
                    if (tradeable[i] and exec_p_d[i] is not None)
                    else last_close_d[i]
                )
                px_f = (
                    exec_p_f[i]
                    if (tradeable[i] and exec_p_f[i] is not None)
                    else last_close_f[i]
                )
                assert px_d is not None and px_f is not None
                mtm_p_d[i] = px_d
                mtm_p_f[i] = px_f
                if last_close_d[i] is not None:
                    sym_pnl_d[i] += qty_d[i] * (px_d - last_close_d[i])
                eq_exec_d += qty_d[i] * px_d
                eq_exec_f += qty_f[i] * px_f
            elif tradeable[i] and exec_p_d[i] is not None and exec_p_f[i] is not None:
                mtm_p_d[i] = exec_p_d[i]
                mtm_p_f[i] = exec_p_f[i]

        # Decide desired sell/buy notionals with deadband
        sell_orders: list[tuple[int, Decimal, float, bool]] = []
        buy_orders: list[tuple[int, Decimal, float]] = []

        for i in range(n_sym):
            if not tradeable[i]:
                continue
            px_d = mtm_p_d[i]
            px_f = mtm_p_f[i]
            curr_val_d = qty_d[i] * px_d
            curr_val_f = qty_f[i] * px_f
            curr_w = float(curr_val_d / eq_exec_d) if eq_exec_d > DEC_ZERO else 0.0
            tw = target_w[i]

            if tw > 0.0 and abs(tw - curr_w) < deadband:
                continue
            if tw == 0.0 and qty_d[i] == DEC_ZERO:
                continue

            tw_d = Decimal(str(tw))
            target_val_d = tw_d * eq_exec_d
            target_val_f = tw * eq_exec_f
            diff_d = target_val_d - curr_val_d
            diff_f = target_val_f - curr_val_f

            if diff_d < DEC_ZERO:
                sell_notional_d = -diff_d
                sell_notional_f = -diff_f
                is_full_exit = tw == 0.0
                if cap_frac_d is not None and cap_frac_f is not None:
                    vq_d = exec_vq_d[i]
                    vq_f = exec_vq_f[i]
                    max_cap_d = vq_d * cap_frac_d if vq_d is not None else DEC_ZERO
                    max_cap_f = vq_f * cap_frac_f if vq_f is not None else 0.0
                    if sell_notional_d > max_cap_d:
                        sell_notional_d = max_cap_d
                        sell_notional_f = max_cap_f
                        is_full_exit = False
                        capacity_clipped += 1
                if sell_notional_d > DEC_ZERO:
                    sell_orders.append(
                        (i, sell_notional_d, sell_notional_f, is_full_exit)
                    )
            elif diff_d > DEC_ZERO:
                buy_notional_d = diff_d
                buy_notional_f = diff_f
                if cap_frac_d is not None and cap_frac_f is not None:
                    vq_d = exec_vq_d[i]
                    vq_f = exec_vq_f[i]
                    max_cap_d = vq_d * cap_frac_d if vq_d is not None else DEC_ZERO
                    max_cap_f = vq_f * cap_frac_f if vq_f is not None else 0.0
                    if buy_notional_d > max_cap_d:
                        buy_notional_d = max_cap_d
                        buy_notional_f = max_cap_f
                        capacity_clipped += 1
                if buy_notional_d > DEC_ZERO:
                    buy_orders.append((i, buy_notional_d, buy_notional_f))

        day_traded_notional_d = DEC_ZERO

        # Phase 1: Execute SELLS first (frees cash)
        for i, sell_notional_d, sell_notional_f, is_full_exit in sell_orders:
            px_d = mtm_p_d[i]
            px_f = mtm_p_f[i]
            if is_full_exit:
                dq_d = qty_d[i]
                dq_f = qty_f[i]
                notional_d = dq_d * px_d
                notional_f = dq_f * px_f
            else:
                dq_d = min(qty_d[i], sell_notional_d / px_d)
                dq_f = min(qty_f[i], sell_notional_f / px_f)
                notional_d = dq_d * px_d
                notional_f = dq_f * px_f
            cost_d = notional_d * cost_rate_d
            cost_f = notional_f * cost_rate_f
            qty_d[i] -= dq_d
            qty_f[i] -= dq_f
            cash_d += notional_d - cost_d
            cash_f += notional_f - cost_f
            sym_pnl_d[i] -= cost_d
            total_cost_d += cost_d
            day_traded_notional_d += notional_d
            trade_count += 1

        # Phase 2: Execute BUYS within strictly available cash (zero borrowing!)
        if buy_orders and cash_d > DEC_ZERO:
            total_req_d = sum(b[1] for b in buy_orders) * (DEC_ONE + cost_rate_d)
            total_req_f = sum(b[2] for b in buy_orders) * (1.0 + cost_rate_f)
            scale_d = DEC_ONE
            scale_f = 1.0
            if total_req_d > cash_d:
                scale_d = cash_d / total_req_d
            if total_req_f > cash_f and total_req_f > 0.0:
                scale_f = max(0.0, cash_f / total_req_f)

            for i, buy_notional_d, buy_notional_f in buy_orders:
                px_d = mtm_p_d[i]
                px_f = mtm_p_f[i]
                n_d = buy_notional_d * scale_d
                n_f = buy_notional_f * scale_f
                cost_d = n_d * cost_rate_d
                cost_f = n_f * cost_rate_f
                outflow_d = n_d + cost_d
                if outflow_d > cash_d:
                    # Guard exact last-ulp Decimal rounding so cash >= 0 strictly
                    n_d = cash_d / (DEC_ONE + cost_rate_d)
                    cost_d = cash_d - n_d
                    outflow_d = cash_d
                outflow_f = n_f + cost_f
                if outflow_f > cash_f:
                    n_f = max(0.0, cash_f / (1.0 + cost_rate_f))
                    cost_f = max(0.0, cash_f - n_f)
                    outflow_f = n_f + cost_f
                dq_d = n_d / px_d
                dq_f = n_f / px_f
                qty_d[i] += dq_d
                qty_f[i] += dq_f
                cash_d -= outflow_d
                cash_f -= outflow_f
                sym_pnl_d[i] -= cost_d
                total_cost_d += cost_d
                day_traded_notional_d += n_d
                trade_count += 1

        # Hard unlevered invariants after rebalance
        if cash_d < DEC_ZERO:
            margin_touch_count += 1
            raise AssertionError(f"negative cash violation: {cash_d}")
        if cash_d < min_cash_d:
            min_cash_d = cash_d

        gross_val_d = DEC_ZERO
        for i in range(n_sym):
            if qty_d[i] < DEC_ZERO:
                margin_touch_count += 1
                raise AssertionError(f"short position violation: {dataset.symbols[i]}")
            if qty_d[i] > DEC_ZERO:
                gross_val_d += qty_d[i] * mtm_p_d[i]
        post_eq_d = cash_d + gross_val_d
        if post_eq_d > DEC_ZERO:
            gw = float(gross_val_d / post_eq_d)
            if gw > max_gross_weight:
                max_gross_weight = gw
            if gw > 1.0 + 1e-9:
                margin_touch_count += 1
                raise AssertionError(f"leverage violation: gross_weight={gw}")

        gross_to = (
            float(day_traded_notional_d / eq_exec_d) if eq_exec_d > DEC_ZERO else 0.0
        )
        daily_gross_turnover.append(gross_to)
        daily_one_way_turnover.append(0.5 * gross_to)

        # Mark-to-market across remaining hours [h_exec, h0 + 24) of day d
        for h in range(h_exec, h0 + 24):
            eq_d = cash_d
            eq_f = cash_f
            for i in range(n_sym):
                cl_d = dataset.close_dec[i][h]
                cl_f = dataset.close_flt[i][h]
                if cl_d is not None and cl_f is not None:
                    if qty_d[i] > DEC_ZERO:
                        ref_d = mtm_p_d[i] if h == h_exec else last_close_d[i]
                        assert ref_d is not None
                        sym_pnl_d[i] += qty_d[i] * (cl_d - ref_d)
                    last_close_d[i] = cl_d
                    last_close_f[i] = cl_f
                if qty_d[i] > DEC_ZERO:
                    px_d = last_close_d[i]
                    px_f = last_close_f[i]
                    assert px_d is not None and px_f is not None
                    eq_d += qty_d[i] * px_d
                    eq_f += qty_f[i] * px_f

            hourly_equity_dec.append(eq_d)
            hourly_ts.append(dataset.start_ms + h * HOUR_MS)

            if config.run_float_shadow:
                eq_d_f = float(eq_d)
                denom = max(1.0, abs(eq_d_f))
                rel_err = abs(eq_d_f - eq_f) / denom
                if rel_err > max_rel_err:
                    max_rel_err = rel_err

        end_day_eq_d = hourly_equity_dec[-1]
        end_day_eq_f = float(end_day_eq_d)
        daily_ts.append(day_ts)
        daily_equity_dec.append(end_day_eq_d)
        daily_returns.append(
            (end_day_eq_f / prev_day_eq_f - 1.0) if prev_day_eq_f > 0.0 else 0.0
        )
        prev_day_eq_f = end_day_eq_f

    # Verify exact telescoping PnL attribution identity
    final_pnl = daily_equity_dec[-1] - config.initial_capital
    attr_sum = sum(sym_pnl_d, DEC_ZERO)
    if abs(final_pnl - attr_sum) > Decimal("1e-6"):
        raise AssertionError(
            f"PnL attribution mismatch: final={final_pnl}, sum={attr_sum}"
        )

    return BacktestResult(
        strategy_id=strategy.strategy_id,
        strategy_name=strategy.name,
        config=config,
        eval_start_day=start_day,
        eval_end_day=total_days,
        hourly_equity_dec=hourly_equity_dec,
        hourly_ts=hourly_ts,
        daily_ts=daily_ts,
        daily_equity_dec=daily_equity_dec,
        daily_returns=daily_returns,
        daily_gross_turnover=daily_gross_turnover,
        daily_one_way_turnover=daily_one_way_turnover,
        symbol_pnl_dec={dataset.symbols[i]: sym_pnl_d[i] for i in range(n_sym)},
        total_cost_dec=total_cost_d,
        trade_count=trade_count,
        capacity_clipped_trades=capacity_clipped,
        untradeable_skipped_trades=untradeable_skipped,
        anomaly_skipped_trades=anomaly_skipped,
        max_gross_weight_observed=max_gross_weight,
        min_cash_dec=min_cash_d,
        margin_touch_count=margin_touch_count,
        double_ledger_max_rel_err=max_rel_err,
        double_ledger_passed=(max_rel_err <= DECIMAL_LEDGER_TOLERANCE),
    )


def verify_prefix_zero_diff(
    full_dataset: PanelDataset,
    strategy: Any,
    config: BacktestConfig,
    cutoff_ms: int,
    full_result: BacktestResult,
) -> dict[str, Any]:
    """Run exact same strategy on prefix [0, cutoff_ms) and assert BIT-FOR-BIT zero diff."""
    prefix_hours = (cutoff_ms - full_dataset.start_ms) // HOUR_MS
    prefix_ds = full_dataset.truncate_hours(prefix_hours)
    prefix_res = run_backtest(prefix_ds, strategy, config)

    n_prefix_eval_hours = len(prefix_res.hourly_equity_dec)
    if n_prefix_eval_hours <= 0:
        raise ValueError("prefix evaluation window is empty")

    max_abs_diff = DEC_ZERO
    mismatch_count = 0
    for idx in range(n_prefix_eval_hours):
        if prefix_res.hourly_ts[idx] != full_result.hourly_ts[idx]:
            raise AssertionError("prefix timestamp alignment mismatch")
        diff = abs(
            prefix_res.hourly_equity_dec[idx] - full_result.hourly_equity_dec[idx]
        )
        if diff != DEC_ZERO:
            mismatch_count += 1
            if diff > max_abs_diff:
                max_abs_diff = diff

    return {
        "cutoff_ms": cutoff_ms,
        "checked_hours": n_prefix_eval_hours,
        "checked_days": len(prefix_res.daily_equity_dec),
        "mismatch_hours": mismatch_count,
        "max_abs_equity_diff": str(max_abs_diff),
        "passed": (mismatch_count == 0 and max_abs_diff == DEC_ZERO),
    }
