"""Configuration loading and validation for the paper-trading harness.

Reads the existing YAML templates (research tree first, repository root as a
fallback for settings/exchange) using PyYAML when installed, otherwise a small
strict YAML-subset loader sufficient for the project's config files. It never
reads .env or any credential file.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from .yaml_subset import _load_yaml_text

try:
    import yaml as _yaml  # type: ignore
except Exception:  # pragma: no cover - exercised on environments without PyYAML
    _yaml = None

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
REFACTOR_CONFIG = REPOSITORY_ROOT / "config"
ROOT_CONFIG = REFACTOR_CONFIG / "paper"


# ---------------------------------------------------------------------------
# Minimal YAML-subset loader (fallback when PyYAML is unavailable)
# ---------------------------------------------------------------------------


def _read_yaml(path):
    text = path.read_text(encoding="utf-8")
    if _yaml is not None:
        loaded = _yaml.safe_load(text)
        return loaded or {}
    return _load_yaml_text(text) or {}


def load_config(config_dir=None):
    """Load the four config files into a merged dict keyed by section."""
    primary = Path(config_dir) if config_dir else REFACTOR_CONFIG

    def load(filename, fallback_dir=None):
        path = primary / filename
        if path.exists():
            return _read_yaml(path)
        if fallback_dir is not None:
            alt = fallback_dir / filename
            if alt.exists():
                return _read_yaml(alt)
        return {}

    return {
        "settings": load("settings.yaml", ROOT_CONFIG),
        "exchange": load("exchange.yaml", ROOT_CONFIG),
        "risk": load("risk.yaml"),
        "monitoring": load("monitoring.yaml"),
    }


# ---------------------------------------------------------------------------
# Runtime configuration
# ---------------------------------------------------------------------------

def _get(mapping, dotted, default=None):
    node = mapping or {}
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def _as_float(value, name, default=None):
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be numeric, got {value!r}") from None


def _as_int(value, name, default=None):
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer, got {value!r}") from None


def _as_bool(value, name, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def parse_bar_interval(bar):
    """Return the bar interval in milliseconds, e.g. '1H' -> 3_600_000."""
    match = re.fullmatch(r"([1-9][0-9]*)\s*(m|H|D)", str(bar).strip())
    if not match:
        raise ValueError(f"unsupported bar interval: {bar!r}")
    amount = int(match.group(1))
    unit_ms = {"m": 60_000, "H": 3_600_000, "D": 86_400_000}[match.group(2)]
    return amount * unit_ms


VALID_MODES = {"paper", "demo", "live"}


@dataclass
class RuntimeConfig:
    mode: str = "paper"
    instruments: list = field(default_factory=list)
    instrument: str = "BTC-USDT-SWAP"
    bar_interval_ms: int = 3_600_000
    strategy: str = "ema"
    initial_equity: float = 10_000.0
    fee_rate: float = 0.0005
    slippage: float = 0.0002
    funding_rate: float = 0.0
    risk_pct: float = 0.0025
    max_instrument_pct: float = 0.15
    max_portfolio_gross_pct: float = 0.60
    max_daily_loss_pct: float = 0.03
    max_consecutive_losses: int = 3
    leverage_cap: float = 2.0
    stop_distance_pct: float = 0.02
    min_expected_net_return: float = 0.0
    market_stale_after_seconds: float = 120.0
    margin_mode: str = "isolated"
    position_mode: str = "net"
    live_trading_enabled: bool = False
    allow_live_orders: bool = False
    max_history: int = 1500
    alpha_horizon_bars: int = 6
    ic_lookback_bars: int = 720
    min_ic_observations: int = 120
    max_factor_weight: float = 0.25
    long_threshold: float = 0.35
    short_threshold: float = -0.35
    ema_fast: int = 12
    ema_slow: int = 48


def build_runtime(config, overrides=None):
    """Validate the merged config plus CLI overrides into a RuntimeConfig."""
    overrides = dict(overrides or {})
    settings = config.get("settings", {})
    exchange = config.get("exchange", {}).get("exchange", {})
    risk = config.get("risk", {}).get("risk", {})
    monitoring = config.get("monitoring", {}).get("monitoring", {})
    account = settings.get("account", {})
    universe = settings.get("universe", {})
    strategy = settings.get("strategy", {})

    mode = str(overrides.get("mode", "paper")).lower()
    if mode not in VALID_MODES:
        raise ValueError(f"invalid mode: {mode!r}")
    live_trading_enabled = _as_bool(
        overrides.get("live_trading_enabled", _get(account, "live_trading_enabled", False)),
        "live_trading_enabled", False,
    )
    allow_live_orders = _as_bool(
        overrides.get("allow_live_orders", _get(exchange, "allow_live_orders", False)),
        "allow_live_orders", False,
    )

    # Phase 1 is fail-closed: any live signal is refused outright.
    if mode == "live" or live_trading_enabled or allow_live_orders:
        raise ValueError(
            "live trading is not supported in phase 1; only paper/demo "
            "(network-free) mode is safe. Refusing to start."
        )

    instruments = _get(universe, "instruments", []) or []
    if isinstance(instruments, str):
        instruments = [instruments]
    instruments = [str(item) for item in instruments]

    bar = _get(universe, "bar", "1H")
    bar_interval_ms = parse_bar_interval(bar)

    def pick(key, field_default, cast, configured=None):
        return cast(overrides.get(key, configured), key, field_default)

    runtime = RuntimeConfig(
        mode=mode,
        instruments=instruments,
        instrument=str(overrides.get("instrument") or (instruments[0] if instruments else "BTC-USDT-SWAP")),
        bar_interval_ms=bar_interval_ms,
        strategy=str(overrides.get("strategy") or _get(strategy, "name", "ema")).lower(),
        initial_equity=pick(
            "initial_equity", 10_000.0, _as_float,
            _get(account, "demo_initial_equity", 10_000.0),
        ),
        fee_rate=pick("fee_rate", 0.0005, _as_float),
        slippage=pick("slippage", 0.0002, _as_float),
        funding_rate=_as_float(_get(settings, "account.funding_rate", 0.0), "funding_rate", 0.0),
        risk_pct=_as_float(
            overrides.get("risk_pct", _get(risk, "max_risk_per_trade_pct", 0.0025)),
            "risk_pct", 0.0025,
        ),
        max_instrument_pct=_as_float(
            _get(risk, "max_instrument_notional_equity_pct", 0.15), "max_instrument_pct", 0.15,
        ),
        max_portfolio_gross_pct=_as_float(
            _get(risk, "max_portfolio_gross_notional_equity_pct", 0.60), "max_portfolio_gross_pct", 0.60,
        ),
        max_daily_loss_pct=_as_float(
            _get(risk, "max_daily_loss_equity_pct", 0.03), "max_daily_loss_pct", 0.03,
        ),
        max_consecutive_losses=_as_int(
            _get(risk, "max_consecutive_losses", 3), "max_consecutive_losses", 3,
        ),
        leverage_cap=_as_float(
            overrides.get("leverage_cap", _get(risk, "default_leverage_cap", 2.0)),
            "leverage_cap", 2.0,
        ),
        stop_distance_pct=pick("stop_distance_pct", 0.02, _as_float),
        min_expected_net_return=pick(
            "min_expected_net_return", 0.0, _as_float,
            _get(strategy, "min_expected_net_return", 0.0),
        ),
        market_stale_after_seconds=_as_float(
            _get(monitoring, "market_stale_after_seconds", 120.0), "market_stale_after_seconds", 120.0,
        ),
        margin_mode=str(_get(exchange, "margin_mode", "isolated")),
        position_mode=str(_get(exchange, "position_mode", "net")),
        live_trading_enabled=live_trading_enabled,
        allow_live_orders=allow_live_orders,
        max_history=_as_int(overrides.get("max_history", 1500), "max_history", 1500),
        alpha_horizon_bars=_as_int(
            _get(strategy, "alpha_horizon_bars", 6), "alpha_horizon_bars", 6,
        ),
        ic_lookback_bars=_as_int(
            _get(strategy, "ic_lookback_bars", 720), "ic_lookback_bars", 720,
        ),
        min_ic_observations=_as_int(
            _get(strategy, "min_ic_observations", 120), "min_ic_observations", 120,
        ),
        max_factor_weight=_as_float(
            _get(strategy, "max_factor_weight", 0.25), "max_factor_weight", 0.25,
        ),
        long_threshold=_as_float(
            _get(strategy, "long_threshold", 0.35), "long_threshold", 0.35,
        ),
        short_threshold=_as_float(
            _get(strategy, "short_threshold", -0.35), "short_threshold", -0.35,
        ),
        ema_fast=_as_int(overrides.get("ema_fast", _get(strategy, "ema_fast", 12)), "ema_fast", 12),
        ema_slow=_as_int(overrides.get("ema_slow", _get(strategy, "ema_slow", 48)), "ema_slow", 48),
    )

    if runtime.strategy not in {"ema", "factor"}:
        raise ValueError(f"unsupported strategy: {runtime.strategy!r}")
    import math
    bounded = {
        "risk_pct": (runtime.risk_pct, 0, 1),
        "max_instrument_pct": (runtime.max_instrument_pct, 0, 1),
        "max_portfolio_gross_pct": (runtime.max_portfolio_gross_pct, 0, 1),
        "max_daily_loss_pct": (runtime.max_daily_loss_pct, 0, 1),
        "stop_distance_pct": (runtime.stop_distance_pct, 0, 1),
    }
    for name, (value, lower, upper) in bounded.items():
        if not math.isfinite(value) or value <= lower or value > upper:
            raise ValueError(f"{name} must be finite and in ({lower}, {upper}]")
    if not math.isfinite(runtime.leverage_cap) or not 1 <= runtime.leverage_cap <= 50:
        raise ValueError("leverage_cap must be finite and in [1, 50]")
    if (not math.isfinite(runtime.fee_rate) or runtime.fee_rate < 0
            or not math.isfinite(runtime.slippage) or runtime.slippage < 0):
        raise ValueError("fee_rate and slippage must be finite and non-negative")
    if runtime.ema_fast < 1 or runtime.ema_slow <= runtime.ema_fast:
        raise ValueError("require 1 <= ema_fast < ema_slow")
    return runtime
