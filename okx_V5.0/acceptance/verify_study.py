"""独立复核 v5.0 的 BTC 现货 EMA 12/48 开发对照。仅核对已见归档及输出。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT.parent / "okx_V4.2/data/2026-11-17/spot_1200d_1H/BTC-USDT_1H.csv"
RAW_HASH = "10cc59fb11c7b8cc0053ad1e8e547244a1ec07ad000cb4094366dc9e33797efe"
HOUR = 3_600_000
SCALE = D("1e-8")


def check(condition, part, pos=None):
    if not condition:
        where = "" if pos is None else f" · 第 {pos + 1} 行"
        raise ValueError(f"{part}{where}")


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def candles(file):
    with file.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def check_raw(data, source):
    check(len(data) == len(source), "原始小时数")
    for i, (row, raw) in enumerate(zip(data, source, strict=True)):
        for key in ("ts", "open", "high", "low", "close", "volume"):
            check(D(row[key]) == D(raw[key]), f"归档原始值 {key}", i)


def ema_weights(n):
    # 48 根滚动窗口内以首根收盘为初值，展开递推为独立的加权求和式。
    decay = D(n - 1) / D(n + 1)
    return [decay**47] + [(1 - decay) * decay**power for power in range(46, -1, -1)]


def check_signals(data, signals):
    check(len(data) == len(signals) and len(data) > 51, "连续信号覆盖")
    diff = [a - b for a, b in zip(ema_weights(12), ema_weights(48), strict=True)]
    closes = []
    first = int(data[0]["ts"])
    directions = []
    for i, (row, signal) in enumerate(zip(data, signals, strict=True)):
        ts = first + HOUR * i
        check(int(row["ts"]) == ts, "小时序列断点", i)
        available = datetime.fromtimestamp(ts // 1000, UTC) + timedelta(minutes=61)
        check(
            datetime.fromisoformat(signal["available_at"]) == available,
            "估计可得时刻",
            i,
        )
        closes.append(D(row["close"]))
        target = None
        if i >= 47:
            gap = sum(w * v for w, v in zip(diff, closes[-48:], strict=True))
            target = int(gap > 0 and len(set(closes[-48:])) > 1)
        check(signal["direction"] == target, "逐截点观点", i)
        expected_status = "NO_NEW_DECISION" if target is None else "TARGET"
        check(signal["status"] == expected_status, "预热或正式观点状态", i)
        directions.append(target or 0)
        # 本根小时线在下根开盘后 60 秒才可见。研究预先安排在末端退出。
        emitted = directions[i - 1] if 0 < i < len(data) - 3 else 0
        check(D(row["signal"]) == emitted, "冻结方向与执行时序", i)


def check_trace(data, fills, rate):
    check(fills and len(fills) % 2 == 0, "独立引擎无成交或未配对")
    equity = doubled = peak = D(1)
    max_error = drawdown = btc = position = D(0)
    wallet = D(10000)
    previous = D(data[0]["open"])
    at = 0
    for i, row in enumerate(data):
        current = D(row["open"])
        active = D(data[i - 1]["signal"]) if i else D(0)
        check(active in (0, 1) and D(row["position"]) == active, "持仓时序", i)
        cost = abs(active - position) * rate
        check(D(row["execution_cost"]) == cost, "换仓费率", i)
        if position != active:
            check(at < len(fills), "缺少原生成交", i)
            fill = fills[at]
            check(fill["ts"] == int(row["ts"]), "原生成交时刻", i)
            check(fill["side"] == ("buy" if active else "sell"), "原生成交方向", i)
            check(D(fill["price"]) == current, "原生成交价", i)
            check(D(fill["fee_rate"]) == rate, "原生费率", i)
            qty = D(fill["quantity"])
            check(qty > 0 and (active or qty == btc), "原生成交量", i)
            fee = qty * current * rate
            check(D(fill["fee_usdt"]) == fee, "原生逐笔费用", i)
            for key in ("ts", "side"):
                check(fill["reference"][key] == fill[key], f"双引擎 {key}", i)
            # 数量末尾的补零可不同，按十进制数值逐位核对，不给差额留容差。
            for key in ("price", "quantity", "fee_rate", "fee_usdt"):
                check(D(fill["reference"][key]) == D(fill[key]), f"双引擎 {key}", i)
            wallet += (1 if not active else -1) * current * qty - fee
            btc = qty if active else D(0)
            at += 1
        gross = 1 + position * (current / previous - 1)
        equity *= gross - cost
        doubled *= gross - 2 * cost
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        error = abs(D(row["equity_curve"]) - equity)
        check(error <= SCALE, "逐时净值", i)
        max_error = max(max_error, error)
        previous, position = current, active
    check(at == len(fills) and btc == position == 0, "多余成交或期末未平")
    return {
        "bars": len(data),
        "fills": at,
        "trades": at // 2,
        "net_return": equity - 1,
        "benchmark_return": previous / D(data[0]["open"]) - 1,
        "max_drawdown": drawdown,
        "fee_x2": doubled - 1,
        "max_decimal_error": max_error,
        "wallet_usdt": wallet,
    }


def review(directory, original=False):
    def read(name):
        return json.loads((directory / name).read_bytes(), parse_float=D)

    lock = read("frozen.json")
    version = lock["versions"]
    check(
        lock["phase"] == "development" and lock["trading_enabled"] is False, "开发范围"
    )
    check(version["strategy"] == "BTC-USDT/EMA12-48/1h/v5.0", "基准策略")
    files = {
        "F01.json",
        "F02.json",
        "replay.csv",
        "report.json",
        "signals.json",
        "trials.json",
    }
    check(set(version["files"]) == files, "冻结清单")
    for name in sorted(files):
        check(digest(directory / name) == version["files"][name], f"冻结文件 {name}")
    for key, package in (("data_code", "data"), ("code", "strategy")):
        hashes = {f.name: digest(f) for f in (ROOT / "v5" / package).glob("*.py")}
        check(version[key] == hashes, f"冻结源码 {package}")
    report, native = read("report.json"), read("comparison.json")
    check(
        native["verdict"] == "matched" and native["first_difference"] is None,
        "独立对照结论",
    )
    check(lock["run_id"] == report["run_id"] == native["run_id"], "跨文件运行身份")
    check(lock["fingerprint"] == native["frozen_hash"], "对照归属")
    check(version["native_input_hash"] == native["frozen_input_hash"], "输入指纹")
    check(version["native_config_hash"] == native["native_config_hash"], "对照配置")
    check(
        report["availability"]["ratios"]["estimated"] == 1,
        "本核对只适用全量估计延迟归档",
    )
    data = candles(directory / "replay.csv")
    if original:
        check(digest(RAW) == RAW_HASH, "已见原件指纹改变")
        check_raw(data, candles(RAW))
    check_signals(data, read("signals.json"))
    result = check_trace(data, native["fills"], D(version["fee_rate"]))
    for key in ("bars", "trades", "net_return", "benchmark_return", "max_drawdown"):
        check(abs(report["summary"][key] - result[key]) <= SCALE, key)
    check(
        abs(report["stress"]["fee_x2"]["net_return"] - result["fee_x2"]) <= SCALE,
        "双倍费用",
    )
    check(
        result["trades"] == native["reference_trades"] == native["freqtrade_trades"],
        "交易计数",
    )
    check(
        abs(native["normalized_return"] - result["net_return"]) <= SCALE, "统一口径回报"
    )
    wallet_error = abs(D(native["native_balance_usdt"]) - result["wallet_usdt"])
    check(wallet_error == D(native["wallet_error_usdt"]), "原生钱包差异未如实披露")
    return {
        "scope": "开发期独立算术复核，不授予策略、账户或终审资格。输入身份另由中央登记簿校验。",
        "run_id": lock["run_id"],
        "freeze": lock["fingerprint"],
        "input": version["native_input_hash"],
        "original_csv_rechecked": original,
        "wallet_error_usdt": wallet_error,
        "comparison_sha256": digest(directory / "comparison.json"),
        **result,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--original",
        action="store_true",
        help="逐字段核对工作区的 28,799 根已见 BTC 现货归档",
    )
    args = parser.parse_args()
    folder = ROOT / "runs" / datetime.now(UTC).strftime("study-check-%Y%m%dT%H%M%S%fZ")
    folder.mkdir(parents=True, exist_ok=False)
    try:
        result = {"passed": True, **review(args.directory, args.original)}
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        IndexError,
        ArithmeticError,
    ) as exc:
        result = {"passed": False, "first_error": str(exc)[:250]}
    path = folder / "review.json"
    path.write_text(
        json.dumps(result, default=str, ensure_ascii=False, indent=2) + "\n",
        encoding="utf8",
    )
    print(path, "复核通过" if result["passed"] else result["first_error"])
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
