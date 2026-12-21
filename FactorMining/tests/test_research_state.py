"""用临时目录模拟预算预记、跨文件提交中断与幂等恢复。"""

import json
from pathlib import Path

import pandas as pd
import pytest

from src import research_run
from src.state import State

PUBLISH = "rename" if research_run.os.name == "nt" else "link"


def test_interrupted_attempt_remains_charged(tmp_path):
    state = State(tmp_path)
    state.reserve("candidate", 3, limit=1)
    resumed = State(tmp_path)
    assert resumed.counters["n_tried"] == 1
    assert resumed.counters["in_flight"] == {"id": "candidate", "window": 3}
    with pytest.raises(RuntimeError):
        resumed.reserve("retry", 7, limit=1)
    assert State(tmp_path).counters["n_tried"] == 1


@pytest.mark.parametrize("after_log", [False, True])
def test_interrupted_round_replays_state_but_appends_log_only_once(
    tmp_path, monkeypatch, after_log
):
    state = State(tmp_path)
    state.counters.update(round=1, n_tried=2)
    state.save({"round": 1, "n_tried_total": 2})
    state.counters.update(round=2, n_tried=5)
    state.library.append({"name": "accepted", "status": "accepted"})
    state.chains.append({"name": "accepted", "version": 2})
    state.dropped.append({"name": "rejected", "stage": "engine"})
    append_log = state.log

    def interrupted_log(record):
        if after_log:
            append_log(record)
        raise OSError("模拟写日志中断")

    monkeypatch.setattr(state, "log", interrupted_log)
    with pytest.raises(OSError, match="模拟写日志中断"):
        state.save({"round": 2, "n_tried_total": 5})

    for _ in range(2):
        resumed = State(tmp_path)
        assert resumed.library == state.library
        assert resumed.chains == state.chains
        assert resumed.dropped == state.dropped
        assert resumed.counters == state.counters
        rows = resumed.recent_rounds()
        assert [row["round"] for row in rows] == [1, 2]
        assert [row["n_tried_total"] for row in rows] == [2, 5]


def test_legacy_state_is_readable_and_review_text_is_not_proposal_input(tmp_path):
    library = [{"name": "old", "status": "accepted", "valid": {"rank_ic_t": 12345}}]
    dropped = [
        {"name": f"d{i}", "stage": "engine", "reasons": ["validation-leak-marker"]}
        for i in range(65)
    ]
    for name, records in (("library", library), ("dropped", dropped)):
        (tmp_path / f"{name}.json").write_text(json.dumps(records), encoding="utf-8")
    state = State(tmp_path)
    assert state.library == library
    assert state.dropped == dropped
    summary = state.prompt_summary()
    assert [r["name"] for r in summary["dropped_factors"]] == [
        f"d{i}" for i in range(5, 65)
    ]
    assert "validation-leak-marker" not in json.dumps(summary)
    assert "12345" not in json.dumps(summary)


@pytest.fixture
def study(tmp_path):
    base = Path(__file__).resolve().parents[1] / "config.yaml"
    cfg = research_run.load_yaml(base)
    data = {"close": pd.DataFrame({"A": [1.0]}, index=pd.date_range("2023", periods=1))}
    return research_run.describe_run(tmp_path, cfg, "dual", False, data)


def test_formal_study_cannot_restart_budget_in_another_directory(tmp_path, study):
    # 只测试文件登记，不创建任何模型实例。
    directory = tmp_path / "study"
    with research_run.exclusive(directory):
        state = research_run.bind_run(tmp_path, directory, study)
        state.reserve("x", 1, limit=300)
        with pytest.raises(RuntimeError):
            with research_run.exclusive(directory):
                pytest.fail("同一目录出现第二个写入者")
    with research_run.exclusive(directory):
        assert (
            research_run.bind_run(tmp_path, directory, study).counters["n_tried"] == 1
        )
    with pytest.raises(ValueError):
        research_run.bind_run(tmp_path, tmp_path / "other", study)


@pytest.mark.parametrize(
    "changes",
    [
        {"strategy": "generation"},
        {"input_sha256": "different-prices"},
        {"protocol_sha256": "different-budget"},
        {"mock": True},
    ],
)
def test_resume_cannot_change_input_mode_or_protocol(tmp_path, study, changes):
    directory = tmp_path / "study"
    with research_run.exclusive(directory):
        research_run.bind_run(tmp_path, directory, study)
        with pytest.raises(ValueError):
            research_run.bind_run(tmp_path, directory, {**study, **changes})


def test_inconsistent_counters_and_legacy_directories_are_never_overwritten(
    tmp_path, study
):
    directory = tmp_path / "study"
    with research_run.exclusive(directory):
        state = research_run.bind_run(tmp_path, directory, study)
        state.counters.update(round=1, n_tried=3)
        state.save({"round": 1, "n_tried_total": 3})
        state.counters["n_tried"] = 0
        state.save_progress()
        with pytest.raises(ValueError):
            research_run.bind_run(tmp_path, directory, study)
    legacy = tmp_path / "legacy"
    legacy_state = State(legacy / "state")
    legacy_state.save()
    before = legacy_state.cnt_p.read_bytes()
    with pytest.raises(ValueError):
        research_run.bind_run(tmp_path, legacy, {**study, "mock": True})
    assert legacy_state.cnt_p.read_bytes() == before
    assert not (legacy_state.root / "run.json").exists()


