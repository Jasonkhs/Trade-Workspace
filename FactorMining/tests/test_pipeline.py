"""从信号构造至恢复运行的离线回归。所有输出、锁与模拟行情都在 tmp_path。"""

import json
import sys
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from src import llm_clients, orchestrator
from src.data_loader import make_synthetic
from src.orchestrator import Pipeline
from src.state import State


def forbidden(*args, **kwargs):
    pytest.fail("检测到禁止或重复执行的步骤")


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "ROOT", tmp_path)
    monkeypatch.setattr(llm_clients, "os", SimpleNamespace(environ={}))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=forbidden))
    cfg = orchestrator.load_config()
    cfg["data"].update(dir="panel", min_listing_days=1, liquidity_window=1)
    cfg["splits"] = {
        "train": ["2023-01-01", "2023-02-28"],
        "valid": ["2023-03-01", "2023-03-21"],
        "test": ["2023-03-22", "2023-03-31"],
    }
    # 两个独立信号在 t+2 才实现。保留噪声，避免完美排序使 ICIR 无定义。
    rng = np.random.default_rng(32)
    dates = pd.date_range("2023-01-01", periods=90)
    symbols = [f"A{i}" for i in range(20)]
    x, y, noise = rng.normal(size=(3, len(dates), len(symbols)))
    returns = np.zeros_like(x)
    returns[2:] = 0.02 * (x + y + 0.2 * noise)[:-2]
    close = 100 * np.exp(returns.cumsum(axis=0))
    turnover = np.exp(x) * 1e6
    fields = {
        "close": close,
        "quote_volume": turnover,
        "volume": turnover / close,
        "funding_rate": -y * 1e-5,
    }
    panel = tmp_path / "panel"
    panel.mkdir()
    for name, values in fields.items():
        frame = pd.DataFrame(values, index=dates, columns=symbols)
        frame.to_parquet(panel / f"{name}.parquet")
    return cfg


def factor(field, direction="positive", windows=(1,)):
    return {
        "name": field,
        "category": "合成对照",
        "logic": "仅用于验证预先植入的滞后关系",
        "failure_regime": "没有植入信号",
        "formula": f"Mean(${field},W)",
        "fields": [field],
        "direction": direction,
        "windows": list(windows),
    }


def test_mock_runs_real_engine_and_only_keeps_approved_positions(config, monkeypatch):
    config["loop"]["max_total_trials"] = 3
    proposals = [
        factor("quote_volume"),
        factor("funding_rate", "negative"),
        factor("volume", "negative"),  # 方向与植入信号相反，须硬淘汰
    ]
    monkeypatch.setattr(llm_clients, "propose", lambda payload: proposals)
    pipeline = Pipeline(config, mock=True)
    assert pipeline.data["close"].index.max() == pd.Timestamp("2023-03-21")
    pipeline.run(3)
    state = pipeline.state
    assert state.counters["stop_reason"] == "budget_exhausted"
    assert state.counters["n_tried"] == 3 and state.counters["round"] == 1
    assert [r["result"] for r in state.chains] == [
        "accepted",
        "conditional",
        "drop@engine",
    ]
    assert state.chains[-1]["engine_report"]["train"]["rank_ic_mean"] < 0
    assert state.chains[-1]["evaluator_report"] is None
    assert all(entry["mock"] for entry in state.library)
    assert state.library[1]["conditions"] and state.library[1]["sign"] == -1
    assert pipeline.portfolio_report()["n_factors"] == 1
    report = (pipeline.run_dir / "reports" / "factor_library.md").read_text(
        encoding="utf-8"
    )
    assert "Mock" in report and all(item["id"] in report for item in state.chains)
    log = (pipeline.run_dir / "logs" / "llm_calls.jsonl").read_text(encoding="utf-8")
    calls = [json.loads(line) for line in log.splitlines()]
    assert [c["role"] for c in calls] == ["gpt", "deepseek", "deepseek", "glm"]
    assert all(c["mock"] for c in calls)
    assert len(calls[-1]["user"]["candidates"]) == 2
    assert "2023-03-22" not in log

    resumed = Pipeline(config, mock=True)
    resumed.run(1)
    assert resumed.state.counters == state.counters
    assert resumed.portfolio_report() == pipeline.portfolio_report()
    assert len(resumed.state.recent_rounds()) == 1
    with pytest.raises(SystemExit):
        orchestrator.final_test(config, run_dir=resumed.run_dir)


