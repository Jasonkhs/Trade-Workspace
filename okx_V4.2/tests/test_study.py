"""离线研究的窗口、费用、完整性与独立终审。"""

import hashlib
import json

import numpy as np
import pandas as pd
import pytest

from backtest import study


def _bars(rows):
    i = np.arange(rows)
    price = 100 + 8 * np.sin(i / 11) + np.sin(i / 7)
    return pd.DataFrame(
        {
            "ts": 1_704_067_200_000 + i * study.HOUR,
            "volume": 10,
            "open": price,
            "close": price,
            "high": price + 1,
            "low": price - 1,
        }
    )


@pytest.fixture
def experiment(tmp_path):
    bars = _bars(1100)
    dev, test = tmp_path / "dev.csv", tmp_path / "test.csv"
    bars.iloc[:820].to_csv(dev, index=False)
    bars.iloc[820:].to_csv(test, index=False)
    run = tmp_path / "run"
    study.develop(dev, run)
    return dev, test, run


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_replay_next_open_and_fee():
    bars = _bars(9)
    bars["open"] = [100, 100, 100, 100, 110, 121, 121, 121, 121]
    result = study._replay(bars, pd.Series(1, index=bars.index), 0.001)
    assert result.position.tolist() == [0, 0, 0, 1, 1, 1, 1, 0, 0]
    assert result.execution_cost.sum() == pytest.approx(0.002)
    assert result.equity_curve.iat[-1] == pytest.approx(1.21 * 0.999**2)


def test_freeze_and_one_shot(experiment):
    dev, test, run = experiment
    frozen = _json(run / "frozen.json")
    trials = _json(run / "trials.json")
    assert len(trials) == 6
    report = _json(run / "report.json")
    assert len(report["splits"]) == 3
    assert all(s["train"][1] == s["validation"][0] for s in report["splits"])
    assert report["validation"]["dsr_trials"] == 6
    assert report["cost_x2"]["total_return"] < report["replay"]["total_return"]
    assert report["selected"] == max(trials, key=lambda trial: trial["score"])
    assert (
        frozen["replay_sha256"]
        == hashlib.sha256((run / "replay.csv").read_bytes()).hexdigest()
    )
    with pytest.raises(FileExistsError):
        study.develop(dev, run)
    with pytest.raises(ValueError, match="重叠"):
        study.final(dev, run)
    result = study.final(test, run)
    assert result["params"] == frozen["params"]
    assert result["source"]["start"] == frozen["source"]["end"] + study.HOUR
    assert len(pd.read_csv(run / "final" / "replay.csv")) == 280
    assert _json(run / "final" / "report.json")["replay"]["dsr_trials"] == 0
    with pytest.raises(FileExistsError):
        study.final(test, run)
    other = run.parent / "other"
    study.develop(dev, other)
    with pytest.raises(ValueError, match="重叠"):
        study.final(test, other)
    all_bars = run.parent / "all.csv"
    _bars(1100).to_csv(all_bars, index=False)
    with pytest.raises(ValueError, match="重叠"):
        study.develop(all_bars, run.parent / "again")


def test_freeze_integrity(experiment, monkeypatch):
    dev, test, run = experiment
    for path in (
        dev,
        run / "trials.json",
        run / "frozen.json",
        run / "report.json",
        run / "replay.csv",
    ):
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        with pytest.raises(ValueError):
            study.final(test, run)
        path.write_bytes(original)
    monkeypatch.setattr(study, "_fingerprint", lambda: {})
    with pytest.raises(ValueError, match="代码"):
        study.final(test, run)
    assert not (run / "final").exists()


def test_truncation_blocks_lookahead(monkeypatch):
    def leak(frame):
        return frame.assign(signal=(frame.close.shift(-1).notna()).astype(int))

    monkeypatch.setitem(study.STRATEGIES, "leaky", leak)
    with pytest.raises(ValueError, match="截断"):
        study._checked_signal(_bars(1100), "leaky", {}, [700])


def test_no_score_if_never_trades(tmp_path):
    csv = tmp_path / "flat.csv"
    _bars(750).assign(open=100, close=100, high=100, low=100).to_csv(csv, index=False)
    with pytest.raises(ValueError, match="无可评分"):
        study.develop(csv, tmp_path / "failed")
    assert not (tmp_path / "failed" / "frozen.json").exists()
    assert len(_json(tmp_path / "failed" / "trials.json")) == 6
