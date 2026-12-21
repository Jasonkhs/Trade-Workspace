"""开发期 BTC 现货基线与可选的 Freqtrade 冻结信号独立对照。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
from datetime import UTC, datetime
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from tempfile import TemporaryDirectory

from v5.data.contracts import canonical, digest, finite, instant, money

WALLET = Decimal("10000")
BTC_PRECISION = Decimal("1e-10")
USDT_TOL = Decimal("1e-8")
NORMALIZED_TOL = 1e-8
INTERVAL_MS = 3600000


def _fee(value):
    rate = money(value, "fee_rate", nonnegative=True)
    if rate >= Decimal("0.5"):
        raise ValueError("单边费用须小于 50%")
    return rate


def prepare_rows(bars, signals, *, delay_hours=0):
    """传入同一时间顺序的冻结信号，固定开头预热、末尾退出。"""
    if type(delay_hours) is not int or delay_hours < 0 or delay_hours > len(bars) - 6:
        raise ValueError("延迟过大或样本不足")
    if len(signals) != len(bars) or any(
        type(x) is not int or x not in (0, 1) for x in signals
    ):
        raise ValueError("冻结信号长度或方向错误")
    output = []
    for i, row in enumerate(bars):
        if (
            row["instrument_id"] != "BTC-USDT"
            or row["price_type"] != "trade"
            or row["timeframe"] != "1h"
        ):
            raise ValueError("仅支持 BTC 现货小时成交线")
        ts = (
            int(
                (
                    instant(row["open_time"]) - datetime(1970, 1, 1, tzinfo=UTC)
                ).total_seconds()
            )
            * 1000
        )
        if ts % INTERVAL_MS or output and ts - output[-1]["ts"] != INTERVAL_MS:
            raise ValueError("小时线不连续或 UTC 未对齐")
        active = i >= max(delay_hours, 2) and i < len(bars) - 3
        item = {
            **{k: row[k] for k in ("open", "high", "low", "close")},
            "ts": ts,
            "volume": row["volume_base"],
            "signal": signals[i - delay_hours] if active else 0,
        }
        money(item["volume"], "volume_base", nonnegative=True)
        output.append(item)
    return output


def replay(rows, fee_rate, *, capacity=1.0):
    """一步收益 = 上期仓位 × 开盘涨幅 − 本期开盘成交换手 × 费率。"""
    fee = float(_fee(fee_rate))
    if not 0 < finite(capacity, "capacity") <= 1:
        raise ValueError("每小时最大换手比例无效")
    value = peak = 1.0
    drawdown = turnover = fees = position = exposure = 0.0
    entries = partials = 0
    trace = []
    if len(rows) < 6:
        raise ValueError("回放样本不足")
    last = float(money(rows[0]["open"], "open", above_zero=True))
    first = last
    for idx, row in enumerate(rows):
        price = float(money(row["open"], "open", above_zero=True))
        target = rows[idx - 1]["signal"] if idx else 0
        if target not in (0, 1):
            raise ValueError("现货回放仅支持持有或空仓")
        delta = max(-capacity, min(capacity, target - position))
        if idx == len(rows) - 1:
            delta = 0
        gross = position * (price / last - 1)
        cost = abs(delta) * fee
        if delta > 0 and position == 0:
            entries += 1
        if abs(target - position) > capacity:
            partials += 1
        position += delta
        exposure += position
        turnover += abs(delta)
        fees += cost
        value *= 1 + gross - cost
        if not math.isfinite(value) or value <= 0:
            raise ValueError("回放净值非正或非有限")
        peak = max(peak, value)
        drawdown = max(drawdown, 1 - value / peak)
        trace.append(
            {**row, "position": position, "execution_cost": cost, "equity_curve": value}
        )
        last = price
    benchmark = last / first - 1
    return {
        "trace": trace,
        "summary": {
            "net_return": value - 1,
            "benchmark_return": benchmark,
            "excess_return": value - 1 - benchmark,
            "max_drawdown": drawdown,
            "trades": entries,
            "turnover": turnover,
            "fee_ratio_sum": fees,
            "exposure_mean": exposure / len(rows),
            "partial_steps": partials,
            "unclosed_position": position,
            "bars": len(rows),
        },
    }


def native_request(trace, fee_rate):
    # 与独立进程实际消费的时间、方向和双精度 OHLCV 保持相同语义。
    amounts = ("open", "high", "low", "close", "volume")
    rows = []
    for row in trace:
        if (
            type(row["ts"]) is not int
            or type(row["signal"]) is not int
            or row["signal"] not in (0, 1)
        ):
            raise ValueError("对照的时间和方向必须为整数")
        values = {key: float(row[key]) for key in amounts}
        if not all(math.isfinite(x) for x in values.values()):
            raise ValueError("对照输入不可为非有限值")
        rows.append({"ts": row["ts"], "signal": row["signal"], **values})
    return {
        "pair": "BTC/USDT",
        "timeframe": "1h",
        "fee_rate": float(_fee(fee_rate)),
        "rows": rows,
    }


def consumed_hash(trace, fee_rate):
    """发送端独立计算的期望值，绝不填入对照进程的返回。"""
    return digest(native_request(trace, fee_rate))


def native_config_hash(fee_rate):
    return digest(
        {
            "version": "2026.4",
            "exchange": "okx",
            "pair": "BTC/USDT",
            "timeframe": "1h",
            "trading_mode": "spot",
            "stake_currency": "USDT",
            "stake_amount": "unlimited",
            "tradable_balance_ratio": 1.0,
            "dry_run_wallet": float(WALLET),
            "dry_run": True,
            "max_open_trades": 1,
            "stoploss": -1.0,
            "minimal_roi": {},
            "fee": float(_fee(fee_rate)),
            "strategy": "FrozenSpot",
            "precision_amount": float(BTC_PRECISION),
            "precision_price": float(USDT_TOL),
        }
    )


def validate_native(result, *, input_hash, config_hash, adapter_hash):
    """原生进程缺少自证、适配器不一致或消费了其他输入都不能算作对照。"""
    expected = {
        "input_hash": input_hash,
        "native_config_hash": config_hash,
        "adapter_sha256": adapter_hash,
        "version": "2026.4",
    }
    for key, wanted in expected.items():
        if not isinstance(result, dict) or result.get(key) != wanted:
            raise ValueError(f"原生回执不符 {key}，停止对照")


def run_native(trace, fee_rate, interpreter):
    """明确指定已安装的 Python 后，才运行可选的独立撮合。"""
    script = Path(__file__).with_name("ft_native.py").resolve()
    python = Path(interpreter).resolve(strict=True)
    if not python.is_file() or not python.name.lower().startswith("python"):
        raise ValueError("请提供独立 Freqtrade 对照环境的 Python 可执行文件")
    request = native_request(trace, fee_rate)
    adapter_hash = hashlib.sha256(script.read_bytes()).hexdigest()
    environment = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH")
        if k in os.environ
    }
    with TemporaryDirectory() as directory:
        process = subprocess.run(
            [str(python), "-I", "-B", "-X", "utf8", str(script)],
            cwd=directory,
            env=environment,
            input=canonical(request),
            text=True,
            encoding="utf8",
            capture_output=True,
            timeout=240,
            check=False,
        )
    if process.returncode:
        last = process.stderr.strip().splitlines()
        raise RuntimeError(
            f"Freqtrade 对照中断，退出码 {process.returncode}，{last[-1][:180] if last else '未提供原因'}"
        )
    result = json.loads(process.stdout)
    validate_native(
        result,
        input_hash=digest(request),
        config_hash=native_config_hash(fee_rate),
        adapter_hash=adapter_hash,
    )
    return result


def _wallet_fills(trace):
    """用等额钱包规则独立估算币量，按 1e-10 BTC 向下取整。"""
    cash = WALLET
    quantity = Decimal(0)
    expected = []
    previous = 0
    for row in trace:
        target = row["position"]
        if target not in (0, 1):
            raise ValueError("独立引擎对照不接受分数仓位")
        if target != previous:
            price = money(row["open"], "open", above_zero=True)
            rate = Decimal(str(row["execution_cost"]))
            if target:
                quantity = (cash / price).quantize(BTC_PRECISION, rounding=ROUND_DOWN)
            fees = quantity * price * rate
            cash += (-1 if target else 1) * quantity * price - fees
            expected.append(
                {
                    "ts": row["ts"],
                    "side": "buy" if target else "sell",
                    "quantity": str(quantity),
                    "price": str(price),
                    "fee_rate": str(rate),
                    "fee_usdt": str(fees),
                }
            )
            if not target:
                cash = cash.quantize(USDT_TOL)
        previous = target
    return expected


def reconcile(trace, native, fee_rate):
    """保留原生手续费计量，另按开盘暴露复算统一口径，逐笔定位首处差异。"""
    expected = _wallet_fills(trace)
    raw = native["fills"]
    first = None

    def mismatch(row, field, expected_value, actual_value):
        nonlocal first
        if first is None:
            first = {
                "ts": row.get("ts"),
                "field": field,
                "expected": expected_value,
                "actual": actual_value,
                "last_agreed_ts": previous_time,
            }

    previous_time = None
    if native.get("input_hash") != consumed_hash(trace, fee_rate):
        mismatch({}, "input_hash", "frozen_input", "other_input")
    if native.get("native_config_hash") != native_config_hash(fee_rate):
        mismatch({}, "native_config_hash", "frozen_config", "other_config")
    if money(native["initial_usdt"], "initial_usdt") != WALLET:
        mismatch({}, "initial_usdt", str(WALLET), native["initial_usdt"])
    if native["trade_count"] * 2 != len(raw):
        mismatch({}, "trade_count", len(raw) // 2, native["trade_count"])
    fills = []
    by_time = {}
    for idx, actual in enumerate(raw):
        if idx >= len(expected):
            mismatch(actual, "extra_fill", None, actual)
            break
        ref = expected[idx]
        for field in ("ts", "side"):
            if actual[field] != ref[field]:
                mismatch(ref, field, ref[field], actual[field])
        if actual["side"] == "sell" and actual.get("exit_reason") != "exit_signal":
            mismatch(ref, "exit_reason", "exit_signal", actual.get("exit_reason"))
        price = money(actual["price"], "price", above_zero=True)
        amount = money(actual["quantity"], "quantity", above_zero=True)
        rate = _fee(actual["fee_rate"])
        for field, tolerance in (
            ("price", USDT_TOL),
            ("fee_rate", Decimal("1e-12")),
            ("quantity", BTC_PRECISION * 2),
        ):
            if abs(Decimal(actual[field]) - Decimal(ref[field])) > tolerance:
                mismatch(ref, field, ref[field], actual[field])
        item = {**actual, "fee_usdt": str(price * amount * rate), "reference": ref}
        fills.append(item)
        if actual["ts"] in by_time:
            mismatch(ref, "duplicate_fill_time", None, actual["ts"])
        by_time[actual["ts"]] = item
        previous_time = actual["ts"]
    if len(raw) < len(expected):
        mismatch(expected[len(raw)], "missing_fill", expected[len(raw)], None)
    cash = WALLET
    held = Decimal(0)
    normalized = 1.0
    last = float(trace[0]["open"])
    position = 0
    maximum = 0.0
    previous_time = None
    for row in trace:
        price = float(row["open"])
        gross = position * (price / last - 1)
        current = by_time.get(row["ts"])
        fee = 0.0
        if current:
            side = 1 if current["side"] == "buy" else -1
            units = side * Decimal(current["quantity"])
            held += units
            cash -= units * Decimal(current["price"]) + Decimal(current["fee_usdt"])
            position += side
            fee = float(current["fee_rate"])
        normalized *= 1 + gross - fee
        error = abs(normalized - row["equity_curve"])
        maximum = max(maximum, error)
        if position != row["position"]:
            mismatch(row, "position", row["position"], position)
        if error > NORMALIZED_TOL:
            mismatch(row, "equity_curve", row["equity_curve"], normalized)
        last = price
        previous_time = row["ts"]
    wallet = money(native["balance_usdt"], "balance_usdt", above_zero=True)
    wallet_error = abs(cash - wallet)
    if held != 0:
        mismatch(trace[-1], "unclosed_quantity", "0", str(held))
    if wallet_error > USDT_TOL * max(1, len(raw)):
        mismatch(trace[-1], "wallet_usdt", str(cash), str(wallet))
    reference_return = trace[-1]["equity_curve"] - 1
    raw_return = float(wallet / WALLET - 1)
    return {
        "verdict": "mismatch" if first else "matched" if raw else "no_trades",
        "first_difference": first,
        "reference_trades": len(expected) // 2,
        "freqtrade_trades": native["trade_count"],
        "reference_return": reference_return,
        "native_return": raw_return,
        "raw_return_gap": raw_return - reference_return,
        "normalized_return": normalized - 1,
        "max_normalized_equity_error": maximum,
        "wallet_error_usdt": str(wallet_error),
        "version": native["version"],
        "fills": fills,
        "fee_basis": "原生按成交币数扣费，自研按各期期初净值和换手扣费，仅同口径净值使用 1e-8 容差。",
    }