def test_partial_budget_and_only_train_icir_select_the_validated_window(
    config, monkeypatch
):
    config["loop"]["max_total_trials"] = 2
    attempts = []
    monkeypatch.setattr(
        llm_clients,
        "propose",
        lambda payload: [factor("volume", "negative", (1, 2, 5))],
    )
    pipeline = Pipeline(config, mock=True)
    metrics = pipeline.bt.metrics

    def trace(frame, start, end):
        result = metrics(frame, start, end)
        attempts.append((start, frame, result["rank_icir"]))
        return result

    monkeypatch.setattr(pipeline.bt, "metrics", trace)
    pipeline.run_round(1)
    (record,) = pipeline.state.chains
    report = record["engine_report"]
    assert report["attempted_windows"] == [1, 2]
    assert pipeline.state.counters["n_tried"] == 2
    assert [item[0] for item in attempts] == [
        pipeline.tr[0],
        pipeline.tr[0],
        pipeline.va[0],
    ]
    best = 0 if attempts[0][2] >= attempts[1][2] else 1
    assert report["chosen_window"] == best + 1
    pd.testing.assert_frame_equal(attempts[2][1], attempts[best][1])


@pytest.mark.parametrize("stage", ["engine", "glm"])
def test_restart_finishes_pending_round_without_repeating_a_trial(
    config, monkeypatch, stage
):
    config["loop"]["max_total_trials"] = 1
    monkeypatch.setattr(
        llm_clients, "propose", lambda payload: [factor("quote_volume")]
    )
    pipeline = Pipeline(config, mock=True)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    if stage == "engine":
        monkeypatch.setattr(pipeline.engine, "lookahead_check", interrupted)
    else:
        monkeypatch.setattr(pipeline.clients["glm"], "chat_json", interrupted)
    with pytest.raises(KeyboardInterrupt):
        pipeline.run(1)
    persisted = State(pipeline.run_dir / "state")
    assert persisted.counters["round"] == 0 and persisted.counters["n_tried"] == 1
    assert not persisted.library and not persisted.recent_rounds()
    resumed = Pipeline(config, mock=True)
    monkeypatch.setattr(resumed, "evaluate", forbidden)
    for role in ("gpt", "deepseek"):
        monkeypatch.setattr(resumed.clients[role], "chat_json", forbidden)
    resumed.run(1)
    final = resumed.state
    assert final.counters["n_tried"] == 1 and "pending" not in final.counters
    assert final.counters["round"] == 1 and len(final.recent_rounds()) == 1
    assert final.chains[0]["result"] == (
        "drop@interrupted" if stage == "engine" else "accepted"
    )


def test_classic_still_uses_sandbox_and_future_check(config, monkeypatch):
    examples = [
        "import os\ndef compute(data, window): return data['close']",
        "def compute(data, window): return data['close'].shift(-1)",
    ]
    proposals = [{**factor("volume"), "code": code} for code in examples]
    monkeypatch.setattr(llm_clients, "propose", lambda payload: proposals)
    pipeline = Pipeline(config, strategy="classic", mock=True)
    pipeline.run_round(1)
    records = pipeline.state.chains
    assert [row["result"] for row in records] == ["drop@engine", "drop@engine"]
    assert records[0]["engine_report"]["code_verdict"]["fatal"]
    assert not records[1]["engine_report"]["lookahead_check"]["passed"]
    assert not pipeline.state.library


