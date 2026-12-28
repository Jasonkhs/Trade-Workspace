"""Pure causal signal and target-weight generators for C01, C02, and benchmarks."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Protocol


@dataclass(frozen=True, slots=True)
class DailyHistoryView:
    """Strictly causal daily close history available at rebalance day d (days 0..d-1)."""

    symbols: tuple[str, ...]
    # daily_closes[i][k] is float close of hour (24*k + 23), or None if not complete
    daily_closes: tuple[tuple[float | None, ...], ...]
    # complete_hours_before_day[i][d] is count of complete hours strictly before day d 00:00Z
    complete_hours_before_day: tuple[tuple[int, ...], ...]
    # daily_quote_vol[i][k] is 24h sum of vol_quote on day k (float)
    daily_quote_vol: tuple[tuple[float, ...], ...]


class StrategyModel(Protocol):
    strategy_id: str
    name: str

    def target_weights(
        self,
        day_idx: int,
        history: DailyHistoryView,
        *,
        allowed_mask: tuple[bool, ...],
        current_drawdown: float,
    ) -> dict[str, float]: ...


def _sample_std(values: list[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    var = sum((x - mean) ** 2 for x in values) / (n - 1)
    return math.sqrt(max(0.0, var))


def _annualized_log_vol(closes: list[float], floor: float) -> float:
    if len(closes) < 3:
        return floor
    log_rets: list[float] = []
    for a, b in zip(closes[:-1], closes[1:]):
        if a <= 0.0 or b <= 0.0:
            return floor
        log_rets.append(math.log(b / a))
    vol = _sample_std(log_rets) * math.sqrt(365.0)
    return max(floor, vol)


def _basket_annualized_vol(
    weights: dict[int, float],
    daily_closes: tuple[tuple[float | None, ...], ...],
    day_idx: int,
    lookback_days: int,
    floor: float,
) -> float:
    """Realized annualized volatility of fixed-weight basket over strictly prior days."""
    if not weights or day_idx < lookback_days + 1:
        return floor
    port_rets: list[float] = []
    start_k = day_idx - lookback_days
    for k in range(start_k, day_idx):
        r_p = 0.0
        for sym_i, w in weights.items():
            p0 = daily_closes[sym_i][k - 1]
            p1 = daily_closes[sym_i][k]
            if p0 is None or p1 is None or p0 <= 0.0:
                return floor
            r_p += w * (p1 / p0 - 1.0)
        port_rets.append(r_p)
    vol = _sample_std(port_rets) * math.sqrt(365.0)
    return max(floor, vol)


def _eligible_symbols(
    day_idx: int,
    history: DailyHistoryView,
    *,
    allowed_mask: tuple[bool, ...],
    min_complete_hours: int,
    required_daily_closes: int,
) -> list[int]:
    """Return indices of point-in-time eligible symbols strictly using days < day_idx."""
    if day_idx < required_daily_closes:
        return []
    eligible: list[int] = []
    start_k = day_idx - required_daily_closes
    vol_start = max(0, day_idx - 30)
    for i in range(len(history.symbols)):
        if not allowed_mask[i]:
            continue
        if history.complete_hours_before_day[i][day_idx] < min_complete_hours:
            continue
        series = history.daily_closes[i]
        ok = True
        for k in range(start_k, day_idx):
            p = series[k]
            if p is None or p <= 0.0:
                ok = False
                break
        if not ok:
            continue
        qv_sum = sum(history.daily_quote_vol[i][vol_start:day_idx])
        if qv_sum <= 0.0:
            continue
        eligible.append(i)
    return eligible


def _apply_caps_and_scale(
    raw_weights: dict[int, float],
    scale: float,
    max_single: float,
    max_gross: float,
) -> dict[int, float]:
    """Scale weights with single-asset cap and gross cap <= 1.0 (unlevered)."""
    capped: dict[int, float] = {}
    for idx, w in raw_weights.items():
        val = min(max_single, max(0.0, w * scale))
        if val > 0.0:
            capped[idx] = val
    gross = sum(capped.values())
    if gross > max_gross and gross > 0.0:
        ratio = max_gross / gross
        capped = {idx: val * ratio for idx, val in capped.items()}
    return capped


class C01DualMomVolTarget:
    """C01: Cross-sectional & time-series dual-momentum spot rotation with 10% vol target."""

    strategy_id = "C01"
    name = "DUAL_MOM_VOL_TARGET"
    rebalance_deadband = 0.02

    warmup_days = 90
    mom_short_days = 30
    mom_long_days = 90
    vol_lookback_days = 30
    vol_floor_annual = 0.10
    basket_vol_floor_annual = 0.05
    top_k = 5
    target_vol_annual = 0.10
    max_single_weight = 0.25
    max_gross_weight = 1.0

    def target_weights(
        self,
        day_idx: int,
        history: DailyHistoryView,
        *,
        allowed_mask: tuple[bool, ...],
        current_drawdown: float,
    ) -> dict[str, float]:
        del current_drawdown  # C01 does not use drawdown throttle
        # Needs closes at day_idx - 1 and day_idx - 91 -> 91 daily closes strictly < day_idx
        eligible = _eligible_symbols(
            day_idx,
            history,
            allowed_mask=allowed_mask,
            min_complete_hours=self.warmup_days * 24,
            required_daily_closes=self.mom_long_days + 1,
        )
        if not eligible:
            return {}

        scored: list[tuple[float, int, float]] = []
        for idx in eligible:
            series = history.daily_closes[idx]
            p_now = series[day_idx - 1]
            p_30 = series[day_idx - 1 - self.mom_short_days]
            p_90 = series[day_idx - 1 - self.mom_long_days]
            assert p_now is not None and p_30 is not None and p_90 is not None
            r30 = p_now / p_30 - 1.0
            r90 = p_now / p_90 - 1.0
            if r30 <= 0.0 or r90 <= 0.0:
                continue
            vol_window = [
                float(series[k])
                for k in range(day_idx - 1 - self.vol_lookback_days, day_idx)
            ]
            sig30 = _annualized_log_vol(vol_window, self.vol_floor_annual)
            score = (0.5 * r30 + 0.5 * r90) / sig30
            scored.append((score, idx, sig30))

        if not scored:
            return {}

        # Deterministic tie-break by symbol index
        scored.sort(key=lambda item: (-item[0], item[1]))
        chosen = scored[: self.top_k]

        inv_vols = {idx: 1.0 / sig for _, idx, sig in chosen}
        inv_sum = sum(inv_vols.values())
        raw_w = {idx: val / inv_sum for idx, val in inv_vols.items()}

        basket_vol = _basket_annualized_vol(
            raw_w,
            history.daily_closes,
            day_idx,
            self.vol_lookback_days,
            self.basket_vol_floor_annual,
        )
        lam = min(1.0, self.target_vol_annual / basket_vol)
        final_idx_w = _apply_caps_and_scale(
            raw_w,
            scale=lam,
            max_single=self.max_single_weight,
            max_gross=self.max_gross_weight,
        )
        return {history.symbols[idx]: w for idx, w in final_idx_w.items()}


class C02RegimeInVolDDThrottle:
    """C02: Market-breadth SMA60 regime inverse-vol basket with causal drawdown throttle."""

    strategy_id = "C02"
    name = "REGIME_INVOL_DD_THROTTLE"
    rebalance_deadband = 0.02

    warmup_days = 90
    sma_days = 60
    vol_lookback_days = 60
    vol_floor_annual = 0.10
    basket_vol_floor_annual = 0.05
    breadth_threshold = 0.35
    target_vol_annual = 0.10
    max_single_weight = 0.15
    max_gross_weight = 1.0
    dd_throttle_start = 0.06
    dd_throttle_full = 0.12
    dd_throttle_min_scale = 0.25

    def target_weights(
        self,
        day_idx: int,
        history: DailyHistoryView,
        *,
        allowed_mask: tuple[bool, ...],
        current_drawdown: float,
    ) -> dict[str, float]:
        # Same point-in-time 90d warmup + 91 daily closes eligibility rule as C01
        eligible = _eligible_symbols(
            day_idx,
            history,
            allowed_mask=allowed_mask,
            min_complete_hours=self.warmup_days * 24,
            required_daily_closes=self.warmup_days + 1,
        )
        if not eligible:
            return {}

        active_vols: dict[int, float] = {}
        for idx in eligible:
            series = history.daily_closes[idx]
            p_now = series[day_idx - 1]
            assert p_now is not None
            sma_window = [
                float(series[k]) for k in range(day_idx - self.sma_days, day_idx)
            ]
            sma60 = sum(sma_window) / self.sma_days
            if p_now > sma60:
                vol_window = [
                    float(series[k])
                    for k in range(day_idx - 1 - self.vol_lookback_days, day_idx)
                ]
                sig60 = _annualized_log_vol(vol_window, self.vol_floor_annual)
                active_vols[idx] = sig60

        breadth = len(active_vols) / len(eligible)
        if breadth < self.breadth_threshold or not active_vols:
            return {}

        inv_vols = {idx: 1.0 / sig for idx, sig in active_vols.items()}
        inv_sum = sum(inv_vols.values())
        raw_w = {idx: val / inv_sum for idx, val in inv_vols.items()}

        basket_vol = _basket_annualized_vol(
            raw_w,
            history.daily_closes,
            day_idx,
            self.vol_lookback_days,
            self.basket_vol_floor_annual,
        )
        lam_vol = min(1.0, self.target_vol_annual / basket_vol)

        # Causal drawdown throttle strictly using realized drawdown up to t-1
        dd = max(0.0, current_drawdown)
        if dd <= self.dd_throttle_start:
            lam_dd = 1.0
        elif dd >= self.dd_throttle_full:
            lam_dd = self.dd_throttle_min_scale
        else:
            frac = (self.dd_throttle_full - dd) / (
                self.dd_throttle_full - self.dd_throttle_start
            )
            lam_dd = self.dd_throttle_min_scale + frac * (
                1.0 - self.dd_throttle_min_scale
            )

        final_idx_w = _apply_caps_and_scale(
            raw_w,
            scale=lam_vol * lam_dd,
            max_single=self.max_single_weight,
            max_gross=self.max_gross_weight,
        )
        return {history.symbols[idx]: w for idx, w in final_idx_w.items()}


class BenchmarkEqualWeight17:
    """Benchmark: daily rebalanced equal-weight across all point-in-time eligible spots."""

    strategy_id = "BM_EW17"
    name = "INVESTABLE_17SPOT_EQUAL_WEIGHT"
    rebalance_deadband = 0.0

    def target_weights(
        self,
        day_idx: int,
        history: DailyHistoryView,
        *,
        allowed_mask: tuple[bool, ...],
        current_drawdown: float,
    ) -> dict[str, float]:
        del current_drawdown
        eligible = _eligible_symbols(
            day_idx,
            history,
            allowed_mask=allowed_mask,
            min_complete_hours=90 * 24,
            required_daily_closes=91,
        )
        if not eligible:
            return {}
        w = 1.0 / len(eligible)
        return {history.symbols[idx]: w for idx in eligible}


class BenchmarkBtcBuyAndHold:
    """Benchmark: 100% BTC-USDT spot buy-and-hold from eval start."""

    strategy_id = "BM_BTC_BH"
    name = "BTC_SPOT_BUY_AND_HOLD"
    rebalance_deadband = 0.999999  # Buy once on day 90, never rebalance again

    def target_weights(
        self,
        day_idx: int,
        history: DailyHistoryView,
        *,
        allowed_mask: tuple[bool, ...],
        current_drawdown: float,
    ) -> dict[str, float]:
        del day_idx, current_drawdown
        if "BTC-USDT" not in history.symbols:
            return {}
        idx = history.symbols.index("BTC-USDT")
        if not allowed_mask[idx]:
            return {}
        return {"BTC-USDT": 1.0}


def _causal_dd_scale(
    current_drawdown: float,
    *,
    start: float = 0.06,
    full: float = 0.12,
    min_scale: float = 0.25,
) -> float:
    """Linearly throttle portfolio risk budget between drawdown start and full levels."""
    dd = max(0.0, current_drawdown)
    if dd <= start:
        return 1.0
    if dd >= full:
        return min_scale
    frac = (full - dd) / (full - start)
    return min_scale + frac * (1.0 - min_scale)


class C03DualMomVol8DDThrottle:
    """C03: Dual-momentum top-5 with conservative 8% vol target + causal DD throttle."""

    strategy_id = "C03"
    name = "DUAL_MOM_VOL8_DD_THROTTLE"
    rebalance_deadband = 0.02

    warmup_days = 90
    mom_short_days = 30
    mom_long_days = 90
    vol_lookback_days = 30
    vol_floor_annual = 0.10
    basket_vol_floor_annual = 0.05
    top_k = 5
    target_vol_annual = 0.08
    max_single_weight = 0.25
    max_gross_weight = 1.0
    dd_throttle_start = 0.06
    dd_throttle_full = 0.12
    dd_throttle_min_scale = 0.25

    def target_weights(
        self,
        day_idx: int,
        history: DailyHistoryView,
        *,
        allowed_mask: tuple[bool, ...],
        current_drawdown: float,
    ) -> dict[str, float]:
        eligible = _eligible_symbols(
            day_idx,
            history,
            allowed_mask=allowed_mask,
            min_complete_hours=self.warmup_days * 24,
            required_daily_closes=self.mom_long_days + 1,
        )
        if not eligible:
            return {}

        scored: list[tuple[float, int, float]] = []
        for idx in eligible:
            series = history.daily_closes[idx]
            p_now = series[day_idx - 1]
            p_30 = series[day_idx - 1 - self.mom_short_days]
            p_90 = series[day_idx - 1 - self.mom_long_days]
            assert p_now is not None and p_30 is not None and p_90 is not None
            r30 = p_now / p_30 - 1.0
            r90 = p_now / p_90 - 1.0
            if r30 <= 0.0 or r90 <= 0.0:
                continue
            vol_window = [
                float(series[k])
                for k in range(day_idx - 1 - self.vol_lookback_days, day_idx)
            ]
            sig30 = _annualized_log_vol(vol_window, self.vol_floor_annual)
            score = (0.5 * r30 + 0.5 * r90) / sig30
            scored.append((score, idx, sig30))

        if not scored:
            return {}

        scored.sort(key=lambda item: (-item[0], item[1]))
        chosen = scored[: self.top_k]

        inv_vols = {idx: 1.0 / sig for _, idx, sig in chosen}
        inv_sum = sum(inv_vols.values())
        raw_w = {idx: val / inv_sum for idx, val in inv_vols.items()}

        basket_vol = _basket_annualized_vol(
            raw_w,
            history.daily_closes,
            day_idx,
            self.vol_lookback_days,
            self.basket_vol_floor_annual,
        )
        lam_vol = min(1.0, self.target_vol_annual / basket_vol)
        lam_dd = _causal_dd_scale(
            current_drawdown,
            start=self.dd_throttle_start,
            full=self.dd_throttle_full,
            min_scale=self.dd_throttle_min_scale,
        )
        final_idx_w = _apply_caps_and_scale(
            raw_w,
            scale=lam_vol * lam_dd,
            max_single=self.max_single_weight,
            max_gross=self.max_gross_weight,
        )
        return {history.symbols[idx]: w for idx, w in final_idx_w.items()}


class C04DualMomBreadthDDThrottle:
    """C04: Diversified dual-momentum top-6 with 30d breadth guard + 9% vol target + causal DD throttle."""

    strategy_id = "C04"
    name = "DUAL_MOM_BREADTH_DD_THROTTLE"
    rebalance_deadband = 0.02

    warmup_days = 90
    mom_short_days = 30
    mom_long_days = 90
    vol_lookback_days = 30
    vol_floor_annual = 0.10
    basket_vol_floor_annual = 0.05
    breadth_30d_threshold = 0.25
    top_k = 6
    target_vol_annual = 0.09
    max_single_weight = 0.20
    max_gross_weight = 1.0
    dd_throttle_start = 0.06
    dd_throttle_full = 0.12
    dd_throttle_min_scale = 0.25

    def target_weights(
        self,
        day_idx: int,
        history: DailyHistoryView,
        *,
        allowed_mask: tuple[bool, ...],
        current_drawdown: float,
    ) -> dict[str, float]:
        eligible = _eligible_symbols(
            day_idx,
            history,
            allowed_mask=allowed_mask,
            min_complete_hours=self.warmup_days * 24,
            required_daily_closes=self.mom_long_days + 1,
        )
        if not eligible:
            return {}

        pos_30d = 0
        scored: list[tuple[float, int, float]] = []
        for idx in eligible:
            series = history.daily_closes[idx]
            p_now = series[day_idx - 1]
            p_30 = series[day_idx - 1 - self.mom_short_days]
            p_90 = series[day_idx - 1 - self.mom_long_days]
            assert p_now is not None and p_30 is not None and p_90 is not None
            r30 = p_now / p_30 - 1.0
            r90 = p_now / p_90 - 1.0
            if r30 > 0.0:
                pos_30d += 1
            if r30 <= 0.0 or r90 <= 0.0:
                continue
            vol_window = [
                float(series[k])
                for k in range(day_idx - 1 - self.vol_lookback_days, day_idx)
            ]
            sig30 = _annualized_log_vol(vol_window, self.vol_floor_annual)
            score = (0.5 * r30 + 0.5 * r90) / sig30
            scored.append((score, idx, sig30))

        breadth_30d = pos_30d / len(eligible)
        if breadth_30d < self.breadth_30d_threshold or not scored:
            return {}

        scored.sort(key=lambda item: (-item[0], item[1]))
        chosen = scored[: self.top_k]

        inv_vols = {idx: 1.0 / sig for _, idx, sig in chosen}
        inv_sum = sum(inv_vols.values())
        raw_w = {idx: val / inv_sum for idx, val in inv_vols.items()}

        basket_vol = _basket_annualized_vol(
            raw_w,
            history.daily_closes,
            day_idx,
            self.vol_lookback_days,
            self.basket_vol_floor_annual,
        )
        lam_vol = min(1.0, self.target_vol_annual / basket_vol)
        lam_dd = _causal_dd_scale(
            current_drawdown,
            start=self.dd_throttle_start,
            full=self.dd_throttle_full,
            min_scale=self.dd_throttle_min_scale,
        )
        final_idx_w = _apply_caps_and_scale(
            raw_w,
            scale=lam_vol * lam_dd,
            max_single=self.max_single_weight,
            max_gross=self.max_gross_weight,
        )
        return {history.symbols[idx]: w for idx, w in final_idx_w.items()}


class C05DualMomVol8DDThrottleWeekly(C03DualMomVol8DDThrottle):
    """C05: Exact C03 dual-momentum + 8% vol target + causal DD throttle on weekly Monday UTC cadence."""

    strategy_id = "C05"
    name = "DUAL_MOM_VOL8_DD_THROTTLE_WEEKLY"


PREREGISTERED_STRATEGIES: tuple[C01DualMomVolTarget | C02RegimeInVolDDThrottle, ...] = (
    C01DualMomVolTarget(),
    C02RegimeInVolDDThrottle(),
)

CP2_PREREGISTERED_STRATEGIES: tuple[
    C03DualMomVol8DDThrottle | C04DualMomBreadthDDThrottle, ...
] = (
    C03DualMomVol8DDThrottle(),
    C04DualMomBreadthDDThrottle(),
)

CP3_PREREGISTERED_STRATEGIES: tuple[C05DualMomVol8DDThrottleWeekly, ...] = (
    C05DualMomVol8DDThrottleWeekly(),
)
