"""``runtime/reconcile.py`` 的独立测试：对账状态、账本幂等、场景 3/4/5/13。

本文件只依赖标准库与 pytest，不读取密钥、账户、网络或原始运行目录；所有
SQLite 库都建在 pytest 的临时目录里。
"""

import copy
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import reconcile as rec_mod  # noqa: E402
from storage.trade_ledger import TradeLedger  # noqa: E402

Reconciler = rec_mod.Reconciler
exercise = rec_mod.exercise
sample_snapshots = rec_mod.sample_snapshots

NOW_MS = 1_797_120_000_000


@pytest.fixture()
def db(tmp_path):
    connection = sqlite3.connect(tmp_path / "v42_reconcile_test.db")
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture()
def reconciler(db):
    return Reconciler(db)


def _pair():
    return rec_mod._pair()


def _codes(result):
    return [item["code"] for item in result["differences"]]


def _tables(db):
    rows = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    return [row[0] for row in rows]


# ---------------------------------------------------------------------------
# 构造与建表
# ---------------------------------------------------------------------------


def test_constructor_requires_sqlite_connection():
    with pytest.raises(TypeError):
        Reconciler("not-a-connection")


def test_constructor_creates_only_v42_tables(db):
    Reconciler(db)
    names = [name for name in _tables(db) if not name.startswith("sqlite_")]
    assert names, "至少应建出 v42_ 表"
    assert all(name.startswith("v42_") for name in names), names
    assert "positions" not in names and "orders" not in names
    version = db.execute(
        "SELECT value FROM v42_meta WHERE key='schema_version'"
    ).fetchone()
    assert version == ("1",)


def test_constructor_is_idempotent(db):
    Reconciler(db)
    Reconciler(db)
    expected = {
        "v42_batch",
        "v42_difference",
        "v42_difference_history",
        "v42_ledger_event",
        "v42_ledger_entry",
        "v42_ledger_conflict",
        "v42_funding_settlement",
        "v42_ledger_position",
        "v42_balance_bridge",
        "v42_watermark",
        "v42_attribution",
        "v42_freeze_request",
        "v42_meta",
    }
    assert expected <= set(_tables(db))


def test_legacy_tables_are_not_created_by_reconciler(db):
    Reconciler(db)
    names = set(_tables(db))
    for legacy in ("positions", "orders", "algo_orders", "ledger_funding"):
        assert legacy not in names


# ---------------------------------------------------------------------------
# 合成样本
# ---------------------------------------------------------------------------


def test_sample_snapshots_reconcile_matched(reconciler):
    local, remote = sample_snapshots()
    result = reconciler.reconcile(local, remote, [], batch_id="sample-1", now_ms=NOW_MS)
    assert result["status"] == "matched"
    assert result["differences"] == []
    assert result["difference_count"] == 0
    assert result["evidence"]["complete"] is True
    assert result["freeze"]["required"] is False
    assert result["actions"] == []
    assert result["ledger"]["derived_positions"] == {"BTC-USDT-SWAP": "1.26"}


def test_sample_snapshots_are_independent_copies():
    local, remote = sample_snapshots()
    local["positions"][0]["pos"] = "9.99"
    again_local, _ = sample_snapshots()
    assert again_local["positions"][0]["pos"] == "1.26"
    assert remote["positions"][0]["pos"] == "1.26"


def test_repeated_reconcile_of_same_batch_is_idempotent(reconciler, db):
    local, remote = sample_snapshots()
    first = reconciler.reconcile(local, remote, [], batch_id="repeat-1", now_ms=NOW_MS)
    second = reconciler.reconcile(local, remote, [], batch_id="repeat-1", now_ms=NOW_MS)
    assert first["status"] == second["status"] == "matched"
    assert first["differences"] == second["differences"]
    assert second["attempt_no"] == 2
    rows = db.execute("SELECT COUNT(*) FROM v42_batch").fetchone()[0]
    assert rows == 1
    entries = db.execute("SELECT COUNT(*) FROM v42_ledger_entry").fetchone()[0]
    assert entries == 0