def test_lock_blocks_existing_instances_new_directories_and_holdout_reads(
    config, tmp_path, monkeypatch
):
    pipeline = Pipeline(config, mock=True)
    monkeypatch.setattr(orchestrator, "load_panel", forbidden)
    with pytest.raises(SystemExit):
        Pipeline(config, mock=True, include_test=True)
    with pytest.raises(SystemExit):
        Pipeline(config)  # 没有明确授权不能初始化付费模型
    with pytest.raises(SystemExit):
        orchestrator.final_test({**config, "research_only": True})
    lock = tmp_path / "state" / "test_used.lock"
    lock.parent.mkdir(exist_ok=True)
    lock.write_text("test fixture", encoding="utf-8")
    with pytest.raises(SystemExit):
        pipeline.run(1)
    with pytest.raises(SystemExit):
        pipeline.evaluate(factor("quote_volume"))
    with pytest.raises(SystemExit):
        Pipeline(config, mock=True, run_dir=tmp_path / "alternative")
    with pytest.raises(SystemExit):
        orchestrator.final_test(config, run_dir=tmp_path / "alternative")
    assert lock.read_text(encoding="utf-8") == "test fixture"


def test_stale_instances_and_changed_training_inputs_cannot_reset_budget(
    config, tmp_path, monkeypatch
):
    first, stale = Pipeline(config, mock=True), Pipeline(config, mock=True)
    monkeypatch.setattr(
        llm_clients, "propose", lambda payload: [factor("volume", "negative")]
    )
    first.run_round(1)
    with pytest.raises(ValueError):
        stale.run(1)
    with pytest.raises(ValueError):
        stale.evaluate(factor("quote_volume"))
    path = tmp_path / "panel" / "close.parquet"
    frame = pd.read_parquet(path)
    frame.iloc[-1, 0] *= 100  # 合成的留出段不应进入指纹
    frame.to_parquet(path)
    assert Pipeline(config, mock=True).state.counters["n_tried"] == 1
    frame.iloc[0, 0] *= 2
    frame.to_parquet(path)
    with pytest.raises(ValueError):
        Pipeline(config, mock=True)


@pytest.mark.parametrize(
    "manifest", [None, {"kind": "crypto_pilot", "research_only": True}]
)
def test_synthetic_generator_cannot_overwrite_unmarked_or_pilot_data(
    tmp_path, manifest
):
    panel = tmp_path / "close.parquet"
    panel.write_bytes(b"sentinel")
    marker = tmp_path / "manifest.json"
    if manifest:
        marker.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(FileExistsError):
        make_synthetic(tmp_path, n_symbols=12, periods=20)
    assert panel.read_bytes() == b"sentinel"
    assert marker.exists() == bool(manifest)


def test_synthetic_regeneration_is_offline_only(config, tmp_path, monkeypatch):
    config["data"]["dir"] = "synthetic"
    target = tmp_path / "synthetic"
    for _ in range(2):
        make_synthetic(target, n_symbols=12, start="2023-01-01", periods=90)
    metadata = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert metadata["kind"] == "synthetic" and metadata["research_only"] is True
    monkeypatch.setattr(orchestrator, "get_client", forbidden)
    with pytest.raises(SystemExit):
        Pipeline(config, allow_api=True)
    with pytest.raises(SystemExit):
        orchestrator.final_test(config)
    assert not (tmp_path / "state" / "study.json").exists()
    assert not (tmp_path / "state" / "test_used.lock").exists()


@pytest.mark.parametrize(
    "response",
    [
        '{"verdict": "drop", "verdict": "keep"}',
        '{"details": {"score": 1e999}}',
        '{"score": NaN}',
        '正文 {"verdict": "keep"}',
        '[{"verdict": "keep"}]',
    ],
)
def test_reviews_must_be_unambiguous_json_objects(response):
    with pytest.raises(ValueError):
        llm_clients.extract_json(response)


