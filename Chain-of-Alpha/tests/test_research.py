"""真实命令行与模型集成测试。所有行情、基准、提案都在临时目录内生成。"""

from __future__ import annotations

import json
import math
import sys
from dataclasses import asdict, replace

import numpy as np
import pandas as pd
import pytest

from chainofalpha.__main__ import main
from chainofalpha.config import Config
from chainofalpha.research import read_market, run


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["chainofalpha", *map(str, args)])
    return main()


def small_market(directory, *, perturb=False):
    """自拟的多股票市场，后 22 个交易日可替换为另一组价格与股票池。"""
    dates = pd.bdate_range("2021-01-04", periods=87).strftime("%Y-%m-%d")
    cfg = Config(
        train_start=dates[0],
        train_end=dates[44],
        valid_end=dates[64],
        test_end=dates[-1],
        horizon=2,
        provider="replay",
        budget=1,
        top_fraction=0.25,
        rounds=20,
        early_stopping=5,
    )
    path = directory / ("changed.csv" if perturb else "own.csv")
    targets = [10 + j for j in range(17)]
    rows = []
    for t, date in enumerate(dates):
        alter = perturb and date > cfg.valid_end
        for j in range(17 if alter else 16):
            previous = targets[j]
            growth = 0.002 * (j - 7) + 0.004 * math.sin(t + j)
            if alter:
                growth = -growth + 0.007
            closing = previous * (1 + growth)
            targets[j] = closing
            row = [
                date,
                f"T{j:02d}",
                previous,
                max(previous, closing),
                min(previous, closing),
                closing,
                1000,
            ]
            if perturb:
                # 模拟未来才可用的新数据。挖掘阶段不可见该字段或新增标的。
                row.append((previous + closing) / 2 if alter else None)
            rows.append(row)
    columns = ["date", "symbol", "open", "high", "low", "close", "volume"]
    if perturb:
        columns.append("vwap")
    pd.DataFrame(rows, columns=columns).to_csv(path, index=False)
    return path, cfg


def replay_file(directory, expression="Div(Sub($close,$open),$open)"):
    path = directory / "candidate.jsonl"
    record = {
        "factor_name": '日内变化<script>"样例"</script>',
        "factor_expression": expression,
        "description": "人工假设 <b>强弱</b>",
    }
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def test_splits_use_only_matured_labels_and_visible_symbols(tmp_path):
    path, cfg = small_market(tmp_path, perturb=True)
    market = read_market(path, cfg, None, mine_only=False)
    fields, returns, universe = market.mining_view(cfg)
    close = fields["close"]
    assert "T16" not in close.columns and "T16" not in universe.columns
    assert "vwap" not in fields and "amount" not in fields
    assert len(returns) == len(close) == 65
    assert returns.index.max() == pd.Timestamp(cfg.valid_end)
    assert returns.iloc[[43, 44, 63, 64]].isna().all().all()
    for t in [0, 42, 45, 62]:
        np.testing.assert_allclose(
            returns.iloc[t], close.iloc[t + 2] / close.iloc[t] - 1
        )


def test_test_only_constituent_with_existing_quotes_and_future_change(tmp_path):
    original, cfg = small_market(tmp_path)
    market = read_market(original, cfg, None, mine_only=False)
    original_fields, original_returns, original_universe = market.mining_view(cfg)
    # 添加一只始终有历史价格、仅测试期才入池的股票。只有它提供成交额。
    # 同时为所有股票在测试期增加 change 字段，历史应继续按相邻收盘差计算。
    rows = pd.read_csv(original, dtype=str)
    candidate = rows.loc[rows["symbol"] == "T05"].copy()
    candidate["symbol"] = "LATE"
    candidate["amount"] = candidate["close"].astype(float) * candidate["volume"].astype(
        float
    )
    combined = pd.concat([rows, candidate], ignore_index=True)
    in_test = combined["date"] > cfg.valid_end
    combined["change"] = np.where(in_test, 0.01, np.nan)
    combined["in_universe"] = ((combined["symbol"] != "LATE") | in_test).astype(int)
    updated = tmp_path / "late_member.csv"
    combined.to_csv(updated, index=False)
    revised = read_market(updated, cfg, None, mine_only=False)
    fields, returns, universe = revised.mining_view(cfg)
    assert revised.fields["close"]["LATE"].notna().all()
    assert fields.keys() == original_fields.keys()
    assert "LATE" not in universe and "amount" not in fields and "vwap" not in fields
    for name in fields:
        pd.testing.assert_frame_equal(fields[name], original_fields[name])
    pd.testing.assert_frame_equal(returns, original_returns)
    pd.testing.assert_frame_equal(universe, original_universe)
    # 首个测试日即可用前一交易日价格计算滞后特征，新成分不应被永久删除。
    output = tmp_path / "late_result"
    reply = replay_file(tmp_path, "Div(Delta($close,1), Ref($close,1))")
    result = run(updated, cfg, output, replay_path=reply)
    assert result["status"] == "ok"
    assert pd.read_csv(output / "predictions.csv")["LATE"].notna().all()


