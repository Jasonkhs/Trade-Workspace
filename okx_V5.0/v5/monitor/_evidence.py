"""监控专用的只读边界、明确字段清单与规范化算法。不会打开业务数据库连接。"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path

IDENTITY = ("environment", "account_id", "run_id", "input_fingerprint", "version")
MODULES = tuple(f"M{i:02}" for i in range(1, 9))
HEXADECIMAL = re.compile(r"[a-f0-9]{64}")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)")
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
SENSITIVE = re.compile(
    r"secret|password|passwd|passphrase|token|credential|api[-_ ]?key|private[-_ ]?key|"
    r"bearer\b|authorization|cookie|密钥|口令|密码|凭证|(?:https?|file)://|(?:[A-Za-z]:)?[\\/]{1,2}",
    re.I,
)


class MonitorError(ValueError):
    """校验点可展示，来自证据的路径、内容和敏感值不写入异常。"""


def require(condition, reason: str) -> None:
    if not condition:
        raise MonitorError(reason)


def parse_time(value: str) -> datetime:
    require(isinstance(value, str) and TIME.fullmatch(value), "time.invalid")
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise MonitorError("time.invalid") from None
    require(result.utcoffset() == timedelta(0), "time.offset")
    return result.astimezone(UTC)


def identifier(value) -> bool:
    return (
        isinstance(value, str)
        and bool(IDENTIFIER.fullmatch(value))
        and not SENSITIVE.search(value)
    )


def amount(value) -> Decimal:
    require(
        isinstance(value, str) and re.fullmatch(r"-?\d{1,30}(?:\.\d{1,30})?", value),
        "amount.invalid",
    )
    try:
        return Decimal(value)
    except InvalidOperation:
        raise MonitorError("amount.invalid") from None


def canonical(value) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise MonitorError("json.invalid") from None


def digest(value) -> str:
    return sha256(canonical(value)).hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        require(key not in result, "json.duplicate_key")
        result[key] = value
    return result


def decode(raw: bytes):
    def invalid(_):
        raise MonitorError("json.non_finite")

    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=invalid
        )
        canonical(value)
        return value
    except (RecursionError, UnicodeError, ValueError, TypeError):
        raise MonitorError("json.invalid") from None


def identity(row: dict) -> dict:
    require(
        isinstance(row, dict) and all(identifier(row.get(k)) for k in IDENTITY),
        "identity.missing",
    )
    require(HEXADECIMAL.fullmatch(row["input_fingerprint"]), "identity.fingerprint")
    return {k: row[k] for k in IDENTITY}


def path_guard(path: Path) -> None:
    require(
        not path.drive.startswith("\\\\") and ".." not in path.parts, "location.invalid"
    )
    require(
        not any(
            item.is_symlink() or item.is_junction() for item in (path, *path.parents)
        ),
        "location.link",
    )


def run_path(directory: Path) -> Path:
    path = Path(directory).absolute()
    path_guard(path)
    require(path.is_dir(), "directory.missing")
    return path


def read_bytes(path: Path) -> bytes:
    path_guard(path)
    require(path.is_file() and path.stat().st_nlink == 1, "file.missing_or_linked")
    return path.read_bytes()


# 只有业务对象和版本字段可以越过监控边界。任意调试字段、文件位置、请求头和源日志均不导出。
EXPORT_KEYS = frozenset(
    """