@pytest.mark.parametrize("segment", ["train", "valid"])
def test_unpriced_exit_is_rejected_and_reported_without_claiming_a_loss(
    config, tmp_path, monkeypatch, segment
):
    panel = tmp_path / "panel"
    close = pd.read_parquet(panel / "close.parquet")
    volume = pd.read_parquet(panel / "quote_volume.parquet")
    start = pd.Timestamp(config["splits"][segment][0])
    chosen = volume.loc[start].idxmax()
    close.at[start + pd.Timedelta(days=2), chosen] = np.nan
    close.to_parquet(panel / "close.parquet")
    monkeypatch.setattr(
        llm_clients, "propose", lambda payload: [factor("quote_volume")]
    )
    pipeline = Pipeline(config, mock=True)
    pipeline.run(1)
    (record,) = pipeline.state.chains
    assert record["result"] == "drop@engine"
    report = record["engine_report"]
    assert report[segment]["net_ann_return"] is None
    assert report[segment]["first_missing_exit"]["symbol"] == chosen
    markdown = (pipeline.run_dir / "reports" / "factor_library.md").read_text(
        encoding="utf-8"
    )
    for text in (" ".join(report["code_verdict"]["reasons"]), markdown):
        assert "无法计算" in text and chosen in text
        assert "nan ≤" not in text.lower() and "亏损" not in text


@pytest.fixture
def wire(config, monkeypatch):
    """保留 LLMClient 的请求、解析、重试与日志，仅在 SDK 边界用内存响应。"""
    calls, delays = [], []
    answers = {
        "gpt": {"factors": [factor("quote_volume")]},
        "deepseek": {
            "factor": "quote_volume",
            "verdict": "keep",
            "code_audit": {"passed": True, "issues": []},
            "reasons": ["已核对已知信号的方向和时间对齐"],
        },
        "glm": {
            "reviews": [
                {
                    "factor": "quote_volume",
                    "verdict": "pass",
                    "critical_issues": ["复核了换手成本与流动性风险"],
                    "required_changes": [],
                }
            ],
            "suggested_constraints": {},
        },
    }
    keys = llm_clients.os.environ
    for role, spec in config["models"].items():
        spec.update(
            model=f"offline-{role}",
            base_url=f"https://{role}.invalid/v1",
            api_key_env=f"TEST_{role}",
        )
        keys[spec["api_key_env"]] = f"fake-secret-{role}"

    def connect(*, api_key, base_url, **options):
        role = api_key.removeprefix("fake-secret-")
        assert base_url == f"https://{role}.invalid/v1"

        def create(*, model, messages, **options):
            assert model == f"offline-{role}"
            calls.append((role, list(messages)))
            answer = answers[role]
            if isinstance(answer, Exception):
                raise answer
            if callable(answer):
                answer = answer(json.loads(messages[1]["content"]))
            text = (
                answer
                if isinstance(answer, str)
                else json.dumps(answer, ensure_ascii=False)
            )
            choice = SimpleNamespace(message=SimpleNamespace(content=text))
            return SimpleNamespace(choices=[choice])

        return SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=connect))
    monkeypatch.setattr(
        llm_clients,
        "time",
        SimpleNamespace(
            sleep=delays.append, strftime=lambda fmt: "2023-01-01 00:00:00"
        ),
    )
    return SimpleNamespace(answers=answers, calls=calls, delays=delays, keys=keys)