# ---------------------------------------------------------------------------
# pending：证据不完整
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (lambda wm: wm.update(complete=False), "remote_pagination_incomplete"),
        (lambda wm: wm.update(stable=False), "remote_snapshot_unstable"),
        (
            lambda wm: wm.update(prev_snapshot_hash="h-older"),
            "remote_snapshot_changed_between_reads",
        ),
        (
            lambda wm: wm.update(next_cursor="c-101"),
            "remote_pagination_not_exhausted",
        ),
        (lambda wm: wm.update(pages=[]), "remote_pagination_pages_missing"),
        (
            lambda wm: wm.update(
                pages=[
                    {"cursor": "c-100", "count": 1},
                    {"cursor": "c-100", "count": 1},
                ]
            ),
            "remote_pagination_duplicate_cursor",
        ),
    ],
)
def test_pending_reasons(reconciler, mutate, reason):
    local, remote = _pair()
    mutate(remote["watermark"])
    result = reconciler.reconcile(
        local, remote, [], batch_id=f"pending-{reason}", now_ms=NOW_MS
    )
    assert result["status"] == "pending"
    assert reason in result["evidence"]["pending_reasons"]
    assert result["freeze"]["required"] is True


def test_pending_suppresses_mismatch_verdict(reconciler):
    local, remote = _pair()
    remote["watermark"]["complete"] = False
    remote["positions"][0]["pos"] = "1.51"
    result = reconciler.reconcile(
        local, remote, [], batch_id="pending-with-diff", now_ms=NOW_MS
    )
    assert result["status"] == "pending"
    assert "position_size_mismatch" in _codes(result)
    assert result["blocking_count"] >= 1
    assert result["freeze"]["required"] is True


def test_watermark_cursor_mismatch_is_pending(reconciler):
    local, remote = _pair()
    local["watermark"] = rec_mod._watermark("c-100")
    remote["watermark"] = rec_mod._watermark("c-101")
    result = reconciler.reconcile(
        local, remote, [], batch_id="cursor-mismatch", now_ms=NOW_MS
    )
    assert result["status"] == "pending"
    assert "watermark_cursor_mismatch" in result["evidence"]["pending_reasons"]


def test_watermark_advances_only_after_complete_batch(reconciler, db):
    local, remote = _pair()
    local["watermark"] = rec_mod._watermark("c-200")
    remote["watermark"] = rec_mod._watermark("c-200")
    reconciler.reconcile(local, remote, [], batch_id="wm-ok", now_ms=NOW_MS)
    stored = db.execute(
        "SELECT cursor FROM v42_watermark WHERE stream='account:positions'"
    ).fetchone()
    assert stored == ("c-200",)

    local, remote = _pair()
    local["watermark"] = rec_mod._watermark("c-201")
    remote["watermark"] = rec_mod._watermark("c-201", complete=False)
    reconciler.reconcile(local, remote, [], batch_id="wm-pending", now_ms=NOW_MS + 1)
    stored = db.execute(
        "SELECT cursor FROM v42_watermark WHERE stream='account:positions'"
    ).fetchone()
    assert stored == ("c-200",), "未取完的批次不得推进水位"


def test_watermark_regression_is_pending(reconciler):
    local, remote = _pair()
    local["watermark"] = rec_mod._watermark("c-210")
    remote["watermark"] = rec_mod._watermark("c-210")
    reconciler.reconcile(local, remote, [], batch_id="wm-a", now_ms=NOW_MS)

    local, remote = _pair()
    local["watermark"] = rec_mod._watermark("c-209")
    remote["watermark"] = rec_mod._watermark("c-209")
    result = reconciler.reconcile(local, remote, [], batch_id="wm-b", now_ms=NOW_MS + 1)
    assert result["status"] == "pending"
    assert "watermark_regressed" in result["evidence"]["pending_reasons"]


