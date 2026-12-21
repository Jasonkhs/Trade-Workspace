"""命令行入口，所有输出写入新的研究目录。"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

from .config import load_config
from .demo import make_demo
from .research import run


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m chainofalpha",
        description="按论文生成与筛选股票因子，并独立评估冻结后的模型。",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="合成行情离线验证，不连接模型服务")
    execute = commands.add_parser("run", help="读取自己的日行情和 JSON 研究配置")
    for command in (demo, execute):
        command.add_argument(
            "--output", required=True, type=Path, help="不存在或为空的结果目录"
        )
    execute.add_argument("--data", required=True, type=Path, help="长表日行情 CSV")
    execute.add_argument("--config", required=True, type=Path, help="JSON 研究配置")
    execute.add_argument(
        "--benchmark", type=Path, help="单独的指数 CSV，列为 date,close"
    )
    execute.add_argument(
        "--mine-only", action="store_true", help="只挖掘因子，不建模或评估测试集"
    )
    execute.add_argument("--budget", type=int, help="每次实验最多提案数，含无效提案")
    execute.add_argument("--runs", type=int, help="独立重复次数，回放和续跑仅支持一次")
    execute.add_argument(
        "--strategy",
        choices=["dual", "generation", "optimization"],
        help="双链、仅生成或单种子连续优化",
    )
    execute.add_argument(
        "--resume-from", type=Path, help="从相同配置和输入的旧单轮目录续跑"
    )
    mode = execute.add_mutually_exclusive_group()
    mode.add_argument(
        "--offline", action="store_true", help="使用离线反馈模板覆盖推理配置"
    )
    mode.add_argument("--replay", type=Path, help="按顺序重放 JSONL 提案，重新计算分数")
    mode.add_argument(
        "--allow-api", action="store_true", help="允许调用明确配置的模型接口，可能计费"
    )
    return parser


def _execute(args) -> dict:
    output = args.output
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("输出路径非空，请换新目录；续跑时也不得覆盖原记录")
    if args.command == "demo":
        output.mkdir(parents=True, exist_ok=True)
        data = output / "market.csv"
        config = make_demo(data)
        print("合成行情与离线模板仅验证计算流程，不能用于推断实际投资收益。")
        return run(data, config, output, synthetic=True)
    config = load_config(args.config)
    changes = {
        key: getattr(args, key)
        for key in ("budget", "runs", "strategy")
        if getattr(args, key) is not None
    }
    if args.offline:
        changes["provider"] = "offline"
    if args.replay is not None:
        changes["provider"] = "replay"
    config = replace(config, **changes)
    if args.allow_api:
        print(
            f"显式启用外部模型，本次最多调用 {config.runs * config.budget} 次。",
            flush=True,
        )
    return run(
        args.data,
        config,
        output,
        benchmark=args.benchmark,
        allow_api=args.allow_api,
        mine_only=args.mine_only,
        replay_path=args.replay,
        resume_from=args.resume_from,
    )


def main() -> int:
    args = _parser().parse_args()
    try:
        summary = _execute(args)
    except (ValueError, OSError, ArithmeticError, RuntimeError, ImportError) as error:
        print(f"运行失败：{error}", file=sys.stderr)
        return 1
    for result in summary.get("runs", [summary]):
        print(
            f"种子 {result['seed']} · {result['provider']} · 提案 {result['attempted']}，"
            f"有效 {result['accepted']}，入选 {result['selected']}"
        )
        if result["status"] == "no_factors":
            print(
                "没有达到阈值的因子，未训练模型或回测。请查阅 history.jsonl 的拒绝原因。"
            )
        elif result["test"] is not None:
            print(
                "测试期指标 "
                + json.dumps(result["test"], ensure_ascii=False, allow_nan=False)
            )
            if not result["benchmark"]:
                print("未提供基准指数，超额收益和超额信息比率为空。")
    print(f"结果目录 {args.output.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
