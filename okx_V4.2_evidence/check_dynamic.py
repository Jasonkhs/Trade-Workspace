"""独立核对全仓分配、审批和重放，仅使用内存数据库及合成数据。"""

from contextlib import closing
from decimal import Decimal
from pathlib import Path
import json
import sqlite3
import sys

base = Path(__file__).resolve().parent
sys.path.insert(0, str(base.parent / "okx_V4.2"))
from runtime.journal import demo_cycle  # noqa: E402
from runtime.leverage import allocate  # noqa: E402

draft = json.loads((base / "V4.2-risk-draft.json").read_bytes())
p = draft["leverage_policy"]
assert draft["margin_mode"] == "cross" and p["simulation_only"]
assert not draft["approved"] and not draft["trading_enabled"]
policy = dict(
    equity=draft["reference_budget_usdt"],
    available=p["available_usdt"],
    margin_pct=p["margin_budget_pct"],
    cap=draft["parameters"]["leverage_cap"],
    tier_cap=p["tier_cap"],
    state="NORMAL",
)
checked = 0
for bucket in (1, 2, 3, 10, 49, 50):
    for tick in (-1, 0, 1):
        for tier in (1, 2, 10, 50, 100):
            target = Decimal(bucket * 250) + Decimal(tick) / 10000
            outcome = allocate(notional=target, **{**policy, "tier_cap": tier})
            valid = [n for n in range(1, min(tier, 50) + 1) if 250 * n >= target]
            assert outcome["allowed"] == bool(valid)
            assert outcome["leverage"] == (min(valid) if valid else None)
            checked += 1

report = {"boundary_checks": checked}
for title, qty, state, expected, margin in [
    ("regular", "1.22", "NORMAL", 3, "193.37"),
    ("reduced", "0.61", "CAUTION", 2, "145.0275"),
]:
    with closing(sqlite3.connect(":memory:")) as db:
        args = dict(
            policy,
            state=state,
            can_open=True,
            bar_ms=3600000,
            now_ms=3600100,
            contracts=qty,
            approved_max_size=qty,
        )
        result = demo_cycle(db, **args)
        decision = result["leverage_decision"]
        assert result["sent"] == 1 and decision["leverage"] == expected
        assert Decimal(decision["initial_margin"]) == Decimal(margin)
        second = demo_cycle(db, **args)
        assert second["sent"] == 0 and second["leverage_reused"]
        conflict = demo_cycle(db, **dict(args, available="10"))
        assert conflict["sent"] == 0 and conflict["status"] == "BLOCKED"
        report[title] = dict(
            decision,
            notional=result["notional"],
            replay_sent=second["sent"],
            conflict_status=conflict["status"],
        )

for name, changes in {
    "above_approval": {"approved_max_size": "0.01"},
    "above_tier": {"tier_cap": 2},
    "frozen": {"can_open": False},
    "recovery": {"state": "RECOVERY"},
    "no_margin": {"available": "0"},
}.items():
    with closing(sqlite3.connect(":memory:")) as db:
        args = dict(
            policy,
            can_open=True,
            bar_ms=3600000,
            now_ms=3600100,
            contracts="1.22",
            approved_max_size="1.22",
        )
        result = demo_cycle(db, **dict(args, **changes))
        assert result["sent"] == 0 and result["status"] == "BLOCKED", name
        assert db.execute("SELECT COUNT(*) FROM v42_intent").fetchone()[0] == 0
        report[name] = result["reason"]
text = json.dumps(report, indent=2)
(base / "dynamic-results.json").write_text(text, encoding="utf-8")
print(text)