def test_missing_local_watermark_is_pending(reconciler):
    local, remote = _pair()
    del local["watermark"]
    result = reconciler.reconcile(
        local, remote, [], batch_id="no-local-wm", now_ms=NOW_MS
    )
    assert result["status"] == "pending"
    assert "local_watermark_missing" in result["evidence"]["pending_reasons"]


# ---------------------------------------------------------------------------
# 差异与冻结请求
# ---------------------------------------------------------------------------


def test_position_size_mismatch_keeps_both_values(reconciler, db):
    local, remote = _pair()
    remote["positions"][0]["pos"] = "1.51"
    result = reconciler.reconcile(
        local, remote, [], batch_id="diff-size", now_ms=NOW_MS
    )
    assert result["status"] == "mismatch"
    diff = next(
        item
        for item in result["differences"]
        if item["code"] == "position_size_mismatch"
    )
    assert diff["local"]["pos"] == "1.26"
    assert diff["remote"]["pos"] == "1.51"
    assert diff["blocking"] is True
    row = db.execute(
        "SELECT local_value, remote_value, severity FROM v42_difference"
        " WHERE code='position_size_mismatch'"
    ).fetchone()
    assert json.loads(row[0])["pos"] == "1.26"
    assert json.loads(row[1])["pos"] == "1.51"
    assert row[2] == "block"
    history = db.execute(
        "SELECT COUNT(*) FROM v42_difference_history"
        " WHERE code='position_size_mismatch'"
    ).fetchone()[0]
    assert history == 1


def test_protection_gap_detected(reconciler):
    local, remote = _pair()
    remote["algos"] = []
    local["algos"] = []
    result = reconciler.reconcile(local, remote, [], batch_id="gap-1", now_ms=NOW_MS)
    assert result["status"] == "mismatch"
    gap = next(
        item for item in result["differences"] if item["code"] == "protection_gap"
    )
    assert gap["remote"] == "1.26"
    assert gap["detail"]["covered"] == "0"


def test_protection_overlap_and_unowned(reconciler):
    local, remote = _pair()
    extra = rec_mod._algo(
        algo_id="algo-stop-2",
        algo_cl_ord_id="c-stop-2",
        sz="0.5",
        owner="unknown",
    )
    local["algos"].append(copy.deepcopy(extra))
    remote["algos"].append(copy.deepcopy(extra))
    result = reconciler.reconcile(
        local, remote, [], batch_id="overlap-1", now_ms=NOW_MS
    )
    assert result["status"] == "mismatch"
    overlap = next(
        item for item in result["differences"] if item["code"] == "protection_overlap"
    )
    assert overlap["local"] == "0.5"
    assert "protection_unowned" in _codes(result)
    assert "protection_gap" not in _codes(result)


def test_trigger_on_wrong_side_is_invalid(reconciler):
    local, remote = _pair()
    remote["algos"] = [rec_mod._algo(sl_trigger_px="48000")]
    result = reconciler.reconcile(
        local, remote, [], batch_id="bad-trigger-side", now_ms=NOW_MS
    )
    assert "protection_trigger_side_invalid" in _codes(result)
    assert "protection_gap" in _codes(result)


def test_extra_legacy_known_order_attributed_to_legacy(reconciler, db):
    db.execute(
        "CREATE TABLE orders (client_order_id TEXT PRIMARY KEY,"
        " instrument TEXT, side TEXT, size TEXT, state TEXT)"
    )
    db.execute(
        "INSERT INTO orders VALUES('c-legacy-1','BTC-USDT-SWAP','buy','1.26','filled')"
    )
    before = json.dumps(db.execute("SELECT * FROM orders").fetchall())
    local, remote = _pair()
    remote["orders"]["active"] = [
        {
            "cl_ord_id": "c-legacy-1",
            "inst_id": "BTC-USDT-SWAP",
            "side": "buy",
            "sz": "1.26",
            "state": "filled",
            "source": "",
        }
    ]
    result = reconciler.reconcile(
        local, remote, [], batch_id="legacy-order", now_ms=NOW_MS
    )
    diff = next(
        item for item in result["differences"] if item["code"] == "order_extra_remote"
    )
    assert diff["detail"]["attribution"] == "legacy"
    assert result["status"] == "mismatch"
    after = json.dumps(db.execute("SELECT * FROM orders").fetchall())
    assert before == after, "旧 V4 表必须保持只读"