@pytest.mark.parametrize("has_prior_state", [False, True])
def test_crash_between_first_study_registration_and_run_record(
    tmp_path, study, monkeypatch, has_prior_state
):
    directory = tmp_path / "new"
    write = research_run.write_json

    def interrupt_first_record(path, value):
        if path.name == "run.json":
            raise OSError("模拟登记后断电")
        write(path, value)

    with research_run.exclusive(directory):
        with monkeypatch.context() as context:
            context.setattr(research_run, "write_json", interrupt_first_record)
            with pytest.raises(OSError, match="模拟登记后断电"):
                research_run.bind_run(tmp_path, directory, study)
        assert (tmp_path / "state" / "study.json").exists()
        assert not (directory / "state" / "run.json").exists()
        with pytest.raises(ValueError):
            research_run.bind_run(tmp_path, tmp_path / "elsewhere", study)
        if has_prior_state:
            legacy = directory / "state" / "library.json"
            legacy.write_text("[]", encoding="utf-8")
            with pytest.raises(ValueError):
                research_run.bind_run(tmp_path, directory, study)
            assert legacy.read_text(encoding="utf-8") == "[]"
        else:
            fresh = research_run.bind_run(tmp_path, directory, study)
            assert fresh.counters["n_tried"] == 0
            assert (directory / "state" / "run.json").exists()


def test_research_only_registration_cannot_consume_the_formal_slot(tmp_path, study):
    pilot, formal = tmp_path / "pilot", tmp_path / "formal"
    with research_run.exclusive(pilot):
        research_run.bind_run(tmp_path, pilot, {**study, "research_only": True})
    assert (tmp_path / "state" / "research_only_study.json").exists()
    assert not (tmp_path / "state" / "study.json").exists()
    with research_run.exclusive(formal):
        research_run.bind_run(tmp_path, formal, study)
    assert (tmp_path / "state" / "study.json").exists()


@pytest.mark.parametrize("stage", ["fsync", PUBLISH])
def test_interruption_before_exclusive_publish_leaves_no_partial_registry(
    tmp_path, study, monkeypatch, stage
):
    directory = tmp_path / "formal"
    registry = tmp_path / "state" / "study.json"

    def interrupt(*args):
        assert not registry.exists()
        if stage == PUBLISH:
            temporary, destination = map(Path, args)
            assert temporary.parent == registry.parent and destination == registry
            data = json.loads(temporary.read_text(encoding="utf-8"))
            assert data["run_dir"] == str(directory)
            assert data["input"] == study["input_sha256"]
        raise KeyboardInterrupt

    with research_run.exclusive(directory):
        with monkeypatch.context() as context:
            context.setattr(research_run.os, stage, interrupt)
            with pytest.raises(KeyboardInterrupt):
                research_run.bind_run(tmp_path, directory, study)
        assert not registry.exists()
        assert not list(registry.parent.glob("*.tmp"))
        assert not (directory / "state" / "run.json").exists()
        resumed = research_run.bind_run(tmp_path, directory, study)
        assert resumed.counters["n_tried"] == 0
        assert json.loads(registry.read_text(encoding="utf-8"))["run_dir"] == str(
            directory
        )


def test_another_registration_winning_the_publish_race_is_preserved(
    tmp_path, study, monkeypatch
):
    winner, contender = tmp_path / "first", tmp_path / "second"
    registry = tmp_path / "state" / "study.json"
    publish = getattr(research_run.os, PUBLISH)

    def publish_winner_first(src, dst):
        # 先通过真实文件系统登记另一目录，再继续竞争者最后一步排他发布。
        with monkeypatch.context() as context:
            context.setattr(research_run.os, PUBLISH, publish)
            with research_run.exclusive(winner):
                research_run.bind_run(tmp_path, winner, study)
        publish(src, dst)

    with research_run.exclusive(contender), monkeypatch.context() as context:
        context.setattr(research_run.os, PUBLISH, publish_winner_first)
        with pytest.raises(ValueError):
            research_run.bind_run(tmp_path, contender, study)
    assert json.loads(registry.read_text(encoding="utf-8"))["run_dir"] == str(winner)
    assert (winner / "state" / "run.json").is_file()
    assert not (contender / "state" / "run.json").exists()
    assert not list(registry.parent.glob("*.tmp"))


@pytest.mark.parametrize("damaged", [b"", b'{"run_dir":'])
def test_damaged_registration_is_never_replaced(tmp_path, study, damaged):
    registry = tmp_path / "state" / "study.json"
    registry.parent.mkdir()
    registry.write_bytes(damaged)
    directory = tmp_path / "formal"
    with research_run.exclusive(directory), pytest.raises(ValueError):
        research_run.bind_run(tmp_path, directory, study)
    assert registry.read_bytes() == damaged
    assert not (directory / "state" / "run.json").exists()
