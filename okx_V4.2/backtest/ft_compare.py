"""独立离线运行 Freqtrade 2026.4，以同一小时收盘信号对照现货回测。"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
import pandas as pd

PAIR = "BTC/USDT"
WALLET = 10_000.0


class OfflineSpot:
    """仅提供现货合约规格。没有客户端、账户、网络接口或成交逻辑。"""

    precisionMode = precision_mode_price = 4  # CCXT TICK_SIZE
    margin_mode = ""

    def get_liquidation_price(self, **kwargs):
        return None

    def get_proxy_coin(self):
        return "USDT"

    def get_pair_base_currency(self, pair):
        return "BTC"

    def get_contract_size(self, pair):
        return 1.0

    def get_max_leverage(self, pair, stake_amount):
        return 1.0

    def get_precision_amount(self, pair):
        return 1e-10

    def get_precision_price(self, pair):
        return 1e-8

    def get_min_pair_stake_amount(self, *args, **kwargs):
        return 0.0

    def get_max_pair_stake_amount(self, *args, **kwargs):
        return float("inf")

    def validate_required_startup_candles(self, count, timeframe):
        if count or timeframe != "1h":
            raise ValueError("只接受已生成信号的小时序列")


def run_freqtrade(frame, fee):
    """只在对照进程内导入和运行，主研究环境无需安装 Freqtrade。"""
    from freqtrade.enums import CandleType, RunMode, TradingMode
    from freqtrade.optimize import backtesting
    from freqtrade.strategy import IStrategy

    class FrozenSpot(IStrategy):
        timeframe = "1h"
        stoploss = -1.0
        max_open_trades = 1

        def populate_indicators(self, dataframe, metadata):
            return dataframe

        def populate_entry_trend(self, dataframe, metadata):
            dataframe["enter_long"] = dataframe.signal.eq(1).astype(int)
            return dataframe

        def populate_exit_trend(self, dataframe, metadata):
            dataframe["exit_long"] = dataframe.signal.eq(0).astype(int)
            return dataframe

    bars = frame[["open", "high", "low", "close", "volume", "signal"]].copy()
    bars["date"] = pd.to_datetime(frame.ts, unit="ms", utc=True)
    with TemporaryDirectory() as temp:
        config = {
            "user_data_dir": Path(temp),
            "datadir": Path(temp),
            "runmode": RunMode.BACKTEST,
            "trading_mode": TradingMode.SPOT,
            "candle_type_def": CandleType.SPOT,
            "exchange": {"name": "okx", "pair_whitelist": [PAIR]},
            "pairlists": [{"method": "StaticPairList"}],
            "stake_currency": "USDT",
            "stake_amount": "unlimited",
            "tradable_balance_ratio": 1.0,
            "dry_run_wallet": WALLET,
            "dry_run": True,
            "max_open_trades": 1,
            "timeframe": "1h",
            "stoploss": -1.0,
            "minimal_roi": {},
            "fee": fee,
            "dataformat_ohlcv": "feather",
            "dataformat_trades": "feather",
            "strategy": "FrozenSpot",
        }
        strategy = FrozenSpot(config)
        # 只注入本地策略与固定币池，撮合、费用、持仓、钱包均走原生引擎。
        with (
            patch.object(
                backtesting.StrategyResolver, "_load_strategy", return_value=strategy
            ),
            patch.object(backtesting, "PairListManager") as factory,
        ):
            factory.return_value.name_list = ["StaticPairList"]
            factory.return_value.whitelist = [PAIR]
            engine = backtesting.Backtesting(config, exchange=OfflineSpot())
        try:
            engine._set_strategy(strategy)
            return engine.backtest(
                {PAIR: bars},
                bars.date.iloc[0].to_pydatetime(),
                bars.date.iloc[-1].to_pydatetime(),
            )
        finally:
            engine.cleanup()


def read_replay(directory):
    """对摘要检验过的同一份字节进行解析，拒绝不适配的市场和持仓。"""
    frozen = json.loads((directory / "frozen.json").read_bytes())
    raw = (directory / "replay.csv").read_bytes()
    if hashlib.sha256(raw).hexdigest() != frozen["replay_sha256"]:
        raise ValueError("replay.csv 摘要不一致")
    fee = float(frozen["fee"])
    if (
        not 0 <= fee < 0.5
        or frozen["instrument"] != PAIR
        or frozen["interval_ms"] != 3_600_000
        or frozen["slippage"] != 0
        or frozen["funding"] != 0
    ):
        raise ValueError("仅支持 BTC/USDT 小时现货、无滑点和资金费的基线")
    bars = pd.read_csv(io.BytesIO(raw), float_precision="round_trip")
    prices = bars[["open", "high", "low", "close"]]
    if (
        len(bars) < 6
        or not np.isfinite(bars.to_numpy(dtype=float)).all()
        or not pd.api.types.is_integer_dtype(bars.ts)
        or not bars.ts.diff().iloc[1:].eq(3_600_000).all()
        or (prices <= 0).any().any()
        or (bars.low > prices.min(axis=1)).any()
        or (bars.high < prices.max(axis=1)).any()
        or (bars.volume < 0).any()
        or not bars[["signal", "position"]].isin([0, 1]).all().all()
        or bars.signal.iloc[:2].any()
        or bars.signal.iloc[-3:].any()
    ):
        raise ValueError("小时行情不连续、价格异常、信号或仓位超出约定")
    return frozen, bars


def reconcile(bars, result):
    """从 Freqtrade 成交重建开盘盯市曲线，保留双方原始收益的差异。"""
    lookup = pd.Index(bars.ts)
    side = np.zeros(len(bars), dtype=int)
    cost = np.zeros(len(bars))
    cash_flow = np.zeros(len(bars))
    units = np.zeros(len(bars))
    fills = []
    for trade in result["results"].itertuples():
        if trade.is_short or trade.is_open or len(trade.orders) != 2:
            raise ValueError("出现做空、未平仓或非单次进出交易")
        for order in trade.orders:
            ts = int(order["order_filled_timestamp"])
            idx = lookup.get_loc(ts)
            if side[idx]:
                raise ValueError("同一时点出现多笔订单")
            entering = order["ft_is_entry"]
            side[idx] = 1 if entering else -1
            cost[idx] = trade.fee_open if entering else trade.fee_close
            price = float(order["safe_price"])
            amount = float(order["amount"])
            units[idx] = side[idx] * amount
            cash_flow[idx] = -units[idx] * price - amount * price * cost[idx]
            fills.append(
                {
                    "ts": ts,
                    "side": order["ft_order_side"],
                    "amount_btc": amount,
                    "ft_price": price,
                    "reference_open": float(bars.open.iloc[idx]),
                    "ft_fee_usdt": amount * price * cost[idx],
                    "reference_fee_rate": float(bars.execution_cost.iloc[idx]),
                }
            )

    position = side.cumsum()
    price = bars.open.to_numpy(dtype=float)
    # 现货按实际币量记账，开仓扣手续费，持仓期间按每个开盘价估值。
    native = 1 + (cash_flow.cumsum() + units.cumsum() * price) / WALLET
    # 自研引擎在每个时间步按期初净值扣换手成本。用外部成交复算该定义。
    gross = np.r_[0, position[:-1] * (price[1:] / price[:-1] - 1)]
    aligned = np.cumprod(1 + gross - cost)
    reference = bars.equity_curve.to_numpy(dtype=float)
    balance = float(result["final_balance"])
    price_error = max(
        (abs(f["ft_price"] - f["reference_open"]) for f in fills), default=0
    )
    wallet_error = abs(float(native[-1]) * WALLET - balance)
    fee_error = np.abs(cost - bars.execution_cost.to_numpy())
    pos_error = position != bars.position.to_numpy()
    equity_error = np.abs(aligned - reference)
    # 原生钱包逐笔利润有 USDT 舍入，逐笔允许 1e-8 USDT；同口径净值容差 1e-8。
    checks = {
        "position_and_time": not pos_error.any(),
        "open_price": price_error <= 1e-8,
        "fee_rate": bool(fee_error.max() <= 1e-12),
        "normalized_equity": bool(equity_error.max() <= 1e-8),
        "wallet": wallet_error <= 1e-8 * max(len(fills), 1),
        "no_forced_exit": bool(result["results"].exit_reason.eq("exit_signal").all()),
    }
    verdict = (
        "mismatch" if not all(checks.values()) else "matched" if fills else "no_trades"
    )
    return {
        "verdict": verdict,
        "checks": checks,
        "bars": len(bars),
        "position_mismatch_bars": int(pos_error.sum()),
        "first_position_mismatch_ts": int(bars.ts[pos_error].iloc[0])
        if pos_error.any()
        else None,
        "reference_trades": int((bars.position.diff() == 1).sum()),
        "freqtrade_trades": len(result["results"]),
        "max_price_error": price_error,
        "max_fee_rate_error": float(fee_error.max()),
        "wallet_error_usdt": wallet_error,
        "reference_return": float(reference[-1] - 1),
        "freqtrade_return": balance / WALLET - 1,
        "raw_return_gap": float(balance / WALLET - reference[-1]),
        "max_raw_equity_gap": float(np.abs(native - reference).max()),
        "normalized_return": float(aligned[-1] - 1),
        "max_normalized_equity_error": float(equity_error.max()),
        "note": "matched 只表示成交与自研扣费口径一致。原生钱包按实际币量扣双边费用，自研按各期初净值扣费。收益单位为小数。",
        "fills": fills,
    }


def compare(directory):
    import freqtrade

    if freqtrade.__version__ != "2026.4":
        raise RuntimeError("适配器使用 Freqtrade 2026.4 的内部接口，请使用已验证版本")
    frozen, bars = read_replay(directory)
    report = reconcile(bars, run_freqtrade(bars, frozen["fee"]))
    report.update(
        freqtrade_version=freqtrade.__version__,
        initial_usdt=WALLET,
        fee=frozen["fee"],
        replay_sha256=frozen["replay_sha256"],
        adapter_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    )
    output = directory / "comparison.json"
    data = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    with output.open("x", encoding="utf-8") as stream:
        stream.write(data + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, type=Path)
    summary = compare(parser.parse_args().run_dir)
    print(json.dumps({k: v for k, v in summary.items() if k not in ("fills", "note")}))
    raise SystemExit(0 if summary["verdict"] == "matched" else 1)