# ---------------------------------------------------------------------------
# 账本：幂等、冲突、回滚
# ---------------------------------------------------------------------------


def _open_pair():
    """有 1.0 张多仓且保护覆盖完整的双方快照。"""
    local, remote = _pair()
    local["positions"] = [rec_mod._position(pos="1.0")]
    remote["positions"] = [rec_mod._position(pos="1.0")]
    local["algos"] = [rec_mod._algo(sz="1.0")]
    remote["algos"] = [copy.deepcopy(local["algos"][0])]
    return local, remote


def _fill(
    source_id,
    side="buy",
    contracts="1.0",
    price="47550",
    fee="0.1",
    realized="0",
    decision="dec-1",
):
    return {
        "source": "fills",
        "source_id": source_id,
        "event_type": "fill",
        "asset": "USDT",
        "inst_id": "BTC-USDT-SWAP",
        "side": side,
        "contracts": contracts,
        "price": price,
        "amount": realized,
        "fee": fee,
        "decision_id": decision,
    }


def test_duplicate_event_booked_once(reconciler, db):
    local, remote = _open_pair()
    event = _fill("f-1")
    result = reconciler.reconcile(
        local,
        remote,
        [event, copy.deepcopy(event)],
        batch_id="dup-1",
        now_ms=NOW_MS,
    )
    assert result["ledger"]["entries_added"] == 2, "成交 + 手续费两条分录"
    assert result["ledger"]["duplicates_ignored"] == 1
    assert result["ledger"]["derived_positions"] == {"BTC-USDT-SWAP": "1"}
    count = db.execute("SELECT COUNT(*) FROM v42_ledger_entry").fetchone()[0]
    assert count == 2


def test_same_key_different_amount_conflict_retained(reconciler, db):
    local, remote = _open_pair()
    reconciler.reconcile(
        local,
        remote,
        [dict(_fill("f-2"), fee="0.1")],
        batch_id="conf-a",
        now_ms=NOW_MS,
    )
    result = reconciler.reconcile(
        local,
        remote,
        [dict(_fill("f-2"), fee="9.9")],
        batch_id="conf-b",
        now_ms=NOW_MS + 1,
    )
    assert result["status"] == "mismatch"
    assert "ledger_event_conflict" in _codes(result)
    row = db.execute(
        "SELECT stored_amount, incoming_amount, stored_payload,"
        " incoming_payload, resolved FROM v42_ledger_conflict"
    ).fetchone()
    assert row[4] == 0
    stored = json.loads(row[2])
    incoming = json.loads(row[3])
    assert stored["fee"] == "0.1"
    assert incoming["fee"] == "9.9"
    fee_rows = db.execute(
        "SELECT amount FROM v42_ledger_entry WHERE component='fee'"
    ).fetchall()
    assert [item[0] for item in fee_rows] == ["-0.1"]


def test_open_conflict_blocks_next_settlement(reconciler):
    local, remote = _open_pair()
    reconciler.reconcile(
        local,
        remote,
        [dict(_fill("f-3"), fee="0.1")],
        batch_id="open-a",
        now_ms=NOW_MS,
    )
    reconciler.reconcile(
        local,
        remote,
        [dict(_fill("f-3"), fee="9.9")],
        batch_id="open-b",
        now_ms=NOW_MS + 1,
    )
    clean = reconciler.reconcile(
        local, remote, [], batch_id="open-c", now_ms=NOW_MS + 2
    )
    assert clean["status"] == "mismatch"
    assert "ledger_conflict_open" in _codes(clean)
    assert clean["freeze"]["required"] is True