@pytest.mark.parametrize("segment", ["train", "valid", "test"])
@pytest.mark.parametrize("cause", ["membership", "volume"])
def test_empty_segment_is_rejected_before_any_model_request(
    monkeypatch, tmp_path, segment, cause
):
    source, cfg = small_market(tmp_path)
    rows = pd.read_csv(source)
    dates = rows["date"]
    excluded = {
        "train": dates <= cfg.train_end,
        "valid": (dates > cfg.train_end) & (dates <= cfg.valid_end),
        "test": dates > cfg.valid_end,
    }[segment]
    if cause == "membership":
        rows["in_universe"] = (~excluded).astype(int)
    else:
        rows.loc[excluded, "volume"] = 0
    rows.to_csv(source, index=False)

    def forbid_api(*args, **kwargs):
        pytest.fail("应在构造可能计费的模型之前发现空数据段")

    monkeypatch.setattr("chainofalpha.research.ChatModel", forbid_api)
    with pytest.raises(ValueError):
        run(source, replace(cfg, provider="openai"), tmp_path / "full", allow_api=True)
    if segment == "test":
        # 只做挖掘可以不提供可用的测试行情。
        result = run(
            source,
            cfg,
            tmp_path / "mined",
            mine_only=True,
            replay_path=replay_file(tmp_path),
        )
        assert result["status"] == "mined"


def test_holdout_prices_and_membership_cannot_change_mining_or_model(tmp_path):
    original, cfg = small_market(tmp_path)
    changed, _ = small_market(tmp_path, perturb=True)
    reply = replay_file(tmp_path)
    old = tmp_path / "base"
    new = tmp_path / "perturbed"
    first = run(original, cfg, old, replay_path=reply)
    second = run(changed, cfg, new, replay_path=reply)
    assert first["status"] == second["status"] == "ok"
    assert first["test"]["excess_ir"] is None
    report = (old / "report.html").read_text(encoding="utf-8")
    assert "未提供基准" in report
    assert "<script" not in report.lower()
    assert "&lt;script&gt;&quot;样例&quot;&lt;/script&gt;" in report
    assert "&lt;b&gt;强弱&lt;/b&gt;" in report
    assert "累计超额收益" not in report
    assert first["test"]["periods"] == 21
    assert first["test"]["final_nav"] != pytest.approx(second["test"]["final_nav"])
    details = first["model"]
    assert details["train_rows"] == (45 - cfg.horizon) * 16
    assert details["valid_rows"] == (20 - cfg.horizon) * 16
    assert details["predicted_rows"] == 22 * 16
    for key, value in {
        "metric": "l2",
        "num_leaves": 24,
        "max_depth": 8,
        "learning_rate": 0.005,
        "lambda_l1": 0.1,
        "lambda_l2": 0.1,
    }.items():
        assert details["params"][key] == value
    validation = pd.read_csv(old / "validation.csv")
    assert list(validation["round"]) == [10, 20]
    assert (
        details["best_iteration"]
        == validation.loc[validation["valid_mse"].idxmin(), "round"]
    )
    for name in ["history.jsonl", "selected.json", "model.txt"]:
        assert (old / name).read_bytes() == (new / name).read_bytes(), name
    assert (
        read_json(old / "manifest.json")["data_sha256"]
        != read_json(new / "manifest.json")["data_sha256"]
    )
    preserved = (old / "config.json").read_bytes()
    with pytest.raises(ValueError):
        run(original, replace(cfg, budget=8), old, replay_path=reply)
    assert (old / "config.json").read_bytes() == preserved


def test_not_enough_training_names_fails_before_provider_is_created(tmp_path):
    path, cfg = small_market(tmp_path, perturb=True)
    limited = pd.read_csv(path)
    limited["in_universe"] = (
        limited["symbol"].isin(["T00", "T01"]) | (limited["date"] > cfg.valid_end)
    ).astype(int)
    limited.to_csv(path, index=False)
    market = read_market(path, cfg, None, mine_only=True)
    with pytest.raises(ValueError):
        market.mining_view(cfg)