def test_three_distinct_clients_exchange_only_role_specific_messages(
    config, wire, tmp_path
):
    pipeline = Pipeline(config, allow_api=True)
    assert all(isinstance(c, llm_clients.LLMClient) for c in pipeline.clients.values())
    pipeline.run(1)
    assert [role for role, _ in wire.calls] == ["gpt", "deepseek", "glm"]
    assert len({msgs[0]["content"] for _, msgs in wire.calls}) == 3
    for _, msgs in wire.calls:
        assert [m["role"] for m in msgs] == ["system", "user"]
        assert "2023-03-22" not in str(msgs)
    gpt, evaluator, risk = [json.loads(msgs[1]["content"]) for _, msgs in wire.calls]
    assert gpt["task"] == "generate" and "engine_report" not in gpt
    assert evaluator["task"] == "evaluate_factor"
    assert evaluator["engine_report"]["code_verdict"]["verdict"] == "keep"
    assert evaluator["factor_proposal"]["formula"] == "Mean($quote_volume,W)"
    assert risk["task"] == "review_candidates" and risk["n_tried_total"] == 1
    (candidate,) = risk["candidates"]
    assert candidate["engine_report"] == evaluator["engine_report"]
    assert candidate["evaluator_report"] == wire.answers["deepseek"]
    assert [e["status"] for e in pipeline.state.library] == ["accepted"]
    log = (tmp_path / "logs" / "llm_calls.jsonl").read_text(encoding="utf-8")
    assert "fake-secret" not in log
    assert [json.loads(line)["role"] for line in log.splitlines()] == [
        "gpt",
        "deepseek",
        "glm",
    ]


@pytest.mark.parametrize("malformed", [True, False])
def test_failed_auditor_cannot_fall_back_or_skip_review(config, wire, malformed):
    valid = wire.answers["deepseek"]
    wire.answers["deepseek"] = (
        '{"verdict":"drop","verdict":"keep"}'
        if malformed
        else OSError("private-request-error")
    )
    pipeline = Pipeline(config, allow_api=True)
    with pytest.raises(RuntimeError, match="deepseek") as error:
        pipeline.run(1)
    assert "private-request-error" not in str(error.value)
    assert [role for role, _ in wire.calls] == ["gpt"] + ["deepseek"] * 3
    assert [len(m) for _, m in wire.calls[1:]] == (
        [2, 4, 6] if malformed else [2, 2, 2]
    )
    assert wire.delays == ([] if malformed else [2, 4])
    pending = State(pipeline.run_dir / "state")
    assert pending.counters["n_tried"] == 1 and pending.counters["round"] == 0
    assert not pending.library
    wire.answers["deepseek"] = valid
    resumed = Pipeline(config, allow_api=True)
    resumed.run(1)
    assert [role for role, _ in wire.calls[4:]] == ["deepseek", "glm"]
    assert resumed.state.counters["n_tried"] == 1 and len(resumed.state.library) == 1


def test_missing_third_client_key_fails_before_first_request(config, wire):
    del wire.keys["TEST_glm"]
    with pytest.raises(RuntimeError, match="TEST_glm"):
        Pipeline(config, allow_api=True)
    assert not wire.calls


def test_final_locks_before_holdout_read_and_excludes_conditional_positions(
    config, wire, tmp_path, monkeypatch
):
    # 此处所有行情来自本文件的合成夹具。正式客户端仍由 wire 在内存中截获。
    wire.answers["gpt"]["factors"].append(factor("funding_rate", "negative"))
    evaluator = wire.answers["deepseek"]
    wire.answers["deepseek"] = lambda payload: {
        **evaluator,
        "factor": payload["factor_proposal"]["name"],
    }
    wire.answers["glm"]["reviews"].append(
        {
            "factor": "funding_rate",
            "verdict": "conditional",
            "critical_issues": ["存在资金费率状态依赖"],
            "required_changes": ["增加状态过滤"],
        }
    )
    folder = tmp_path / "formal"
    pipeline = Pipeline(config, run_dir=folder, allow_api=True)
    pipeline.run(1)
    assert [e["status"] for e in pipeline.state.library] == ["accepted", "conditional"]

    lock = tmp_path / "state" / "test_used.lock"
    assert not lock.exists()
    read = orchestrator.load_panel
    holdout_reads = []

    def guarded_read(cfg, root, include_test=False):
        assert root == tmp_path
        if include_test:
            assert lock.exists()
            holdout_reads.append(root)
        return read(cfg, root, include_test=include_test)

    monkeypatch.setattr(orchestrator, "load_panel", guarded_read)
    monkeypatch.setattr(orchestrator, "get_client", forbidden)
    orchestrator.final_test(config, run_dir=folder)
    path = folder / "reports" / "final_test_report.json"
    result = json.loads(path.read_text(encoding="utf-8"))
    accepted = result["factors"]["quote_volume"]["test"]
    assert result["factors"]["funding_rate"]["status"] == "conditional"
    assert accepted != result["factors"]["funding_rate"]["test"]
    assert result["composite_equal_weight"]["test"] == accepted
    for directory in (folder, tmp_path / "another"):
        with pytest.raises(SystemExit):
            orchestrator.final_test(config, run_dir=directory)
    with pytest.raises(SystemExit):
        pipeline.run(1)
    assert holdout_reads == [tmp_path]


