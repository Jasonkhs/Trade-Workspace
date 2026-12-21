"""离线独立引擎的输入契约、手算核账与可选原生集成测试。"""

import hashlib
import json
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pandas as pd
import pytest

from backtest.backtest_engine import run_signal_backtest
from backtest.ft_compare import read_replay, reconcile


@pytest.fixture
def replay(tmp_path):
    # 第3根收盘发起买入，第4根开盘成交；持有两小时，10买12卖。
    frame = pd.DataFrame(
        {
            "ts": [1672531200000 + i * 3600000 for i in range(8)],
            "open": [10.0, 10, 10, 10, 11, 12, 12, 12],
            "close": 10.0,
            "high": 13.0,
            "low": 9.0,
            "volume": 10000.0,
            "signal": [0, 0, 1, 1, 0, 0, 0, 0],
        }
    )
    bars = run_signal_backtest(
        frame, fee_pct=0.0006, entry_slippage_pct=0, exit_slippage_pct=0
    )
    path = tmp_path / "replay.csv"
    bars.to_csv(path, index=False)
    frozen = {
        "instrument": "BTC/USDT",
        "interval_ms": 3600000,
        "fee": 0.0006,
        "funding": 0,
        "slippage": 0,
        "replay_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    (tmp_path / "frozen.json").write_text(json.dumps(frozen), encoding="utf-8")
    return tmp_path


def test_input_digest_and_scope(replay):
    path = replay / "frozen.json"
    frozen, _ = read_replay(replay)
    path.write_text(json.dumps(dict(frozen, slippage=0.001)), encoding="utf-8")
    with pytest.raises(ValueError, match="滑点"):
        read_replay(replay)
    (replay / "replay.csv").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="摘要"):
        read_replay(replay)


def test_reconcile_trade_and_discrepancies(replay):
    _, bars = read_replay(replay)
    orders = [
        {
            "ft_order_side": side,
            "ft_is_entry": side == "buy",
            "safe_price": price,
            "order_filled_timestamp": int(bars.ts.iloc[i]),
            "amount": 1000.0,
        }
        for i, side, price in [(3, "buy", 10), (5, "sell", 12)]
    ]
    trades = pd.DataFrame(
        [
            {
                "orders": orders,
                "is_short": False,
                "is_open": False,
                "fee_open": 0.0006,
                "fee_close": 0.0006,
                "exit_reason": "exit_signal",
            }
        ]
    )
    result = {"results": trades, "final_balance": 11986.8}
    audit = reconcile(bars, result)
    assert audit["verdict"] == "matched"
    assert audit["normalized_return"] == pytest.approx(
        0.9994 * 1.1 * (12 / 11 - 0.0006) - 1
    )
    assert audit["raw_return_gap"] == pytest.approx(0.000059604)
    bars.loc[3, "position"] = 0
    bars.loc[4, "equity_curve"] += 0.02
    bars.loc[5, "execution_cost"] = 0
    audit = reconcile(bars, result)
    assert audit["verdict"] == "mismatch"
    assert audit["first_position_mismatch_ts"] == bars.ts.iloc[3]
    assert not audit["checks"]["normalized_equity"]
    assert not audit["checks"]["fee_rate"]


def test_no_trades_is_not_success(replay):
    _, bars = read_replay(replay)
    empty = pd.DataFrame(columns=["exit_reason"])
    flat = bars.assign(signal=0, position=0, execution_cost=0, equity_curve=1)
    assert (
        reconcile(flat, {"results": empty, "final_balance": 10000})["verdict"]
        == "no_trades"
    )


def test_freqtrade_real_engine_offline(replay):
    try:
        version = metadata.version("freqtrade")
    except metadata.PackageNotFoundError:
        pytest.skip("需在独立 Freqtrade 2026.4 环境运行")
    if version != "2026.4":
        pytest.skip("当前独立适配器验证版本为 2026.4")
    subprocess.run(
        [sys.executable, "-B", "-m", "backtest.ft_compare", "--run-dir", str(replay)],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=120,
    )
    report = json.loads((replay / "comparison.json").read_text(encoding="utf-8"))
    assert report["verdict"] == "matched"
    assert report["freqtrade_trades"] == 1
    assert report["freqtrade_return"] == pytest.approx((2000 - 6 - 7.2) / 10000)
    assert report["max_normalized_equity_error"] < 1e-12
