import argparse
import json
from pathlib import Path

from .backtest import replay, verify_expected
from .contracts import load_scenario, to_wire


def main() -> None:
    parser = argparse.ArgumentParser(description="回放 BTC 仓位管理合成场景")
    parser.add_argument("scenario", type=Path, help="版本化 JSON 场景")
    parser.add_argument("--output", type=Path, help="将审计结果写入指定 JSON 文件")
    parser.add_argument(
        "--check-expected", action="store_true", help="比对场景中的验收预期"
    )
    args = parser.parse_args()
    try:
        scenario = load_scenario(args.scenario)
        result = replay(scenario)
        if args.check_expected:
            verify_expected(scenario, result)
        output = json.dumps(to_wire(result), ensure_ascii=False, indent=2) + "\n"
        if args.output is None:
            print(output, end="")
        else:
            args.output.write_text(output, encoding="utf-8")
    except (OSError, ValueError) as error:
        parser.exit(1, f"回放失败：{error}\n")


if __name__ == "__main__":
    main()