BTC BTC-USDT BTC-USDT-SWAP USDT account account_authorized account_changed account_id
account_tier acknowledgment_ms action actions active added allow_new allow_reduce amount approved
arrival_delay_ms as_of ask_price asset asset_budget at audit_ok available available_at
available_balance avg_fill_price bar_end base_asset basis bid_price bill bill_id binding_constraints
body bounds btc budget budgets by_bill by_fill by_instrument calculations calls cancel cancel_calls
cancel_opening cancel_pending cap cash cash_or_margin caution_fraction client_order_id clock_skew_ms
close close_time code code_commit collateral computed concentration concentration_limit confidence
config config_hash config_version constraints content_hash contract_multiplier contracts cost_attribution
covariance created_at current_notional cursor cutoff daily_budget data data_version day decision_at
decision_id delay demand depth differences direction drawdown duplicate effective_from
effective_sample_size effective_to engine entries entry_price environment equity equity_curve_ref es_alpha
estimation_window estimator event_count event_id event_time event_type events evidence exchange_sequence
execution execution_difference existing exit_signal expected_es expected_growth expected_return
expected_return_se expected_shortfall external external_fingerprint external_flow fault feature_set
feature_version features fee fee_amount fee_asset fee_rate fees field_available_at field_status fill_count
fill_id fill_time filled_quantity fills final_equity final_weight fingerprint forecast forecast_required
forecast_version forecast_volatility format fraction fractional_kelly_weight frequency_seconds frozen
full_kelly_weight fully_reconciled funding funding_bills funding_cashflow funding_differences funding_event
funding_interval_hours funding_rate funding_rate_estimated funding_time generated_at gross gross_limit
heartbeat_at heartbeat_ok held high holding_horizon horizon id idempotency_key incident_ids index_price
initial initial_equity input_fingerprint input_manifest_id input_snapshot_ids inputs instrument_id
instrument_ids instruments intent_ttl_seconds intents kind label last_account last_decision last_event_hash
last_outcome last_price last_reasons layers ledger ledger_entry_id leg leg_budget leverage leverage_setting
limits limits_snapshot liquidation liquidation_verified liquidity_role locks lookback_definition lot_max
lot_size low maintenance maintenance_margin maintenance_margin_rate maintenance_rate maker_rate manifest
margin_buffer margin_mode margin_tiers margin_used mark_price mark_price_at_settlement market market_type
marks max_book_age_seconds max_clock_skew_ms max_drawdown max_heartbeat_age_seconds max_leverage
max_market_age_seconds max_missing_ratio max_orders max_qty max_slippage_bps max_spread_bps
max_window_notional maximum_drawdown method metrics min_effective_samples min_notional min_qty
missing_ratio mode model multiplier needed net net_limit next_funding_time notional notional_cap occupied
occupied_total open_orders order order_id order_intent_id order_intent_ids order_notional_limit
order_risk_fraction order_value orders outcome paths peak_equity pending pending_risk per_instrument
permissions perp_entry phase plan pme_version portfolio portfolio_budget position_risk positions
previous_hash price price_band_bps price_limit producer proposed protected protection protection_enabled
protection_ok protection_required quality_status quantities quantity query query_calls quote_asset raw_ids
realized_pnl reasons received_at reconciled_at reconciliation_id reconciliation_status reduce_only
remaining reports requested required reserved result results return_definition review review_ttl_seconds
revision revision_seq risk risk_budget risk_decision_id risk_occupation risk_state risk_upper risk_version
rolling rolling_loss_limit round_count rounds rule_horizon run_id schedule_version schema_version send
send_at send_calls sent settlement_asset shrinkage_params side signal signal_strength single slippage
snapshot snapshot_id snapshots source source_data_version source_id source_versions spec spec_version
spot_entry spread start status stop_price strategy strategy_admitted strategy_version stress_per_btc
submission synthetic tail taker_rate target target_gap target_notional target_portfolio_id target_quantity
targets tick_size tier tiers time_in_force timeframe total total_return totals trade_plan trades_ref
transfers trigger_price trigger_source unfilled unit_loss universe_version unrealized_pnl update used
used_margin valid_until values venue_manifest_id version versions violations volatility worst_abs_net
worst_gross writer_ok source_sha256 assumptions universe timezone python random_seed scenario
local reason delta field identity incident_id reference approved_at before after cancel_phase
effective_protection latest duplicate_count stop_source settlement net_equity losses daily_loss rolling_loss
quantity_unit adjusted action_at historical received checkpoint_sha256 original_fingerprint as_known
as_revised version_id revision_price next_step sequence prior_hash last_at stop_at account_version
drop_ack empty_queries reject_order drop_cancel_ack include_quote trigger trigger_time execution_price
archive ema history bar_count data_sha256 source_hash price_path requested_quantity as_known_at
valid_from sample_start sample_end fast slow fast_period slow_period strategy_id strategy_signal_id
fee_asset fee_currency reference_price exposure limit limit_price amount_quote pending_quantity
triggered disabled canceled rejected skipped positions_verified incident source_version
input_hash margin_before shortfall maintenance_shortfall exit_cost abs_net deleveraging scaled
tail_required scenarios alpha probability loss required_ids unit halt_reduce_for recovery_fraction
venue_cursor state last_heartbeat_at reference_id ema_fast ema_slow slow_window fast_window
last_close close_prices feature_hash prices first_bar last_bar bar_ids signal_at
""".split()
)


def public(value):
    if isinstance(value, dict):
        return {k: public(v) for k, v in value.items() if k in EXPORT_KEYS}
    if isinstance(value, list):
        return [public(item) for item in value]
    if isinstance(value, str) and (
        len(value) > 512 or SENSITIVE.search(value) or any(ord(c) < 32 for c in value)
    ):
        return "[已过滤]"
    return value
