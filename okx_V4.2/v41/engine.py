"""Offline V4.1 adapter: PIT gate -> existing pme.v1 planner/risk/simulator/ledger."""

from dataclasses import replace
from decimal import Decimal
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

from .data import Bar, BarBook, HOUR, OKX_IDS
from .pme.backtest import replay
from .pme.contracts import Direction, Product, StrategySignal, fingerprint, to_wire
from .pme.timeline import market_as_of, risk_as_of, signal_as_of

MAP = dict(zip(OKX_IDS, (Product.SPOT, Product.PERP), strict=True))
SLOW = 48


def known_rule(rules, product, valid_at, known_at):
    """Known versions only; a known, expired replacement cannot resurrect old rules."""
    versions = [
        r for r in rules if r.product == product and r.effective_at <= valid_at
        and r.available_at <= known_at
    ]
    if not versions:
        return None
    latest = max(versions, key=lambda r: (r.effective_at, r.available_at, r.rule_version))
    if latest.expires_at is not None and valid_at >= latest.expires_at:
        return None
    return latest


def _fixtures(scenario):
    bars = []
    for at in scenario.decision_times:
        end = at.replace(minute=0, second=0, microsecond=0)
        for native in OKX_IDS:
            # Only for bundled synthetic demonstrations, never for external prices.
            bars.append(Bar(
                inst_id=native, price_type="trade", calendar_id="UTC", open_at=end-HOUR,
                available_at=end+timedelta(seconds=2), revision_seq=1, is_final=True,
                availability_basis="observed", source_id="bundled-synthetic-fixture",
                open=Decimal(10000), high=Decimal(10000), low=Decimal(10000),
                close=Decimal(10000), volume=Decimal(1),
            ))
    return bars


def _ema_signal(history, at, end, markets, stop_fraction):
    import pandas as pd
    from strategies.trend_following import generate_signals

    frame = pd.DataFrame({"close": [b.close for b in history]})
    side = int(generate_signals(frame, fast=12, slow=SLOW).iloc[-1]["signal"])
    direction = Direction.LONG if side == 1 else Direction.FLAT
    spot, perp = (markets[p] for p in (Product.SPOT, Product.PERP))
    entry = direction is Direction.LONG
    return StrategySignal(
        signal_id=f"ema12-48-pit:{end.isoformat()}",
        strategy_version="okx-v41-ema12-48-windowed",
        direction=direction, purpose="directional", event_at=end, available_at=at,
        expires_at=end + HOUR,
        entry_price=spot.ask if entry else None,
        stop_price=spot.ask * (1-stop_fraction) if entry else None,
        perp_entry_price=perp.ask if entry else None,
        perp_stop_price=perp.ask * (1-stop_fraction) if entry else None,
    )


def _quote_usable(quote, at, max_age, allow_estimated):
    return (
        quote is not None and quote.quality == "verified" and quote.tradable
        and timedelta(0) <= at - quote.event_at <= max_age
        and quote.availability_source in ({"observed", "estimated"} if allow_estimated else {"observed"})
        and all(p is not None and p.is_finite() and p > 0
                for p in (quote.bid, quote.ask, quote.mark))
        and quote.bid <= quote.ask
    )


def _check_duplicates(scenario):
    ids = {}
    # No silent overwrite or arbitrary tie between different rule/quote payloads.
    rows = (
        ((r.product, r.rule_version), r) for r in scenario.instruments
    )
    for key, row in rows:
        if ids.setdefault(key, row) != row:
            raise ValueError(f"conflicting rule version: {key}")
    ties = {}
    for row in scenario.instruments:
        key = (row.product, row.effective_at, row.available_at)
        if ties.setdefault(key, row) != row:
            raise ValueError(f"ambiguous rule ordering: {key}")


