"""V4.2 离线全仓杠杆分配与 demo_cycle 门禁测试。

覆盖：合成参数示例与精确边界、预算取可用保证金、上限拒绝（不截断）、
状态/百分比/非法输入拒绝，以及 demo_cycle 的默认夹具、覆盖预算、
首次意图前门禁、同小时幂等复用与输入冲突阻断。
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.journal import CONTRACT_BTC, Journal, connect, demo_cycle  # noqa: E402
from runtime.leverage import allocate  # noqa: E402

HOUR = 3_600_000
T0 = (1_780_000_000_000 // HOUR) * HOUR
BASE = {
    "equity": 5000,
    "available": 5000,
    "margin_pct": 5,
    "cap": 50,
    "tier_cap": 50,
    "state": "NORMAL",
}
RESULT_KEYS = {"allowed", "leverage", "reason", "initial_margin"}


def _alloc(notional, **overrides):
    kwargs = dict(BASE)
    kwargs.update(overrides)
    return allocate(notional=notional, **kwargs)


@pytest.fixture()
def jdb(tmp_path):
    db = connect(tmp_path / "journal.sqlite")
    Journal(db)
    try:
        yield db
    finally:
        db.close()


@pytest.mark.parametrize(
    ("notional", "leverage", "initial_margin"),
    [
        ("580.11", 3, "193.37"),
        ("290.055", 2, "145.0275"),
        ("250", 1, "250"),
        ("250.0001", 2, "125.00005"),
        ("500", 2, "250"),
        ("750", 3, "250"),
        ("1000", 4, "250"),
        ("12500", 50, "250"),
    ],
)
def test_examples_and_exact_boundaries(notional, leverage, initial_margin):
    out = _alloc(notional)
    assert set(out) == RESULT_KEYS
    assert out == {
        "allowed": True,
        "leverage": leverage,
        "reason": "OK",
        "initial_margin": initial_margin,
    }


def test_accepts_decimal_int_and_decimal_strings():
    assert _alloc(Decimal("580.11"))["leverage"] == 3
    assert _alloc(580)["leverage"] == 3  # 580 / 250 = 2.32 -> 3
    assert _alloc(580.11)["leverage"] == 3  # 兼容有限浮点输入
    assert _alloc("580.1100")["leverage"] == 3


def test_available_margin_caps_the_budget():
    out = allocate(
        notional="250",
        equity="10000",
        available="100",
        margin_pct=5,
        cap=50,
        tier_cap=50,
        state="NORMAL",
    )
    assert out["allowed"] is True
    assert out["leverage"] == 3  # ceil(250 / 100)，而非 ceil(250 / 500)
    assert out["initial_margin"] == "83.33333334"


def test_initial_margin_rounds_up_and_never_understates():
    out = allocate(
        notional="1000",
        equity="6666.8",
        available="6666.8",
        margin_pct=5,
        cap=50,
        tier_cap=50,
        state="NORMAL",
    )
    assert out["leverage"] == 3
    assert out["initial_margin"] == "333.33333334"
    assert Decimal(out["initial_margin"]) >= Decimal("1000") / 3
    assert Decimal(out["initial_margin"]) <= Decimal("333.34")


def test_above_cap_is_rejected_not_truncated():
    capped_by_user = _alloc("750", cap=2)
    assert capped_by_user == {
        "allowed": False,
        "leverage": None,
        "reason": "LEVERAGE_ABOVE_CAP",
        "initial_margin": None,
    }
    capped_by_tier = _alloc("750", tier_cap=2)
    assert capped_by_tier["allowed"] is False
    assert capped_by_tier["leverage"] is None
    # 硬上限 50：50 倍可过，51 倍拒绝，即使调用方上限更大。
    assert _alloc("12500", cap=100, tier_cap=100)["leverage"] == 50
    too_high = _alloc("12500.01", cap=100, tier_cap=100)
    assert too_high["allowed"] is False
    assert too_high["reason"] == "LEVERAGE_ABOVE_CAP"


def test_state_gate_allows_normal_and_caution_only():
    assert _alloc("500", state="NORMAL")["allowed"] is True
    assert _alloc("500", state="CAUTION")["allowed"] is True
    for bad_state in ("HALT", "RECOVERY", "DELEVERAGING", None, 1):
        out = _alloc("500", state=bad_state)
        assert out["allowed"] is False
        assert out["reason"] == "STATE_NOT_ELIGIBLE"


@pytest.mark.parametrize("pct", [0, -1, "0", "-0.1", "100.0001", 101, "NaN"])
def test_margin_percentage_out_of_range(pct):
    out = _alloc("500", margin_pct=pct)
    assert out["allowed"] is False
    assert out["leverage"] is None
    assert out["initial_margin"] is None
    assert out["reason"] in {"INVALID_MARGIN_PCT", "MARGIN_PCT_OUT_OF_RANGE"}


def test_margin_percentage_upper_boundary_allowed():
    out = _alloc("500", margin_pct=100)
    assert out["allowed"] is True
    assert out["leverage"] == 1  # 预算 5000，500 / 5000 -> 1 倍


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("notional", "abc"),
        ("notional", True),
        ("notional", 0),
        ("notional", "-1"),
        ("notional", "NaN"),
        ("notional", "Infinity"),
        ("notional", None),
        ("equity", 0),
        ("equity", False),
        ("equity", "not-a-number"),
        ("available", -5),
        ("margin_pct", True),
        ("cap", True),
        ("cap", 0),
        ("cap", "-1"),
        ("cap", "2.5"),
        ("cap", "abc"),
        ("tier_cap", 0),
        ("tier_cap", "2.5"),
        ("tier_cap", None),
    ],
)
def test_invalid_inputs_are_rejected(field, value):
    kwargs = {"notional": "500", **BASE}
    kwargs[field] = value
    out = allocate(**kwargs)
    assert out["allowed"] is False
    assert out["leverage"] is None
    assert out["initial_margin"] is None
    assert isinstance(out["reason"], str) and out["reason"]
    assert set(out) == RESULT_KEYS


@pytest.mark.parametrize(
    "value",
    [
        "1e999999",
        "1e-999999",
        "1e100",
        "1e-100",
        "9" * 200,
        "0." + "1" * 200,
        "0." + "1234567890" * 10,
        Decimal("1e999999"),
        Decimal("1e-999999"),
    ],
)
def test_extreme_exponent_and_precision_rejected_safely(value):
    out = _alloc(value)
    assert out["allowed"] is False
    assert out["leverage"] is None
    assert out["initial_margin"] is None
    assert out["reason"]


def test_extreme_values_in_other_fields_rejected_safely():
    assert _alloc("500", cap="1e999999")["allowed"] is False
    assert _alloc("500", tier_cap="1e-999999")["allowed"] is False
    out = allocate(
        notional="500",
        equity="1e999999",
        available="1e-999999",
        margin_pct=5,
        cap=50,
        tier_cap=50,
        state="NORMAL",
    )
    assert out["allowed"] is False


def test_non_finite_float_rejected():
    assert _alloc(float("nan"))["allowed"] is False
    assert _alloc(float("inf"))["allowed"] is False


# ---------------------------------------------------------------------------
# demo_cycle 集成
# ---------------------------------------------------------------------------


def test_demo_cycle_default_fixture_uses_one_x(jdb):
    result = demo_cycle(jdb, can_open=True, bar_ms=T0, now_ms=T0 + 1000)
    assert result["sent"] == 1
    assert result["status"] == "FILLED"
    assert result["leverage_reused"] is False
    assert result["leverage_decision"] == {
        "allowed": True,
        "leverage": 1,
        "reason": "OK",
        "initial_margin": "4.755",
    }
    assert result["notional"] == "4.755"
    assert result["leverage_audit_id"]
    assert result["approved_max_size"] == "0.01"
    assert result["approval_ok"] is True
    row = jdb.execute("SELECT * FROM v42_leverage_decision").fetchone()
    assert row["notional"] == "4.755"
    assert row["contract_btc"] == CONTRACT_BTC == "0.01"
    assert row["contracts"] == "0.01"
    assert row["approved_max_size"] == "0.01"
    assert row["approval_ok"] == 1
    assert row["equity"] == "5000"
    assert row["available"] == "5000"
    assert row["margin_pct"] == "5"
    assert row["cap"] == "50"
    assert row["tier_cap"] == "50"
    assert row["state"] == "NORMAL"
    assert row["allowed"] == 1
    assert row["leverage"] == 1
    assert row["initial_margin"] == "4.755"
    assert row["inputs_hash"]


def test_demo_cycle_leverage_reject_happens_before_intent(jdb):
    result = demo_cycle(
        jdb, can_open=True, bar_ms=T0, now_ms=T0 + 1000, contracts="1.22", cap=2
    )
    assert result["sent"] == 0
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "leverage_rejected"
    assert result["exchange_submissions"] == 0
    assert result["leverage_decision"] == {
        "allowed": False,
        "leverage": None,
        "reason": "LEVERAGE_ABOVE_CAP",
        "initial_margin": None,
    }
    assert jdb.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 0
    assert jdb.execute("SELECT COUNT(*) FROM v42_send_log").fetchone()[0] == 0
    row = jdb.execute("SELECT * FROM v42_leverage_decision").fetchone()
    assert row["allowed"] == 0
    assert row["notional"] == "580.11"
    assert row["contracts"] == "1.22"


def test_demo_cycle_applies_override_budget_and_contracts(jdb):
    result = demo_cycle(
        jdb,
        can_open=True,
        bar_ms=T0,
        now_ms=T0 + 1000,
        contracts="0.61",
        equity="10000",
        available="100",
        margin_pct=5,
        cap=50,
        tier_cap=50,
        approved_max_size="0.61",
    )
    assert result["sent"] == 1
    assert result["notional"] == "290.055"
    assert result["leverage_decision"]["leverage"] == 3
    assert result["leverage_decision"]["initial_margin"] == "96.685"
    assert result["approval_ok"] is True
    row = jdb.execute("SELECT * FROM v42_leverage_decision").fetchone()
    assert row["equity"] == "10000"
    assert row["available"] == "100"
    assert row["contracts"] == "0.61"
    assert row["approved_max_size"] == "0.61"
    assert row["approval_ok"] == 1
    fill = jdb.execute("SELECT * FROM v42_fill").fetchone()
    assert fill["size"] == "0.61"
    approval = jdb.execute("SELECT * FROM v42_approval").fetchone()
    assert approval["max_size"] == "0.61"


def test_demo_cycle_blocks_when_contracts_exceed_approval(jdb):
    result = demo_cycle(
        jdb, can_open=True, bar_ms=T0, now_ms=T0 + 1000, contracts="1.22"
    )
    assert result["sent"] == 0
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "approval_size_exceeded"
    assert result["exchange_submissions"] == 0
    # 杠杆本身允许，但审批上限仍是原夹具 0.01，绝不能按张数自动放大。
    assert result["leverage_decision"]["allowed"] is True
    assert result["approved_max_size"] == "0.01"
    assert result["approval_ok"] is False
    assert jdb.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 0
    assert jdb.execute("SELECT COUNT(*) FROM v42_send_log").fetchone()[0] == 0
    assert jdb.execute("SELECT COUNT(*) FROM v42_approval").fetchone()[0] == 0
    row = jdb.execute("SELECT * FROM v42_leverage_decision").fetchone()
    assert row["contracts"] == "1.22"
    assert row["approved_max_size"] == "0.01"
    assert row["approval_ok"] == 0
    assert row["allowed"] == 1


def test_demo_cycle_explicit_approval_override_unlocks(jdb):
    result = demo_cycle(
        jdb,
        can_open=True,
        bar_ms=T0,
        now_ms=T0 + 1000,
        contracts="1.22",
        approved_max_size="2",
    )
    assert result["sent"] == 1
    assert result["status"] == "FILLED"
    assert result["approved_max_size"] == "2"
    assert result["approval_ok"] is True
    intent = jdb.execute("SELECT * FROM v42_intent").fetchone()
    assert intent["size"] == "1.22"
    approval = jdb.execute("SELECT * FROM v42_approval").fetchone()
    assert approval["max_size"] == "2"
    row = jdb.execute("SELECT * FROM v42_leverage_decision").fetchone()
    assert row["approved_max_size"] == "2"
    assert row["approval_ok"] == 1


def test_demo_cycle_blocks_when_approval_override_too_small(jdb):
    result = demo_cycle(
        jdb,
        can_open=True,
        bar_ms=T0,
        now_ms=T0 + 1000,
        contracts="0.61",
        approved_max_size="0.5",
    )
    assert result["sent"] == 0
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "approval_size_exceeded"
    assert jdb.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 0


@pytest.mark.parametrize("bad_limit", ["abc", 0, "-1", "1e999999"])
def test_demo_cycle_invalid_approval_limit_blocks(jdb, bad_limit):
    result = demo_cycle(
        jdb,
        can_open=True,
        bar_ms=T0,
        now_ms=T0 + 1000,
        approved_max_size=bad_limit,
    )
    assert result["sent"] == 0
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "invalid_approved_max_size"
    assert jdb.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 0
    assert jdb.execute("SELECT COUNT(*) FROM v42_leverage_decision").fetchone()[0] == 0


def test_demo_cycle_idempotent_restart_reuses_first_leverage(jdb):
    first = demo_cycle(jdb, can_open=True, bar_ms=T0, now_ms=T0 + 1000)
    second = demo_cycle(jdb, can_open=True, bar_ms=T0, now_ms=T0 + 2000)
    assert first["sent"] == 1
    assert second["sent"] == 0
    assert second["decision_id"] == first["decision_id"]
    assert second["status"] == "ALREADY_FILLED"
    assert second["leverage_reused"] is True
    assert second["leverage_decision"] == first["leverage_decision"]
    assert jdb.execute("SELECT COUNT(*) FROM v42_leverage_decision").fetchone()[0] == 1
    assert jdb.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 1
    assert second["exchange_submissions"] == 1


def test_demo_cycle_input_conflict_blocks_but_keeps_first(jdb):
    first = demo_cycle(jdb, can_open=True, bar_ms=T0, now_ms=T0 + 1000)
    second = demo_cycle(jdb, can_open=True, bar_ms=T0, now_ms=T0 + 2000, equity=4000)
    assert first["sent"] == 1
    assert second["sent"] == 0
    assert second["status"] == "BLOCKED"
    assert second["reason"] == "leverage_input_conflict"
    assert second["leverage_decision"] == first["leverage_decision"]
    assert second["exchange_submissions"] == 1
    assert jdb.execute("SELECT COUNT(*) FROM v42_leverage_decision").fetchone()[0] == 1
    assert jdb.execute("SELECT COUNT(*) FROM v42_decision").fetchone()[0] == 1
    conflicts = jdb.execute(
        "SELECT COUNT(*) FROM v42_conflict WHERE scope='LEVERAGE_INPUTS'"
    ).fetchone()[0]
    assert conflicts >= 1


def test_demo_cycle_can_open_false_skips_leverage_gate(jdb):
    result = demo_cycle(jdb, can_open=False, bar_ms=T0, now_ms=T0 + 1000, cap=0)
    assert result["sent"] == 0
    assert result["status"] == "BLOCKED"
    assert result["reason"] == "can_open_false"
    assert result["leverage_decision"] is None
    assert jdb.execute("SELECT COUNT(*) FROM v42_leverage_decision").fetchone()[0] == 0
    assert jdb.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 0