def test_resolve_ledger_conflicts_requires_operator_ref(reconciler, db):
    local, remote = _open_pair()
    reconciler.reconcile(
        local,
        remote,
        [dict(_fill("f-4"), fee="0.1")],
        batch_id="res-a",
        now_ms=NOW_MS,
    )
    reconciler.reconcile(
        local,
        remote,
        [dict(_fill("f-4"), fee="9.9")],
        batch_id="res-b",
        now_ms=NOW_MS + 1,
    )
    conflict_id = db.execute("SELECT conflict_id FROM v42_ledger_conflict").fetchone()[
        0
    ]
    with pytest.raises(ValueError):
        reconciler.resolve_ledger_conflicts([conflict_id], operator_ref="")
    resolved = reconciler.resolve_ledger_conflicts(
        [conflict_id], operator_ref="operator-1"
    )
    assert resolved == 1
    clean = reconciler.reconcile(local, remote, [], batch_id="res-c", now_ms=NOW_MS + 2)
    assert clean["status"] == "matched"


def test_invalid_event_rolls_back_batch(reconciler, db):
    local, remote = _open_pair()
    bad = {
        "source": "fills",
        "event_type": "fill",
        "asset": "USDT",
        "amount": "0",
        "fee": "0",
    }
    with pytest.raises(ValueError):
        reconciler.reconcile(local, remote, [bad], batch_id="bad-event", now_ms=NOW_MS)
    assert db.execute("SELECT COUNT(*) FROM v42_batch").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM v42_ledger_entry").fetchone()[0] == 0


def test_sensitive_field_in_event_rejected(reconciler, db):
    local, remote = _open_pair()
    event = dict(_fill("f-5"))
    event["api_key"] = "should-not-be-stored"
    with pytest.raises(ValueError):
        reconciler.reconcile(local, remote, [event], batch_id="secret-1", now_ms=NOW_MS)
    count = db.execute("SELECT COUNT(*) FROM v42_ledger_event").fetchone()[0]
    assert count == 0


def test_unattributed_event_is_blocked(reconciler):
    local, remote = _open_pair()
    event = dict(_fill("f-6"))
    event["decision_id"] = ""
    result = reconciler.reconcile(
        local, remote, [event], batch_id="unattributed", now_ms=NOW_MS
    )
    assert result["status"] == "mismatch"
    assert "ledger_event_unattributed" in _codes(result)


@pytest.mark.parametrize(
    "costs, cash_flow, expected_conflict",
    [
        (["0.06"], "-0.06", False),
        (["-0.06"], "0.06", False),
        (["0.06"], "0.06", True),
        (["0.06", "0.06"], "-0.06", True),
    ],
)
def test_funding_cross_check_uses_v4_costs(tmp_path, costs, cash_flow, expected_conflict):
    path = tmp_path / "orders.sqlite3"
    ledger = TradeLedger(path)
    for cost in costs:
        ledger.record_funding("BTC-USDT-SWAP", cost, NOW_MS)
    local, remote = _open_pair()
    event = rec_mod._funding_event("funding-cross-check", cash_flow, NOW_MS)
    connection = sqlite3.connect(path)
    try:
        result = Reconciler(connection).reconcile(
            local, remote, [event], batch_id="funding-check", now_ms=NOW_MS
        )
    finally:
        connection.close()
    assert result["ledger"]["legacy_funding_checked"] == 1
    assert ("legacy_funding_conflict" in _codes(result)) is expected_conflict


