"""日期隔离、挖掘、模型合成与结果导出。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np
import pandas as pd

from .artifacts import clean, save_json
from .backtest import backtest, return_metrics
from .config import Config, load_config
from .data import forward_returns, load_benchmark, load_inputs
from .metrics import daily_ic, summarize_ic
from .mining import mine, select
from .offline import Offline
from .providers import ChatModel, Replay
from .report import write_report


@dataclass
class Market:
    fields: dict[str, pd.DataFrame]
    universe: pd.DataFrame
    benchmark: pd.Series | None

    def mining_view(self, config: Config):
        """完全移除样本外日期、样本外才出现的代码和可选字段。"""
        # 动态成分文件可能带有未来才入池股票的历史报价。仅保留研究期内
        # 曾经在池的代码，但不按天删除其入池前的滚动窗口预热行情。
        known = self.universe.loc[: config.valid_end]
        columns = known.columns[known.any(axis=0)].sort_values()
        if len(columns) < 3:
            raise ValueError("训练和验证期缺少三只可用于截面相关分析的股票")
        fields = {}
        for name, prices in self.fields.items():
            frame = prices.loc[: config.valid_end, columns]
            if frame.notna().any().any():
                fields[name] = frame
        universe = known.loc[:, columns]
        train = fields["close"].loc[: config.train_end]
        valid = fields["close"].iloc[len(train) :]
        if min(len(train), len(valid)) <= config.horizon:
            raise ValueError("训练期和验证期分别须长于预测窗口，请核对日期及 horizon")
        # 两边分别位移，禁止训练标签引用验证行情、验证标签引用测试行情。
        returns = pd.concat(
            [
                forward_returns(train, config.horizon),
                forward_returns(valid, config.horizon),
            ]
        )
        pairs = (universe & returns.notna()).sum(axis=1)
        if not (pairs.iloc[: len(train)] >= 3).any():
            raise ValueError("训练期至少一天须有三只可用股票且收益标签已成熟")
        if not (pairs.iloc[len(train) :] >= 3).any():
            raise ValueError("验证期至少一天须有三只可用股票且收益标签已成熟")
        return fields, returns, universe


def read_market(
    data: Path,
    config: Config,
    benchmark_path: Path | None,
    *,
    mine_only: bool,
) -> Market:
    fields, benchmark, universe = load_inputs(data)
    if benchmark_path is not None:
        if benchmark is not None:
            raise ValueError("行情已内含 benchmark_close，不能同时用 --benchmark")
        benchmark = load_benchmark(benchmark_path)
    end = config.valid_end if mine_only else config.test_end
    fields = {
        name: frame.loc[config.train_start : end] for name, frame in fields.items()
    }
    close = fields["close"]
    if close.empty or len(close.columns) < 3:
        raise ValueError("日期范围内至少需要三只股票才能计算每日相关性")
    universe = (
        universe.loc[config.train_start : end] & (fields["volume"] > 0) & close.notna()
    )
    if not mine_only:
        test_dates = close.index[close.index > pd.Timestamp(config.valid_end)]
        if len(test_dates) <= config.horizon:
            raise ValueError("测试期须长于预测窗口，若仅挖掘请指定 --mine-only")
        if not universe.loc[test_dates].any().any():
            raise ValueError("测试期没有可用成分股，请检查股票池和交易量")
        if benchmark is not None and benchmark.reindex(test_dates).isna().any():
            raise ValueError("基准缺少测试日收盘价，不能报告可比的超额收益")
    return Market(fields, universe, benchmark)


def _provider(
    config: Config,
    allow_api: bool,
    replay_path: Path | None,
    resume_from: Path | None,
    manifest: dict,
):
    if config.provider == "openai":
        provider = ChatModel(config, allow_api=allow_api)
        # 禁止把旧链的反馈悄悄交给切换后的服务，不把完整地址或密钥写入研究档案。
        manifest["endpoint_sha256"] = hashlib.sha256(provider.url.encode()).hexdigest()
    elif config.provider == "replay":
        if replay_path is None or resume_from is not None:
            raise ValueError("回放模式须提供 --replay 文件且不能使用 --resume-from")
        return Replay(replay_path)
    else:
        provider = Offline(config.seed)
    if resume_from is not None:
        previous = load_config(resume_from / "config.json")
        old = json.loads((resume_from / "manifest.json").read_text(encoding="utf-8"))
        if (
            not isinstance(old, dict)
            or previous.budget > config.budget
            or previous != replace(config, budget=previous.budget)
            or manifest["data_sha256"] != old.get("data_sha256")
            or manifest["benchmark_sha256"] != old.get("benchmark_sha256")
            or manifest.get("endpoint_sha256") != old.get("endpoint_sha256")
        ):
            raise ValueError("续跑要求同一输入、模型地址和单轮配置，仅可增加预算")
        history = resume_from / "history.jsonl"
        if "history_sha256" in old and _sha256(history) != old["history_sha256"]:
            raise ValueError("原运行记录校验失败，无法安全续跑")
        if old.get("data_source") == "synthetic_demo":
            manifest["data_source"] = "synthetic_demo"
        return Replay(history, continuation=provider)
    return provider


def _evaluate(
    market: Market, scores: pd.DataFrame, config: Config, output: Path
) -> tuple[dict, pd.DataFrame]:
    close = market.fields["close"].loc[scores.index]
    test_returns = forward_returns(close, config.horizon)
    correlations = daily_ic(scores, test_returns)
    ledger, weights = backtest(
        scores,
        close,
        config,
        benchmark=market.benchmark,
        volume=market.fields["volume"].loc[scores.index],
        universe=market.universe.loc[scores.index],
    )
    for filename, frame in (
        ("predictions", scores),
        ("daily_ic", correlations),
        ("daily", ledger),
        ("weights", weights),
    ):
        frame.to_csv(output / f"{filename}.csv", index_label="date")
    excess = (
        return_metrics(ledger["excess_return"], config.annual_days)
        if market.benchmark is not None
        else {}
    )
    metrics = {
        **summarize_ic(correlations),
        "valid_days": int(correlations["rank_ic"].count()),
        **return_metrics(ledger["net_return"], config.annual_days),
        "excess_annualized_return": excess.get("annualized_return"),
        "excess_ir": excess.get("ir"),
        "periods": len(ledger),
        "final_nav": float(ledger["nav"].iloc[-1]),
        "unpriced_days": int((ledger["unpriced"] > 0).sum()),
        "cash_exit_days": int((ledger["cash_exit"] > 0).sum()),
    }
    return metrics, ledger


def _one_run(
    market: Market,
    config: Config,
    output: Path,
    manifest: dict,
    *,
    allow_api: bool,
    replay_path: Path | None,
    resume_from: Path | None,
    mine_only: bool,
) -> dict:
    fields, returns, universe = market.mining_view(config)
    manifest = manifest.copy()
    provider = _provider(config, allow_api, replay_path, resume_from, manifest)
    output.mkdir(parents=True, exist_ok=True)
    save_json(output / "config.json", asdict(config))
    save_json(output / "manifest.json", manifest)
    history = mine(fields, returns, config, provider, output, universe)
    manifest["history_sha256"] = _sha256(output / "history.jsonl")
    save_json(output / "manifest.json", manifest)
    selected = select(history, config)
    save_json(output / "selected.json", selected)
    summary = {
        "status": "no_factors" if not selected else "mined",
        "provider": config.provider,
        "strategy": config.strategy,
        "seed": config.seed,
        "data_source": manifest["data_source"],
        "benchmark": market.benchmark is not None,
        "attempted": len(history),
        "accepted": sum(row["accepted"] for row in history),
        "selected": len(selected),
        "test": None,
    }
    ledger = None
    start = None
    if selected and not mine_only:
        from .model import fit_predict

        scores, details = fit_predict(
            fields,
            returns,
            universe,
            market.fields,
            market.universe,
            selected,
            config,
            output,
        )
        summary["model"] = details
        start = scores.index[0]
        summary["test"], ledger = _evaluate(market, scores, config, output)
        summary["status"] = "ok"
    save_json(output / "summary.json", summary)
    write_report(output, config, summary, history, selected, ledger=ledger, start=start)
    return clean(summary)


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def run(
    data: Path,
    config: Config,
    output: Path,
    *,
    benchmark: Path | None = None,
    mine_only: bool = False,
    allow_api: bool = False,
    replay_path: Path | None = None,
    resume_from: Path | None = None,
    synthetic: bool = False,
) -> dict:
    # 命令行和直接导入运行时都不覆盖先前结果。demo 只允许刚生成的输入文件。
    if output.exists() and (
        not output.is_dir()
        or any(not synthetic or item != data for item in output.iterdir())
    ):
        raise ValueError("输出路径非空，请使用新目录")
    if config.runs > 1 and (resume_from is not None or config.provider == "replay"):
        raise ValueError("续跑与回放针对单个实验，请指定 --runs 1")
    if allow_api and config.provider != "openai":
        raise ValueError("只有 provider=openai 才可使用 --allow-api")
    manifest = {
        "data_source": "synthetic_demo" if synthetic else "input_csv",
        "data_sha256": _sha256(data),
        "benchmark_sha256": _sha256(benchmark) if benchmark else None,
        "mine_only": mine_only,
    }
    market = read_market(data, config, benchmark, mine_only=mine_only)
    options = {
        "allow_api": allow_api,
        "replay_path": replay_path,
        "resume_from": resume_from,
        "mine_only": mine_only,
    }
    if config.runs == 1:
        return _one_run(market, config, output, manifest, **options)
    output.mkdir(parents=True, exist_ok=True)
    save_json(output / "config.json", asdict(config))
    runs = []
    for index in range(config.runs):
        single = replace(config, seed=config.seed + index, runs=1)
        result = _one_run(
            market, single, output / f"run_{index + 1:02d}", manifest, **options
        )
        runs.append(result)
    # 不允许从三轮中只挑有利或恰好入池的一轮汇报。
    means = None
    if all(result["status"] == "ok" for result in runs):
        means = {}
        for metric in (
            "ic",
            "rank_ic",
            "icir",
            "rank_icir",
            "annualized_return",
            "ir",
            "excess_annualized_return",
            "excess_ir",
        ):
            values = [result["test"][metric] for result in runs]
            means[metric] = None if None in values else float(np.mean(values))
    aggregate = {"runs": runs, "mean_test": means}
    save_json(output / "summary.json", aggregate)
    return aggregate