def run_v41(scenario, bars, *, allow_estimated=False, synthetic=False,
            signal_source="supplied", stop_fraction=None, deadline_seconds=30):
    if scenario.config.venue.casefold() not in {"okx", "synthetic"}:
        raise ValueError("only OKX or a clearly labelled synthetic scenario is supported")
    if synthetic != (scenario.config.venue.casefold() == "synthetic"):
        raise ValueError("synthetic scenarios are restricted to labelled fixtures")
    if type(deadline_seconds) is not int or not 1 <= deadline_seconds < 3600:
        raise ValueError("deadline must be within 1–3599 seconds")
    if not 0 < scenario.config.execution_latency_ms:
        raise ValueError("execution latency must be strictly positive in V4.1")
    if scenario.config.max_market_age_seconds <= 0:
        raise ValueError("maximum quote age must be positive")
    if signal_source not in ("supplied", "ema"):
        raise ValueError("unsupported signal source")
    if signal_source == "ema" and not (stop_fraction is not None and 0 < stop_fraction < 1):
        raise ValueError("EMA requires an explicit stop fraction between 0 and 1")
    if len(set(scenario.decision_times)) != len(scenario.decision_times):
        raise ValueError("duplicate decision timestamps")
    hour_ends = {
        at.replace(minute=0, second=0, microsecond=0) for at in scenario.decision_times
    }
    if len(hour_ends) != len(scenario.decision_times):
        raise ValueError("at most one requested decision per UTC hour")
    _check_duplicates(scenario)
    book = BarBook(bars)
    admitted_windows, decisions, signals = [], [], []
    max_age = timedelta(seconds=scenario.config.max_market_age_seconds)
    # Non-verified/unknown quotes remain unavailable to the simulated matcher.
    available_markets = tuple(
        m for m in scenario.markets
        if m.availability_source in ({"observed", "estimated"} if allow_estimated else {"observed"})
        and m.event_at <= m.available_at
    )
    for at in sorted(scenario.decision_times):
        if at < scenario.initial_account.available_at:
            raise ValueError("decision precedes the initial account")
        end = at.replace(minute=0, second=0, microsecond=0)
        arrival = at + timedelta(milliseconds=scenario.config.execution_latency_ms)
        reasons, evidence, markets = [], [], {}
        if at > end + timedelta(seconds=deadline_seconds):
            reasons.append("DECISION_DEADLINE")
        risk = risk_as_of(scenario.risk_snapshots, at)
        if risk is None:
            reasons.append("RISK_UNAVAILABLE")
        # Require the latest completed hour for both legs; EMA uses only a contiguous
        # rolling 48-bar spot window, not a price-filled or globally filtered panel.
        for native, product in MAP.items():
            count = SLOW if signal_source == "ema" and product is Product.SPOT else 1
            history = book.window(native, end, at, count, allow_estimated=allow_estimated)
            if any(bar is None for bar in history):
                reasons.append(f"BAR_NOT_AVAILABLE:{native}")
            elif product is Product.SPOT:
                spot_history = history
            for bar in history:
                if bar is not None:
                    evidence.append({
                        "instrument": native, "open_at": bar.open_at,
                        "available_at": bar.available_at, "revision_seq": bar.revision_seq,
                        "basis": bar.availability_basis, "source": bar.source_id, "sha256": bar.digest,
                    })
            quote = market_as_of(available_markets, product, at)
            if not _quote_usable(quote, at, max_age, allow_estimated):
                reasons.append(f"QUOTE_NOT_ELIGIBLE:{native}")
            else:
                markets[product] = quote
            current_rule = known_rule(scenario.instruments, product, at, at)
            arrival_rule = known_rule(scenario.instruments, product, arrival, at)
            if current_rule is None or arrival_rule is None:
                reasons.append(f"RULE_UNKNOWN:{native}")
            elif current_rule != arrival_rule:
                # v1 sizes using the current rule; fail closed over a known transition.
                reasons.append(f"RULE_TRANSITION_BEFORE_ARRIVAL:{native}")
        latest_bar_at = max((e["available_at"] for e in evidence), default=at)
        signal = None
        if signal_source == "supplied":
            signal = signal_as_of(scenario.signals, at)
            if signal is None or not end <= signal.event_at <= at or signal.expires_at <= at:
                reasons.append("SIGNAL_UNAVAILABLE_OR_STALE")
            elif signal.available_at < latest_bar_at:
                reasons.append("SIGNAL_BEFORE_BAR_PUBLICATION")
        elif not reasons:
            signal = _ema_signal(spot_history, at, end, markets, stop_fraction)
        row = {
            "decision_at": at, "bar_end": end, "earliest_arrival": arrival,
            "status": "NO_NEW_DECISION" if reasons else "ADMITTED_TO_PME",
            "reasons": reasons, "bar_inputs": evidence,
            "market_snapshot_ids": {p.value: q.snapshot_id for p, q in markets.items()},
            "risk_snapshot_id": risk.snapshot_id if risk else None,
            "signal_id": signal.signal_id if signal else None,
        }
        row["input_digest"] = fingerprint(row)
        decisions.append(row)
        if not reasons:
            assert signal is not None
            admitted_windows.append(at)
            signals.append(signal)
    combined = replace(
        scenario, markets=available_markets, signals=tuple(signals),
        decision_times=tuple(admitted_windows),
    )
    result = replay(combined)
    adapter_hash = fingerprint({
        p.name: sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path(__file__).parent.glob("*.py"))
    })
    return {
        "version": "4.1", "mode": "offline", "execution": "simulated_only",
        "evidence": "synthetic" if synthetic else ("estimated_allowed" if allow_estimated else "observed_only"),
        "original_input_fingerprint": fingerprint(scenario), "adapter_fingerprint": adapter_hash,
        "requested_decisions": len(decisions), "admitted_to_pme": len(admitted_windows),
        "blocked_before_pme": len(decisions) - len(admitted_windows),
        "decisions": decisions, "pme_result": to_wire(result),
    }, combined, result
