"""BTC/USDT 现货小时线研究。开发期选参和独立终审使用分开的输入文件。"""

import argparse
from contextlib import closing
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import statistics

import numpy as np
import pandas as pd

from backtest.backtest_engine import run_signal_backtest
from backtest.data_loader import REQUIRED, clean_ohlcv_frame
from backtest.study_metrics import audit_metrics, daily_sharpe
from backtest.walk_forward import walk_forward_splits
from strategies.trend_following import generate_daily_regime_signals, generate_signals

HOUR = 3_600_000
STRATEGIES = {"ema": generate_signals, "daily_regime": generate_daily_regime_signals}
GRID = [(fast, slow) for fast in (6, 12, 18) for slow in (36, 48)]
REPLAY_COLUMNS = REQUIRED + ["signal", "position", "execution_cost", "equity_curve"]


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fingerprint():
    root = Path(__file__).resolve().parents[1]
    sources = [
        "backtest/study.py",
        "backtest/study_metrics.py",
        "backtest/backtest_engine.py",
        "backtest/walk_forward.py",
        "backtest/data_loader.py",
        "backtest/research_report.py",
        "strategies/trend_following.py",
        "indicators/trend.py",
        "indicators/technical/indicators.py",
    ]
    return {
        "numpy": np.__version__,
        "pandas": pd.__version__,
        "files": {name: _digest(root / name) for name in sources},
    }


def _write(path, payload):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)


def _load(path, min_days):
    if path.suffix.lower() != ".csv":
        raise ValueError("只接受 BTC/USDT 现货小时 CSV")
    raw = path.read_bytes()
    bars = clean_ohlcv_frame(
        pd.read_csv(BytesIO(raw)), expected_interval_ms=HOUR, require_contiguous=True
    )[REQUIRED]
    if len(bars) < min_days * 24 or bars.ts.iat[0] % HOUR:
        raise ValueError(f"至少需要 {min_days} 天连续、对齐 UTC 整点的行情")
    return bars, {
        "csv": str(path.resolve()),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "start": int(bars.ts.iat[0]),
        "end": int(bars.ts.iat[-1]),
    }


def _verify_registered(run, digest):
    db = run.parent / ".study.sqlite3"
    if not db.is_file():
        raise ValueError("原研究登记簿缺失")
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT frozen_hash FROM studies WHERE run=? AND phase='develop'",
            (str(run),),
        ).fetchone()
        if row != (digest,):
            raise ValueError("冻结文件与登记簿不一致")