def test_demo_cli_replay_with_separate_benchmark(monkeypatch, tmp_path):
    demo = tmp_path / "demo"
    assert cli(monkeypatch, "demo", "--output", demo) == 0
    summary = read_json(demo / "summary.json")
    assert summary["data_source"] == "synthetic_demo"
    assert summary["status"] == "ok"
    assert summary["provider"] == "offline"
    assert summary["attempted"] > 0 and summary["selected"] > 0
    report = (demo / "report.html").read_text(encoding="utf-8")
    for phrase in ("合成行情", "离线模板", "净值", "累计超额", "RankIC"):
        assert phrase in report
    assert report.count("<svg") >= 2
    assert "<script" not in report.lower()
    selected = read_json(demo / "selected.json")
    assert len(selected) == summary["selected"]
    assert all(item["accepted"] for item in selected)
    assert all(row["metrics"]["diversity"] >= 0.2 for row in selected)

    # 将指数另存为 date,close。价格字符串原样写回，避免解析再序列化改变小数末位。
    combined = pd.read_csv(demo / "market.csv", dtype=str)
    benchmark = combined[["date", "benchmark_close"]].drop_duplicates()
    index_path = tmp_path / "index.csv"
    benchmark.rename(columns={"benchmark_close": "close"}).to_csv(
        index_path, index=False
    )
    own = tmp_path / "own.csv"
    combined.drop(columns="benchmark_close").to_csv(own, index=False)
    repeated = tmp_path / "own_run"
    assert (
        cli(
            monkeypatch,
            "run",
            "--data",
            own,
            "--config",
            demo / "config.json",
            "--benchmark",
            index_path,
            "--replay",
            demo / "history.jsonl",
            "--output",
            repeated,
        )
        == 0
    )
    replay = read_json(repeated / "summary.json")
    assert replay["provider"] == "replay"
    assert replay["test"] == pytest.approx(summary["test"])
    ledger = pd.read_csv(repeated / "daily.csv")
    assert np.prod(1 + ledger["net_return"]) == pytest.approx(
        replay["test"]["final_nav"]
    )
    assert ledger["excess_return"].mean() * 252 == pytest.approx(
        replay["test"]["excess_annualized_return"]
    )
    scores = pd.read_csv(repeated / "predictions.csv")
    assert scores["date"].min() > read_json(demo / "config.json")["valid_end"]
    assert len(scores) == len(ledger) + 1
    # 重用原目录不能覆盖原有结果。
    assert cli(monkeypatch, "demo", "--output", demo) != 0
    assert read_json(demo / "summary.json") == summary


def test_empty_pool_and_explicit_mining_only(monkeypatch, tmp_path):
    own, cfg = small_market(tmp_path)
    config = tmp_path / "custom.json"
    config.write_text(json.dumps(asdict(cfg)), encoding="utf-8")
    args = ["run", "--data", own, "--config", config, "--replay"]
    empty = tmp_path / "empty"
    assert (
        cli(
            monkeypatch,
            *args,
            replay_file(tmp_path, "Ref($close,-1)"),
            "--output",
            empty,
        )
        == 0
    )
    assert read_json(empty / "summary.json")["status"] == "no_factors"
    assert read_json(empty / "selected.json") == []
    assert "没有因子通过" in (empty / "report.html").read_text(encoding="utf-8")
    only = tmp_path / "mine"
    assert (
        cli(monkeypatch, *args, replay_file(tmp_path), "--mine-only", "--output", only)
        == 0
    )
    result = read_json(only / "summary.json")
    assert result["status"] == "mined" and result["test"] is None
    assert "仅挖掘" in (only / "report.html").read_text(encoding="utf-8")
    for directory in [empty, only]:
        assert not (directory / "model.txt").exists()
        assert not (directory / "daily.csv").exists()


def test_repeated_trials_and_safe_resume(tmp_path):
    own, cfg = small_market(tmp_path)
    cfg = replace(cfg, provider="offline", budget=3, strategy="generation", runs=3)
    trial = tmp_path / "trials"
    result = run(own, cfg, trial, mine_only=True)
    assert [entry["seed"] for entry in result["runs"]] == [
        cfg.seed + i for i in range(3)
    ]
    assert result["mean_test"] is None
    previous = trial / "run_01"
    longer = replace(cfg, runs=1, budget=5)
    fresh, resumed = tmp_path / "fresh", tmp_path / "resumed"
    run(own, longer, fresh, mine_only=True)
    run(own, longer, resumed, mine_only=True, resume_from=previous)
    assert (fresh / "history.jsonl").read_bytes() == (
        resumed / "history.jsonl"
    ).read_bytes()
    with pytest.raises(ValueError):
        run(
            own,
            replace(longer, horizon=3),
            tmp_path / "mismatch",
            mine_only=True,
            resume_from=previous,
        )
    with pytest.raises(ValueError):
        run(
            own,
            replace(longer, budget=2),
            tmp_path / "shortened",
            mine_only=True,
            resume_from=previous,
        )
    # 修改临时样本的研究记录，即使仍是合法的 JSON，也不能继续使用。
    log = previous / "history.jsonl"
    assert "history_sha256" in read_json(previous / "manifest.json")
    lines = log.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["factor_expression"] = "$open"
    lines[0] = json.dumps(first)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        run(own, longer, tmp_path / "changed", mine_only=True, resume_from=previous)


def test_three_runs_report_the_arithmetic_mean_without_substituting_a_benchmark(
    tmp_path,
):
    own, cfg = small_market(tmp_path)
    cfg = replace(cfg, provider="offline", strategy="dual", runs=3, budget=3)
    folder = tmp_path / "full"
    aggregate = run(own, cfg, folder)
    individual = [
        read_json(folder / f"run_{i:02d}" / "summary.json") for i in range(1, 4)
    ]
    assert all(item["status"] == "ok" for item in individual)
    for key in ("ic", "rank_ic", "annualized_return", "ir"):
        expected = sum(item["test"][key] for item in individual) / 3
        assert aggregate["mean_test"][key] == pytest.approx(expected)
    assert aggregate["mean_test"]["excess_annualized_return"] is None
