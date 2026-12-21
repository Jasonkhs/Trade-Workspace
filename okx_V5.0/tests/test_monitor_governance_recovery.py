"""M09-A3/A4/A5 各自独立注入一个缺失项，明确区分观察提议、授权、解锁与退役。"""

from copy import deepcopy

import pytest

from v5.monitor.governance import evaluate_recovery, evaluate_retirement


def t(n):
    return f"2026-01-01T08:00:{n:02}Z"


def sample():
    scope = {
        "incident_id": "case-41",
        "environment": "offline",
        "run_id": "run-01",
        "account_id": "sim-A",
        "version": "4.2",
    }
    incident = {
        **scope,
        "occurred_at": t(0),
        "cause": "temporary_network",
        "new_incident": True,
    }
    policy = {
        **scope,
        "policy_version": "P1",
        "approved_by": "tester",
        "approval_id": "sample-only",
        "revoked": False,
        "valid_from": t(1),
        "valid_until": t(55),
        "approved_at": t(3),
        "max_age_seconds": 15,
        "cooldown_seconds": 3,
        "observation_seconds": 20,
        "observation_approved": True,
        "reduction_approved": True,
        "fraction": "0.4",
    }
    evidence = {
        **scope,
        "policy_version": "P1",
        "approval_id": "sample-only",
        "evaluated_at": t(12),
        "checked_at": t(10),
        "matched_at": t(9),
        "reconciliation_status": "matched",
        "reconciliation_id": "r1",
        "differences": [],
        "old_locks": [],
        "other_blockers": [],
        "unknown_order": False,
        "external_intervention": False,
        "protection_gap": False,
        "ledger_conflict": False,
        "funding_difference": False,
        "cause_unknown": False,
        "identity_ok": True,
        "data_continuous": True,
        "clock_ok": True,
        "heartbeat_ok": True,
        "alert_channel_ok": True,
        "single_writer": True,
        "orders_verified": True,
        "fills_verified": True,
        "protection_verified": True,
        "funding_verified": True,
        "balances_verified": True,
        "audit_writable": True,
        "cause_verified": True,
        "full_history": True,
        "cooldown_complete": True,
    }
    return incident, evidence, policy


def test_m09_a4_t21_all_conditions_only_allow_offline_observation_proposal():
    args = sample()
    first = evaluate_recovery(*args)
    assert first == evaluate_recovery(*deepcopy(args))
    assert (
        first["status"] == "restricted_observation_proposal" and first["reasons"] == []
    )
    assert (
        not first["execution_authorized"]
        and not first["unlock"]
        and not first["reissue_old_intents"]
    )
    assert (
        first["proposal"]["fraction"] == "0.4"
        and first["proposal"]["new_fills"] == "not_observed"
    )
    assert first["proposal"]["incident_id"] == "case-41" and not first["allow_new"]
    expiry = evaluate_recovery(*args, as_of=t(24))
    assert (
        "time.evidence_expired" in expiry["reasons"]
        and expiry["evaluation_id"] != first["evaluation_id"]
    )
    assert "time.outside_window" in evaluate_recovery(*args, as_of=t(55))["reasons"]


@pytest.mark.parametrize(
    "index,key", [(i, k) for i, d in enumerate(sample()) for k in d]
)
def test_m09_a4_t21_every_missing_condition_explicitly_denies(index, key):
    args = sample()
    del args[index][key]
    result = evaluate_recovery(*args)
    assert result["status"] == "manual_review" and result["reasons"]
    assert result["proposal"] is None and not result["allow_new"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("unknown_order", True),
        ("external_intervention", True),
        ("protection_gap", True),
        ("ledger_conflict", True),
        ("funding_difference", True),
        ("cause_unknown", True),
        ("old_locks", ["previous"]),
        ("reconciliation_status", "pending"),
        ("differences", [{"field": "cash"}]),
        ("audit_writable", False),
        ("single_writer", 1),
        ("heartbeat_ok", "true"),
        ("matched_at", t(25)),
        ("checked_at", t(40)),
        ("account_id", "sim-B"),
        ("run_id", "other"),
        ("approval_id", "former"),
        ("policy_version", "P0"),
    ],
)
def test_m09_a3_t20_t22_t25_old_locks_forged_values_and_stale_authority(key, value):
    incident, evidence, policy = sample()
    evidence[key] = value
    result = evaluate_recovery(incident, evidence, policy)
    assert result["manual_required"] and not result["unlock"] and result["reasons"]
    assert not result["execution_authorized"] and result["proposal"] is None


@pytest.mark.parametrize(
    "kind",
    [
        "v5",
        "incident",
        "old_approval",
        "expired",
        "malformed",
        "no_observation",
        "zero",
        "above",
        "clock",
        "live",
    ],
)
def test_m09_a4_t21_reapproval_does_not_transfer_to_new_incident(kind):
    incident, evidence, policy = sample()
    if kind == "v5":
        for row in (incident, evidence, policy):
            row["version"] = "5.0.0"
    elif kind == "live":
        for row in (incident, evidence, policy):
            row["environment"] = "live"
    elif kind == "incident":
        incident["incident_id"] = "case-42"
    elif kind == "old_approval":
        incident["occurred_at"] = t(4)
    else:
        key, value = {
            "expired": ("valid_until", t(12)),
            "malformed": ("max_age_seconds", True),
            "no_observation": ("observation_approved", False),
            "zero": ("fraction", "0"),
            "above": ("fraction", "1"),
            "clock": ("valid_from", "2026-01-01T00:01:00"),
        }[kind]
        policy[key] = value
    result = evaluate_recovery(incident, evidence, policy)
    assert result["manual_required"] and not result["unlock"]


def test_m09_a5_t26_no_retirement_with_unsettled_duties():
    snapshot = {
        "disabled": True,
        "permissions_revoked": True,
        "settled": True,
        "archive_verified": True,
        "handover_confirmed": True,
        "owner": "maintainer",
        "receiver": "receiver",
        "reconciliation_id": "R1",
        "reconciliation_status": "matched",
        "btc": "0",
        "contracts": "0",
        "unsettled_fees": "0",
        "unsettled_funding": "0",
        "locks": [],
        "open_orders": [],
        "protection": [],
        "differences": [],
    }
    complete = evaluate_retirement(snapshot)
    assert (
        complete["status"] == "retirement_proposal"
        and not complete["execution_authorized"]
    )
    for key in snapshot:
        skipped = {k: v for k, v in snapshot.items() if k != key}
        assert evaluate_retirement(skipped)["monitoring_required"]