def _register(run, phase, source, frozen_hash=None):
    # 同一研究根目录共享登记簿。用区间而非文件名识别重叠，避免换目录、重编码或截取后复用。
    db = run.parent / ".study.sqlite3"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS studies (
            run TEXT, phase TEXT, start INTEGER, end INTEGER, sha256 TEXT, frozen_hash TEXT,
            PRIMARY KEY (run, phase))""")
        conflict = conn.execute(
            """SELECT 1 FROM studies WHERE start<=? AND end>=?
               AND (?='final' OR phase='final') LIMIT 1""",
            (source["end"], source["start"], phase),
        ).fetchone()
        if conflict:
            raise ValueError("与已使用的研究或终审区间重叠")
        conn.execute(
            "INSERT INTO studies VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(run),
                phase,
                source["start"],
                source["end"],
                source["sha256"],
                frozen_hash,
            ),
        )


def _signals(bars, strategy, params):
    signal = STRATEGIES[strategy](bars, **params).signal
    if not signal.index.equals(bars.index) or not signal.isin([-1, 0, 1]).all():
        raise ValueError("信号索引或方向不合法")
    return signal.clip(lower=0)


def _checked_signal(bars, strategy, params, cuts):
    # 只比较原始信号。回放窗口的收尾平仓指令是预先安排的，不参与因果性检查。
    full = _signals(bars, strategy, params)
    for cut in cuts:
        prefix = _signals(bars.iloc[:cut], strategy, params)
        if not full.iloc[:cut].equals(prefix):
            raise ValueError(f"截断至第 {cut} 根后，历史信号发生改变")
    return full


def _replay(bars, signal, fee, delay=0):
    window = bars.copy()
    target = signal.loc[bars.index].shift(delay, fill_value=0)
    # 开头留两根空仓，倒数第三根收盘发出清仓指令，下一开盘成交并扣费。
    target.iloc[:2] = 0
    target.iloc[-3:] = 0
    window["signal"] = target
    result = run_signal_backtest(
        window, fee_pct=fee, entry_slippage_pct=0, exit_slippage_pct=0
    )
    if (result.equity_curve <= 0).any() or not np.isfinite(result.equity_curve).all():
        raise ValueError("策略净值非正或非有限")
    return result


def _summary(frame):
    return {
        "daily_sharpe": daily_sharpe(frame),
        "total_return": float(frame.equity_curve.iat[-1] - 1),
        "entries": int((frame.position.diff() > 0).sum()),
    }


def _trial(bars, signal, params, fee, splits):
    folds, validations = [], []
    for train, valid in splits:
        training = _summary(_replay(bars.iloc[train], signal, fee))
        validation = _replay(bars.iloc[valid], signal, fee)
        validations.append(validation)
        metrics = _summary(validation)
        ts, vs = training["daily_sharpe"], metrics["daily_sharpe"]
        # 统一使用日夏普，惩罚训练到验证的退化。没有交易或波动的折不参与排名。
        score = None if ts is None or vs is None else vs - 0.5 * max(ts - vs, 0)
        folds.append({"train": training, "validation": metrics, "score": score})
    joined = pd.concat(validations, ignore_index=True)
    joined["equity_curve"] = (1 + joined.net_return).cumprod()
    scores = [fold["score"] for fold in folds]
    return {
        "params": params,
        "folds": folds,
        "validation": _summary(joined),
        "score": statistics.median(scores) if None not in scores else None,
    }, joined


def _save(directory, phase, source, strategy, params, fee, bars, signal, report):
    baseline = _replay(bars, signal, fee)
    baseline[REPLAY_COLUMNS].to_csv(directory / "replay.csv", index=False, mode="x")
    report.update(
        {
            "phase": phase,
            "replay": audit_metrics(baseline),
            "cost_x2": _summary(_replay(bars, signal, fee * 2)),
            "delay_plus_one_hour": _summary(_replay(bars, signal, fee, delay=1)),
        }
    )
    _write(directory / "report.json", report)
    frozen = {
        "phase": phase,
        "source": source,
        "strategy": strategy,
        "params": params,
        "fee": fee,
        "slippage": 0,
        "funding": 0,
        "instrument": "BTC/USDT",
        "interval_ms": HOUR,
        "code": _fingerprint(),
        "replay_sha256": _digest(directory / "replay.csv"),
        "report_sha256": _digest(directory / "report.json"),
    }
    if phase == "develop":
        frozen["trials_sha256"] = _digest(directory / "trials.json")
    _write(directory / "frozen.json", frozen)
    return frozen


def develop(csv, run_dir, strategy="ema", fee=0.0006):
    """只读取开发数据。滚动折是参与选参的验证数据，不能视为独立测试。"""
    run = Path(run_dir).resolve()
    if strategy not in STRATEGIES or not 0 <= fee < 0.5:
        raise ValueError("策略或单边费率无效")
    if run.exists():
        raise FileExistsError(run)
    bars, source = _load(Path(csv), 730 if strategy == "daily_regime" else 30)
    run.mkdir(parents=True, exist_ok=False)
    _register(run, "develop", source)
    width = len(bars) // 6
    splits = list(walk_forward_splits(len(bars), len(bars) - 3 * width, width))
    cuts = [valid.start for _, valid in splits] + [len(bars) - 1]
    trials = []
    best = None
    for fast, slow in GRID:
        params = {"fast": fast, "slow": slow}
        signal = _checked_signal(bars, strategy, params, cuts)
        trial, validation = _trial(bars, signal, params, fee, splits)
        trials.append(trial)
        if trial["score"] is not None and (
            best is None or trial["score"] > best["score"]
        ):
            best, chosen, selected_validation = trial, signal, validation
    _write(run / "trials.json", trials)
    if best is None:
        raise ValueError("无可评分候选，详见 trials.json")
    sharpes = [trial["validation"]["daily_sharpe"] for trial in trials]
    report = {
        "description": "全开发期回放和滚动验证均已参与研究，不属于独立测试。",
        "selection": "三折日夏普扣除训练到验证退化一半，按中位数排序，并列取首组",
        "splits": [
            {"train": [t.start, t.stop], "validation": [v.start, v.stop]}
            for t, v in splits
        ],
        "causality_prefix_lengths": cuts,
        "trial_count": len(trials),
        "validation": audit_metrics(
            selected_validation, trials=sharpes if None not in sharpes else None
        ),
        "selected": best,
    }
    frozen = _save(
        run, "develop", source, strategy, best["params"], fee, bars, chosen, report
    )
    with closing(sqlite3.connect(run.parent / ".study.sqlite3")) as conn, conn:
        conn.execute(
            "UPDATE studies SET frozen_hash=? WHERE run=? AND phase='develop'",
            (_digest(run / "frozen.json"), str(run)),
        )
    return frozen


def final(csv, run_dir):
    """按冻结策略做一次独立回放。终审开始后即占用区间，执行失败也不重做。"""
    run = Path(run_dir).resolve()
    directory = run / "final"
    if directory.exists():
        raise FileExistsError("本次研究已经开始终审")
    frozen_raw = (run / "frozen.json").read_bytes()
    digest = hashlib.sha256(frozen_raw).hexdigest()
    _verify_registered(run, digest)
    frozen = json.loads(frozen_raw)
    if frozen["phase"] != "develop" or frozen["code"] != _fingerprint():
        raise ValueError("冻结代码或依赖已变更")
    for stem, suffix in (("trials", "json"), ("report", "json"), ("replay", "csv")):
        if _digest(run / f"{stem}.{suffix}") != frozen[f"{stem}_sha256"]:
            raise ValueError(f"{stem} 已被修改")
    history, original = _load(Path(frozen["source"]["csv"]), 30)
    if original != frozen["source"]:
        raise ValueError("开发数据已变更")
    bars, source = _load(Path(csv), 10)
    if source["start"] != original["end"] + HOUR:
        raise ValueError("终审数据必须紧接开发期且无重叠")
    _register(run, "final", source, digest)
    directory.mkdir()
    history_and_test = pd.concat([history, bars], ignore_index=True)
    strategy, params = frozen["strategy"], frozen["params"]
    cuts = [len(history), len(history) + len(bars) // 2, len(history_and_test) - 1]
    signal = _checked_signal(history_and_test, strategy, params, cuts)
    report = {
        "development_sha256": digest,
        "causality_prefix_lengths": cuts,
        "description": "只复核冻结参数，开发历史用于指标预热，测试开始时空仓。",
    }
    return _save(
        directory,
        "final",
        source,
        strategy,
        params,
        frozen["fee"],
        history_and_test.iloc[len(history) :],
        signal,
        report,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="phase", required=True)
    study = actions.add_parser("develop")
    study.add_argument("--strategy", choices=STRATEGIES, default="ema")
    study.add_argument("--fee", type=float, default=0.0006)
    for action in (study, actions.add_parser("final")):
        action.add_argument("--csv", type=Path, required=True)
        action.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args()
    if args.phase == "develop":
        result = develop(args.csv, args.run_dir, args.strategy, args.fee)
    else:
        result = final(args.csv, args.run_dir)
    print(
        result["phase"], result["strategy"], result["params"], result["replay_sha256"]
    )


if __name__ == "__main__":
    main()
