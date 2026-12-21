"""v5.0 本地回放与研究命令。"""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import __version__
from .replay.manifest import FAULTS, MODES, read_json
from .replay.runner import fresh_directory, resume_run, run_replay


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        description="OKX v5.0 · 仅限离线模拟和已见开发数据，无账户或网络交易入口。"
    )
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    desktop = commands.add_parser("desktop", help="本机演练后打开本次生成的只读看板")
    desktop.add_argument(
        "--no-open", action="store_true", help="生成看板但不启动浏览器"
    )
    replay = commands.add_parser("replay", help="运行第 08 章或自定义本地场景")
    replay.add_argument("--scenario", type=Path, help="本地 JSON，默认第 08 章合成案例")
    replay.add_argument(
        "--history",
        type=Path,
        help="ema 场景专用，已见 BTC 现货小时 CSV 或已发布 SQLite",
    )
    replay.add_argument(
        "--mode", default="replay", choices=MODES, help="历史回放、纸面模拟或只读影子"
    )
    replay.add_argument(
        "--fault", default="none", choices=FAULTS, help="每次只注入一项故障"
    )
    replay.add_argument("--output", type=Path, help="尚不存在的输出目录，默认自动创建")
    replay.add_argument(
        "--stop-after-first-fill",
        action="store_true",
        help="首笔成交处理完成后保存检查点",
    )
    resume = commands.add_parser("resume", help="仅续跑已核实的首笔成交检查点")
    resume.add_argument("directory", type=Path)
    dashboard = commands.add_parser("dashboard", help="从完成的运行目录生成只读看板")
    dashboard.add_argument("directory", type=Path)
    report = commands.add_parser("report", help="核验已冻结研究并生成离线研究报告")
    report.add_argument("directory", type=Path)
    study = commands.add_parser(
        "study", help="开发样本的现货研究与可选 Freqtrade 离线对照"
    )
    study.add_argument(
        "--source",
        type=Path,
        help="已见 BTC 现货小时 CSV 或已发布的 SQLite 库，默认合成",
    )
    study.add_argument("--start", help="UTC 开始时刻，包含")
    study.add_argument("--end", help="UTC 结束时刻，不包含")
    study.add_argument("--fee-rate", default="0.001", help="单边费率小数")
    study.add_argument(
        "--delay-seconds",
        type=int,
        default=60,
        help="决策等待秒数，同时作为 CSV 可见延迟假设",
    )
    study.add_argument(
        "--freqtrade-python", type=Path, help="可选，本机已安装 Freqtrade 的解释器"
    )
    study.add_argument("--output", type=Path, help="尚不存在的输出目录")
    compare = commands.add_parser(
        "compare", help="只对照已冻结的现货开发信号，不重做选参"
    )
    compare.add_argument(
        "directory", type=Path, help="研究目录，须已冻结且尚无 comparison.json"
    )
    compare.add_argument(
        "--freqtrade-python",
        type=Path,
        required=True,
        help="本机已安装 Freqtrade 的解释器",
    )
    return root


def dashboard(directory: Path):
    from v5.monitor import build_dashboard

    return build_dashboard(directory)


def _study_report(directory: Path):
    from v5.research_view import build_study_report

    print(f"研究报告　{build_study_report(directory)}")


def _display(directory: Path) -> Path | None:
    print(f"运行目录　{directory}")
    if not (directory / "summary.json").exists():
        print(f'已写入首笔成交检查点。继续时运行 python -B run.py resume "{directory}"')
        return None
    result = read_json(directory / "summary.json")
    print(
        f"离线 {result['mode']} · {result['round_count']} 轮决策 · 投递 {result['send_calls']} 次 · 成交 {result['fill_count']} 笔"
    )
    print(
        f"现货 {result['btc']} BTC · 现金 {result['cash']} USDT · 永续 {result['contracts']} 张 · 抵押品 {result['collateral']} USDT"
    )
    print(
        f"手续费 {result['fees']} USDT · 资金费 {result['funding']} USDT · 对账 {result['reconciliation_status']} · 冻结 {len(result['locks'])} 项"
    )
    print(
        f"末轮 {result['last_outcome']} · {', '.join(result['last_reasons']) or '详见逐轮记录'}"
    )
    print("仅限本地工程验证。策略未获终审，账户权限未批准。")
    path = dashboard(directory)
    current = directory / "dashboard.html"
    if (
        path != current
        or current.is_symlink()
        or not current.is_file()
        or current.stat().st_size == 0
        or current.resolve().parent != directory.resolve()
    ):
        raise ValueError("未能生成本次运行的只读看板")
    print(f"只读看板　{path}")
    return path


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        for value in vars(args).values():
            if isinstance(value, Path) and str(value).startswith(("\\\\", "//")):
                raise ValueError("离线程序只接受本机路径")
        if args.command == "desktop":
            current = _display(run_replay())
            if current is None:
                raise RuntimeError("本次演练未完成，未打开看板")
            if not args.no_open:
                if not hasattr(os, "startfile"):
                    raise RuntimeError("自动打开仅支持 Windows，可手动打开上方本地文件")
                os.startfile(str(current))
        elif args.command == "replay":
            directory = run_replay(
                args.scenario,
                history=args.history,
                mode=args.mode,
                fault=args.fault,
                output=args.output,
                stop_after_first_fill=args.stop_after_first_fill,
            )
            _display(directory)
        elif args.command == "resume":
            _display(resume_run(args.directory))
        elif args.command == "dashboard":
            print(f"只读看板　{dashboard(args.directory)}")
        elif args.command == "report":
            _study_report(args.directory)
        elif args.command == "compare":
            from v5.strategy.study import compare_study

            try:
                result = compare_study(args.directory, ft_python=args.freqtrade_python)
            except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
                if (args.directory / "comparison_error.json").is_file() and not (
                    args.directory / "comparison.json"
                ).exists():
                    _study_report(args.directory)
                raise
            print(
                f"对照结果　{result['verdict']} · {args.directory / 'comparison.json'}"
            )
            _study_report(args.directory)
            if result["verdict"] != "matched":
                return 1
        else:
            from v5.strategy.study import run_study

            output = fresh_directory(args.output, "study")
            try:
                result = run_study(
                    output,
                    source=args.source,
                    start=args.start,
                    end=args.end,
                    fee_rate=args.fee_rate,
                    delay_seconds=args.delay_seconds,
                    ft_python=args.freqtrade_python,
                )
            except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
                if (output / "comparison_error.json").is_file():
                    _study_report(output)
                raise
            print(f"离线开发研究目录　{output}")
            print(
                f"现货进出 {result['trades']} 对 · 独立对照 {result['engineering']} · 仅开发研究，无终审或账户权限"
            )
            _study_report(output)
            if args.freqtrade_python and result["engineering"] != "matched":
                return 1
    except (
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        IndexError,
        subprocess.TimeoutExpired,
        OSError,
        ImportError,
        sqlite3.Error,
        ArithmeticError,
    ) as exc:
        print(f"运行未完成（{type(exc).__name__}）　{exc}", file=sys.stderr)
        return 2
    return 0
