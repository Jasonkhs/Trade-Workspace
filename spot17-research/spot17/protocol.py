"""Signed F01-C protocol definitions and validation for C-P1."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from .contract import DEFAULT_PROJECT_ROOT, HOUR_MS, INNER_END_MS, INNER_START_MS

F01_C_PROTOCOL_REL = "protocol/F01-C.json"
F01_C_V2_PROTOCOL_REL = "protocol/F01-C-v2.json"
F01_C_V3_PROTOCOL_REL = "protocol/F01-C-v3.json"
TRIALS_LEDGER_REL = "registry/spot17/trials.jsonl"
TRIALS_V2_LEDGER_REL = "registry/spot17/trials_v2.jsonl"
TRIALS_V3_LEDGER_REL = "registry/spot17/trials_v3.jsonl"
REBALANCE_SLICES_REL = "data/c_p1/rebalance_minute_slices.sqlite3"

WARMUP_DAYS = 90
WARMUP_HOURS = WARMUP_DAYS * 24  # 2,160
EVAL_START_MS = INNER_START_MS + WARMUP_HOURS * HOUR_MS  # 2022-04-01T00:00:00.000Z
EVAL_END_MS = INNER_END_MS  # 2025-11-21T00:00:00.000Z
EVAL_DAYS = 1_330
EVAL_HOURS = EVAL_DAYS * 24  # 31,920

PREFIX_CUTOFF_MS = 1704067200000  # 2024-01-01T00:00:00.000Z

INITIAL_CAPITAL = Decimal("10000.00000000")
DECIMAL_LEDGER_TOLERANCE = 1e-8
MAX_M_C_BUDGET = 2
MAX_M_C_V2_BUDGET = 4
MAX_M_C_V3_BUDGET = 5

COST_TIERS_ONE_WAY_BPS: dict[str, int] = {
    "1x": 10,
    "2x": 20,
    "3x": 30,
}

DELAY_MINUTES: tuple[int, ...] = (0, 1, 5, 60)
CAPACITY_PCTS: tuple[float, ...] = (1.0, 0.25)
DROP_TOP_KS: tuple[int, ...] = (1, 3, 5)


@dataclass(frozen=True, slots=True)
class FoldSpec:
    fold_id: str
    start_ms: int
    end_ms: int
    start_utc: str
    end_utc: str
    embargo_hours: int
    days: int


WALK_FORWARD_FOLDS: tuple[FoldSpec, ...] = (
    FoldSpec(
        "F1",
        1648771200000,
        1677628800000,
        "2022-04-01T00:00:00.000Z",
        "2023-03-01T00:00:00.000Z",
        24,
        334,
    ),
    FoldSpec(
        "F2",
        1677628800000,
        1706745600000,
        "2023-03-01T00:00:00.000Z",
        "2024-02-01T00:00:00.000Z",
        24,
        337,
    ),
    FoldSpec(
        "F3",
        1706745600000,
        1735689600000,
        "2024-02-01T00:00:00.000Z",
        "2025-01-01T00:00:00.000Z",
        24,
        335,
    ),
    FoldSpec(
        "F4",
        1735689600000,
        1763683200000,
        "2025-01-01T00:00:00.000Z",
        "2025-11-21T00:00:00.000Z",
        24,
        324,
    ),
)

EXPECTED_C_P1_SHA256SUMS_FILES: frozenset[str] = frozenset(
    {
        "protocol/F01-C.json",
        "data/c_p1/rebalance_minute_slices.sqlite3",
        "registry/spot17/trials.jsonl",
        "evidence/c_p1/c_p1_report.json",
        "evidence/c_p1/c_p1_daily_returns.csv",
        "evidence/c_p1/c_p1_summary.md",
    }
)

EXPECTED_C_P2_SHA256SUMS_FILES: frozenset[str] = frozenset(
    {
        "protocol/F01-C-v2.json",
        "data/c_p1/rebalance_minute_slices.sqlite3",
        "registry/spot17/trials_v2.jsonl",
        "evidence/c_p2/c_p2_report.json",
        "evidence/c_p2/c_p2_daily_returns.csv",
        "evidence/c_p2/c_p2_summary.md",
    }
)

EXPECTED_C_P3_SHA256SUMS_FILES: frozenset[str] = frozenset(
    {
        "protocol/F01-C-v3.json",
        "data/c_p1/rebalance_minute_slices.sqlite3",
        "registry/spot17/trials_v3.jsonl",
        "evidence/c_p3/c_p3_report.json",
        "evidence/c_p3/c_p3_daily_returns.csv",
        "evidence/c_p3/c_p3_summary.md",
    }
)


def load_signed_f01_c(
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> tuple[dict[str, Any], str]:
    """Load and validate the user-signed F01-C protocol JSON and its SHA-256."""
    path = project_root / F01_C_PROTOCOL_REL
    if not path.is_file():
        raise FileNotFoundError(f"missing signed protocol: {path}")
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    doc = json.loads(raw.decode("utf-8"))
    if doc.get("status") != "SIGNED_BY_USER":
        raise ValueError(f"F01-C is not signed by user: status={doc.get('status')}")
    if doc.get("mode") != "SIMULATION_ONLY":
        raise ValueError(f"F01-C mode mismatch: {doc.get('mode')}")
    redlines = doc.get("user_hard_redlines", {})
    if float(redlines.get("full_account_net_annualized_return_min_pct", 0.0)) != 4.0:
        raise ValueError("F01-C annualized floor must be 4.0%")
    if float(redlines.get("max_drawdown_cap_pct", 0.0)) != 15.0:
        raise ValueError("F01-C max drawdown cap must be 15.0%")
    if redlines.get("unwarned_plus_100pct_jump_zero_margin_touch") is not True:
        raise ValueError("F01-C +100% jump zero margin-touch redline must be true")
    proto = doc.get("c_p1_frozen_protocol", {})
    if int(proto.get("M_C_budget_max", 0)) != MAX_M_C_BUDGET:
        raise ValueError("F01-C M_C_budget_max must be 2")
    if proto.get("parameter_sweep_allowed") is not False:
        raise ValueError("F01-C parameter_sweep_allowed must be false")
    return doc, digest


def load_signed_f01_c_v2(
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> tuple[dict[str, Any], str]:
    """Load and validate the user-signed F01-C-v2 protocol JSON and its SHA-256."""
    path = project_root / F01_C_V2_PROTOCOL_REL
    if not path.is_file():
        raise FileNotFoundError(f"missing signed protocol v2: {path}")
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    doc = json.loads(raw.decode("utf-8"))
    if doc.get("status") != "SIGNED_BY_USER":
        raise ValueError(f"F01-C-v2 is not signed by user: status={doc.get('status')}")
    if doc.get("mode") != "SIMULATION_ONLY":
        raise ValueError(f"F01-C-v2 mode mismatch: {doc.get('mode')}")
    if doc.get("stage") != "C-P2":
        raise ValueError(f"F01-C-v2 stage mismatch: {doc.get('stage')}")
    redlines = doc.get("user_hard_redlines", {})
    if float(redlines.get("full_account_net_annualized_return_min_pct", 0.0)) != 4.0:
        raise ValueError("F01-C-v2 annualized floor must be 4.0%")
    if float(redlines.get("max_drawdown_cap_pct", 0.0)) != 15.0:
        raise ValueError("F01-C-v2 max drawdown cap must be 15.0%")
    if redlines.get("unwarned_plus_100pct_jump_zero_margin_touch") is not True:
        raise ValueError("F01-C-v2 +100% jump zero margin-touch redline must be true")
    dc = doc.get("data_contract", {})
    if dc.get("execution_causality_mode") != "strict_ex_ante":
        raise ValueError("F01-C-v2 execution_causality_mode must be strict_ex_ante")
    proto = doc.get("c_p2_frozen_protocol", {})
    if int(proto.get("M_C_total_budget_max", 0)) != MAX_M_C_V2_BUDGET:
        raise ValueError("F01-C-v2 M_C_total_budget_max must be 4")
    if proto.get("parameter_sweep_allowed") is not False:
        raise ValueError("F01-C-v2 parameter_sweep_allowed must be false")
    return doc, digest


def load_signed_f01_c_v3(
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> tuple[dict[str, Any], str]:
    """Load and validate the user-signed F01-C-v3 protocol JSON and its SHA-256."""
    path = project_root / F01_C_V3_PROTOCOL_REL
    if not path.is_file():
        raise FileNotFoundError(f"missing signed protocol v3: {path}")
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    doc = json.loads(raw.decode("utf-8"))
    if doc.get("status") != "SIGNED_BY_USER":
        raise ValueError(f"F01-C-v3 is not signed by user: status={doc.get('status')}")
    if doc.get("mode") != "SIMULATION_ONLY":
        raise ValueError(f"F01-C-v3 mode mismatch: {doc.get('mode')}")
    if doc.get("stage") != "C-P3":
        raise ValueError(f"F01-C-v3 stage mismatch: {doc.get('stage')}")
    redlines = doc.get("user_hard_redlines", {})
    if float(redlines.get("full_account_net_annualized_return_min_pct", 0.0)) != 4.0:
        raise ValueError("F01-C-v3 annualized floor must be 4.0%")
    if float(redlines.get("max_drawdown_cap_pct", 0.0)) != 15.0:
        raise ValueError("F01-C-v3 max drawdown cap must be 15.0%")
    if redlines.get("unwarned_plus_100pct_jump_zero_margin_touch") is not True:
        raise ValueError("F01-C-v3 +100% jump zero margin-touch redline must be true")
    dc = doc.get("data_contract", {})
    if dc.get("execution_causality_mode") != "strict_ex_ante":
        raise ValueError("F01-C-v3 execution_causality_mode must be strict_ex_ante")
    proto = doc.get("c_p3_frozen_protocol", {})
    if int(proto.get("M_C_total_budget_max", 0)) != MAX_M_C_V3_BUDGET:
        raise ValueError("F01-C-v3 M_C_total_budget_max must be 5")
    if proto.get("parameter_sweep_allowed") is not False:
        raise ValueError("F01-C-v3 parameter_sweep_allowed must be false")
    if int(proto.get("rebalance_weekday_utc", -1)) != 0:
        raise ValueError("F01-C-v3 rebalance_weekday_utc must be 0 (Monday UTC)")
    return doc, digest
