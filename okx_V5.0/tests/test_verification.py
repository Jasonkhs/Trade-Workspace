"""复验报告不能把跳过、未结束或未关联的用例记为成功。"""

from types import SimpleNamespace

from verify import Evidence, criterion_ids, group_result, status


def test_collect_explicit_identifiers():
    assert criterion_ids("test_m01_a2_replayed\nT02、T07") == ["M01-A2", "T02", "T07"]
    assert criterion_ids("NOT01 and T003 and M02-A31") == []
    assert criterion_ids("T14–T17") == ["T14", "T17"]


def test_unrun_and_late_failure_are_distinct():
    case = {"setup": "passed", "call": "passed"}
    assert status(case) == "incomplete"
    assert status({**case, "teardown": "failed"}) == "failed"
    assert status({**case, "teardown": "passed"}) == "passed"
    assert status({"setup": "skipped", "teardown": "passed"}) == "skipped"
    assert group_result({}, "T03")["outcome"] == "unmapped"


def test_mixed_results_do_not_become_green():
    cases = {
        "a": {"labels": ["T14"], "outcome": "passed"},
        "b": {"labels": ["T14", "T22"], "outcome": "skipped"},
        "c": {"labels": ["T22"], "outcome": "failed"},
    }
    assert group_result(cases, "T14")["outcome"] == "skipped"
    assert group_result(cases, "T22")["outcome"] == "failed"


def test_expected_failure_is_not_acceptance_evidence():
    recorder = Evidence()
    recorder.cases["x"] = {"phases": {}, "duration": 0}
    recorder.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid="x",
            duration=0.004,
            when="call",
            outcome="passed",
            wasxfail="unexpected pass",
            longrepr=None,
        )
    )
    assert status(recorder.cases["x"]["phases"]) == "skipped"