def test_funding_settled_once_across_batches(reconciler):
    local, remote = _open_pair()
    local["balances"]["USDT"].update({"equity": "4999.94", "opening_equity": "5000"})
    remote["balances"]["USDT"]["equity"] = "4999.94"
    funding = {
        "source": "bills",
        "source_id": "bill-1",
        "event_type": "funding",
        "asset": "USDT",
        "inst_id": "BTC-USDT-SWAP",
        "amount": "-0.06",
        "fee": "0",
        "settle_ts_ms": 1_797_091_200_000,
        "external": True,
    }
    result = reconciler.reconcile(
        local, remote, [funding], batch_id="fund-a", now_ms=NOW_MS
    )
    assert result["status"] == "matched"
    assert result["ledger"]["funding_settlements"] == 1
    assert result["bridge"]["assets"]["USDT"]["balanced"] is True
    assert result["bridge"]["assets"]["USDT"]["delta"] == "0"

    late = dict(funding, source_id="bill-1-late", occurred_at_ms=1_797_148_800_000)
    again = reconciler.reconcile(
        local, remote, [late], batch_id="fund-b", now_ms=NOW_MS + 1
    )
    assert again["ledger"]["funding_settlements"] == 1
    assert again["ledger"]["funding_total"] == "-0.06"
    assert again["ledger"]["late_duplicates_ignored"] >= 1


def test_ledger_position_derived_from_fills(reconciler, db):
    local, remote = _pair()
    local["positions"] = [rec_mod._position(pos="0.6")]
    remote["positions"] = [rec_mod._position(pos="0.6")]
    algo = rec_mod._algo(sz="0.6")
    local["algos"] = [algo]
    remote["algos"] = [copy.deepcopy(algo)]
    events = [
        _fill("open-1", "buy", "1.0", fee="0.1", decision="dec-open"),
        _fill("close-1", "sell", "0.4", fee="0.05", decision="dec-close"),
    ]
    result = reconciler.reconcile(
        local, remote, events, batch_id="derive-1", now_ms=NOW_MS
    )
    assert result["status"] == "matched"
    assert result["ledger"]["derived_positions"] == {"BTC-USDT-SWAP": "0.6"}
    fees = db.execute(
        "SELECT amount FROM v42_ledger_entry WHERE component='fee' ORDER BY entry_id"
    ).fetchall()
    assert [row[0] for row in fees] == ["-0.1", "-0.05"]


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"batch_id": "", "now_ms": NOW_MS},
        {"batch_id": "x", "now_ms": -1},
        {"batch_id": "x", "now_ms": "1000"},
    ],
)
def test_reconcile_validates_arguments(reconciler, kwargs):
    local, remote = _pair()
    with pytest.raises(ValueError):
        reconciler.reconcile(local, remote, [], **kwargs)


def test_reconcile_rejects_non_list_events(reconciler):
    local, remote = _pair()
    with pytest.raises(ValueError):
        reconciler.reconcile(
            local, remote, {"not": "a list"}, batch_id="bad", now_ms=NOW_MS
        )


# ---------------------------------------------------------------------------
# 场景 3/4/5/13
# ---------------------------------------------------------------------------


def _run_exercise(tmp_path, scenario):
    connection = sqlite3.connect(tmp_path / f"scenario_{scenario}.db")
    try:
        evidence = exercise(connection, scenario)
        state = {
            "entries": connection.execute(
                "SELECT COUNT(*) FROM v42_ledger_entry"
            ).fetchone()[0],
            "conflicts": connection.execute(
                "SELECT COUNT(*) FROM v42_ledger_conflict"
            ).fetchone()[0],
        }
        json.dumps(evidence, ensure_ascii=False)
        evidence["_state"] = state
        return evidence
    finally:
        connection.close()


@pytest.mark.parametrize("scenario", [3, 4, 5, 13])
def test_exercise_scenarios_pass(tmp_path, scenario):
    evidence = _run_exercise(tmp_path, scenario)
    assert evidence["ok"] is True
    assert evidence["scenario"] == scenario
    assert evidence["checks"], "必须留下断言清单"
    assert all(item["ok"] for item in evidence["checks"])
    assert evidence["legacy_readonly"]["unchanged"] is True
    assert evidence["batches"]
    json.dumps(evidence, ensure_ascii=False)


