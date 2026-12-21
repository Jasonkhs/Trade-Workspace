"""读取零回收场景结果（真实引擎重跑，不再用 weights × close 估算）。

主流程在 ``reports/<dir>/zero_recovery.json`` 写入：base/zero 的 2025 OOS 收益、
OOS 差额、以及逐笔 ``delist_settlements``（units、last_close、price、recovery_mode、
settlement_pnl_usd）。本脚本只做校验与打印，不做任何金额推算。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="零回收场景结果校验")
    parser.add_argument("--config", default="configs/real_binance_v2.yaml")
    args = parser.parse_args(argv)

    import yaml

    cfg = yaml.safe_load((ROOT / args.config).read_text(encoding="utf-8"))
    out_dir = ROOT / cfg["paths"]["reports_dir"]
    path = out_dir / "zero_recovery.json"
    if not path.is_file():
        raise FileNotFoundError(f"缺少 {path}；请先运行 main.py")
    payload = json.loads(path.read_text(encoding="utf-8"))

    settlements = payload.get("settlements", [])
    for row in settlements:
        expected = float(row["units"]) * (
            float(row["price"]) - float(row["last_close"])
        )
        if abs(expected - float(row["settlement_pnl_usd"])) > 1e-6:
            raise ValueError(f"结算损益与 units/价格不一致：{row}")
        if row["recovery_mode"] != "zero":
            raise ValueError(f"场景应为 zero 回收：{row}")

    print(
        json.dumps(
            {
                "n_settlements": payload.get("n_settlements"),
                "base_oos_return": payload.get("base_oos_return"),
                "zero_oos_return": payload.get("zero_oos_return"),
                "oos_delta": payload.get("oos_delta"),
                "assumption": payload.get("assumption"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"settlements: {len(settlements)} 笔，校验通过（units×(price-last_close)）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