def test_empty_optimization_preserves_parent_without_charging_a_window(
    config, monkeypatch
):
    config["loop"]["patience"] = 3
    requests = []

    def propose(payload):
        requests.append(payload)
        return [factor("quote_volume")] if payload["round"] == 1 else []

    def improve(*args):
        return {
            "factor": "quote_volume",
            "verdict": "improve",
            "code_audit": {"passed": True},
            "reasons": ["减少换手"],
        }

    monkeypatch.setattr(llm_clients, "propose", propose)
    pipeline = Pipeline(config, mock=True)
    monkeypatch.setattr(pipeline.clients["deepseek"], "chat_json", improve)
    pipeline.run(5)
    (parent,) = pipeline.state.chains
    assert pipeline.state.counters["stop_reason"] == "patience"
    assert pipeline.state.counters["n_tried"] == 1
    rewrites = [p["parent"]["id"] for p in requests if p["task"] == "optimize"]
    assert rewrites == [parent["id"], parent["id"]]
    first, second, third = pipeline.state.recent_rounds()
    assert first["trials"] == 1
    for row in (second, third):
        assert row["empty_optimizations"] == [parent["id"]]
        assert row["trials"] == 0


def test_resuming_rejects_partial_rollback_and_changed_review_evidence(
    config, monkeypatch
):
    def generate(payload):
        return (
            [factor("quote_volume")]
            if payload["round"] == 1
            else [factor("volume", "negative")]
        )

    monkeypatch.setattr(llm_clients, "propose", generate)
    pipeline = Pipeline(config, mock=True)
    pipeline.run_round(1)
    state = pipeline.state
    before = {p: p.read_bytes() for p in (state.cnt_p, state.log_p)}
    pipeline.run_round(2)
    assert [r["result"] for r in state.chains] == ["accepted", "drop@engine"]
    assert Pipeline(config, mock=True).state.counters["round"] == 2
    latest = {p: p.read_bytes() for p in before}
    for path, older in before.items():
        path.write_bytes(older)
    with pytest.raises(ValueError):
        Pipeline(config, mock=True)
    for path, data in latest.items():
        path.write_bytes(data)

    altered = deepcopy(state.chains)
    altered[0]["evaluator_report"]["code_audit"]["passed"] = False
    attempted = deepcopy(state.chains)
    attempted[1]["engine_report"]["attempted_windows"] = []
    for path, value in (
        (state.chain_p, altered),
        (state.chain_p, attempted),
        (state.drop_p, []),
        (state.lib_p, [{**state.library[0], "direction": "negative"}]),
    ):
        original = path.read_bytes()
        path.write_text(json.dumps(value), encoding="utf-8")
        with pytest.raises(ValueError):
            Pipeline(config, mock=True)
        path.write_bytes(original)


def test_pending_window_count_cannot_be_reset_after_audit(config, monkeypatch):
    pipeline = Pipeline(config, mock=True)
    monkeypatch.setattr(
        llm_clients, "propose", lambda payload: [factor("quote_volume")]
    )

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(pipeline.clients["glm"], "chat_json", interrupt)
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_round(1)
    state = State(pipeline.run_dir / "state")
    assert state.counters["n_tried"] == 1 and state.counters["pending"]
    state.counters["n_tried"] = 0
    state.save_progress()
    with pytest.raises(ValueError):
        Pipeline(config, mock=True)