def test_exercise_3_fully_filled_fee_once(tmp_path):
    evidence = _run_exercise(tmp_path, 3)
    statuses = [item["status"] for item in evidence["batches"]]
    assert "matched" in statuses
    assert evidence["_state"]["entries"] > 0
    assert len(evidence["batches"]) == 4
    codes = {code for item in evidence["batches"] for code in item["difference_codes"]}
    assert {
        "protection_gap",
        "protection_trigger_unfilled",
        "protection_rejected",
    } <= codes
    assert evidence["_state"]["conflicts"] == 0


def test_exercise_4_every_case_blocks(tmp_path):
    evidence = _run_exercise(tmp_path, 4)
    assert all(item["status"] == "mismatch" for item in evidence["batches"])
    codes = {code for item in evidence["batches"] for code in item["difference_codes"]}
    assert {
        "position_size_mismatch",
        "position_side_mismatch",
        "protection_trigger_mismatch",
        "protection_trigger_type_mismatch",
        "protection_missing",
        "unknown_order_discovered",
        "protection_gap",
    } <= codes
    for batch in evidence["batches"]:
        assert batch["freeze"]["required"] is True


def test_exercise_5_funding_once_conflict_kept(tmp_path):
    evidence = _run_exercise(tmp_path, 5)
    assert evidence["ledger_state"]["funding_total"] == "-0.18"
    assert len(evidence["ledger_state"]["funding_settlements"]) == 3
    assert evidence["ledger_state"]["open_conflicts"] == 1
    codes = {code for item in evidence["batches"] for code in item["difference_codes"]}
    assert {"ledger_event_conflict", "ledger_conflict_open"} <= codes
    conflict_batch = next(
        item for item in evidence["batches"] if item["batch_id"] == "scn5-conflict"
    )
    diff = next(
        item
        for item in conflict_batch["differences"]
        if item["code"] == "ledger_event_conflict"
    )
    assert diff["local"]["amount"] == "-0.06"
    assert diff["remote"]["amount"] == "-0.99"


def test_exercise_13_attribution_and_recovery(tmp_path):
    evidence = _run_exercise(tmp_path, 13)
    assert all(item["status"] == "mismatch" for item in evidence["batches"])
    codes = {code for item in evidence["batches"] for code in item["difference_codes"]}
    assert {
        "protection_trigger_mismatch",
        "position_missing_remote",
        "external_order_detected",
        "unknown_order_discovered",
        "ledger_position_mismatch",
    } <= codes
    manual = next(
        item for item in evidence["batches"] if item["batch_id"] == "scn13-manual-close"
    )
    missing = next(
        item
        for item in manual["differences"]
        if item["code"] == "position_missing_remote"
    )
    assert missing["detail"]["attribution_basis"] == "manual_close_order"
    for batch in evidence["batches"]:
        assert batch["freeze"]["required"] is True
        assert batch["differences"], "每例都必须可见缺口"


@pytest.mark.parametrize("scenario", [0, 1, 2, 6, 15])
def test_exercise_rejects_unsupported_scenario(db, scenario):
    with pytest.raises(ValueError):
        exercise(db, scenario)


def test_exercise_requires_connection():
    with pytest.raises(TypeError):
        exercise(object(), 3)


def test_exercise_runs_in_sequence_on_one_database(tmp_path):
    connection = sqlite3.connect(tmp_path / "sequence.db")
    try:
        for scenario in (3, 4, 5, 13):
            evidence = exercise(connection, scenario)
            assert evidence["ok"] is True
            assert connection.execute("SELECT COUNT(*) FROM ledger_funding").fetchone() == (1,)
    finally:
        connection.close()


def test_exercise_same_scenario_twice_is_refused(tmp_path):
    connection = sqlite3.connect(tmp_path / "twice.db")
    try:
        exercise(connection, 3)
        with pytest.raises(RuntimeError):
            exercise(connection, 3)
    finally:
        connection.close()
