"""可选对照进程。仅从标准输入接收冻结的现货序列，不读取用户配置。"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

PAIR = "BTC/USDT"
WALLET = 10000.0


class OfflineSpot:
    """本地精度和限制替身。没有传输、下单、成交或账户实现。"""

    precisionMode = precision_mode_price = 4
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
            raise ValueError("只接受冻结的小时序列")


def _offline(event, args):
    if event in {
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.sendto",
        "socket.sendmsg",
    }:
        raise PermissionError("离线对照禁止网络")


def _hash(data):
    wire = json.dumps(
        data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(wire.encode("utf8")).hexdigest()


def consumed_fingerprint(pair, timeframe, fee, rows):
    """从真正交给回测器的 DataFrame 提取，不接收或复用调用端的预期指纹。"""
    values = []
    for bar in rows:
        values.append(
            {
                "ts": int(bar.date.value) // 1_000_000,
                "signal": int(bar.signal),
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": float(bar.volume),
            }
        )
    return _hash(
        {"pair": pair, "timeframe": timeframe, "fee_rate": float(fee), "rows": values}
    )


def config_fingerprint(config, version, venue):
    pair = config["exchange"]["pair_whitelist"][0]
    values = {
        key: config[key]
        for key in (
            "timeframe",
            "stake_currency",
            "stake_amount",
            "tradable_balance_ratio",
            "dry_run_wallet",
            "dry_run",
            "max_open_trades",
            "stoploss",
            "minimal_roi",
            "fee",
            "strategy",
        )
    }
    return _hash(
        {
            **values,
            "version": version,
            "pair": pair,
            "exchange": config["exchange"]["name"],
            "trading_mode": config["trading_mode"].value,
            "precision_amount": venue.get_precision_amount(pair),
            "precision_price": venue.get_precision_price(pair),
        }
    )


def backtest(payload):
    import freqtrade
    from freqtrade.enums import CandleType, RunMode, TradingMode
    from freqtrade.optimize import backtesting
    from freqtrade.strategy import IStrategy
    import pandas as pd

    if freqtrade.__version__ != "2026.4":
        raise RuntimeError("只有 Freqtrade 2026.4 内部接口经过适配")
    if payload["pair"] != PAIR or payload["timeframe"] != "1h":
        raise ValueError("仅核对 BTC/USDT 小时现货")
    fee = float(payload["fee_rate"])
    frame = pd.DataFrame(payload["rows"])
    if len(frame) < 6 or not frame.signal.isin([0, 1]).all() or not 0 <= fee < 0.5:
        raise ValueError("序列、观点或费率不满足固定对照条件")
    if (
        not frame.ts.diff().iloc[1:].eq(3600000).all()
        or frame.signal.iloc[:2].any()
        or frame.signal.iloc[-3:].any()
    ):
        raise ValueError("时点不连续或起止不为空仓")
    for key in ("open", "high", "low", "close", "volume"):
        frame[key] = frame[key].astype(float)
        if (
            not frame[key].map(math.isfinite).all()
            or (frame[key] < 0).any()
            or (key != "volume" and (frame[key] == 0).any())
        ):
            raise ValueError("小时数值无效")
    if (frame.high < frame[["open", "low", "close"]].max(axis=1)).any() or (
        frame.low > frame[["open", "high", "close"]].min(axis=1)
    ).any():
        raise ValueError("OHLC 关系无效")
    frame["date"] = pd.to_datetime(frame.ts, unit="ms", utc=True)
    bars = frame[["open", "high", "low", "close", "volume", "signal", "date"]].copy()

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

    with TemporaryDirectory() as folder:
        path = Path(folder)
        config = {
            "user_data_dir": path,
            "datadir": path,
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
        venue = OfflineSpot()
        settings_hash = config_fingerprint(config, freqtrade.__version__, venue)
        strategy = FrozenSpot(config)
        # 只替换策略加载和币池。成交、手续费和钱包由原生回测器独立计算。
        with (
            patch.object(
                backtesting.StrategyResolver, "_load_strategy", return_value=strategy
            ),
            patch.object(backtesting, "PairListManager") as pool,
        ):
            pool.return_value.name_list = ["StaticPairList"]
            pool.return_value.whitelist = [PAIR]
            engine = backtesting.Backtesting(config, exchange=venue)
        try:
            engine._set_strategy(strategy)
            # 已经完成类型转换与日历构造，计算撮合器实际消费的输入。
            fingerprint = consumed_fingerprint(
                PAIR, strategy.timeframe, config["fee"], bars.itertuples(index=False)
            )
            result = engine.backtest(
                {PAIR: bars},
                bars.date.iloc[0].to_pydatetime(),
                bars.date.iloc[-1].to_pydatetime(),
            )
            fills = []
            for trade in result["results"].itertuples():
                if trade.is_short or trade.is_open or len(trade.orders) != 2:
                    raise ValueError("不支持做空、未平仓或拆单组合")
                for order in trade.orders:
                    rate = trade.fee_open if order["ft_is_entry"] else trade.fee_close
                    fills.append(
                        {
                            "ts": int(order["order_filled_timestamp"]),
                            "side": order["ft_order_side"],
                            "price": str(order["safe_price"]),
                            "quantity": str(order["amount"]),
                            "fee_rate": str(rate),
                            "exit_reason": None
                            if order["ft_is_entry"]
                            else trade.exit_reason,
                        }
                    )
            return {
                "version": freqtrade.__version__,
                "input_hash": fingerprint,
                "native_config_hash": settings_hash,
                "adapter_sha256": hashlib.sha256(
                    Path(__file__).read_bytes()
                ).hexdigest(),
                "fills": fills,
                "balance_usdt": str(result["final_balance"]),
                "initial_usdt": str(WALLET),
                "trade_count": len(result["results"]),
            }
        finally:
            engine.cleanup()


if __name__ == "__main__":
    sys.addaudithook(_offline)
    request = json.load(sys.stdin)
    print(json.dumps(backtest(request), ensure_ascii=False, allow_nan=False))
