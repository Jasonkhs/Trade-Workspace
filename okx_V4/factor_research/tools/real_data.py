"""真实公开数据引导：冻结 cohort + 构建 bundle + 质量报告（不跑回测）。

用法::

    .venv\\Scripts\\python.exe tools\\real_data.py --config configs/real_binance.yaml
    ... --select-only      # 只做初始 cohort 选择
    ... --smoke            # 只取 3 个符号，验证解析与校验

产物：``data_store/real/frozen/cohort_2023.json``（+sha256）、
``data_store/real/data_quality.csv/json``、``data_store/real/missing_months.json``。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml

from data.archive import BinanceVisionArchive
from data.ingest import (
    build_bundle,
    load_cohort,
    select_liquidity_cohort,
    write_cohort,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真实公开数据引导")
    parser.add_argument("--config", default="configs/real_binance.yaml")
    parser.add_argument("--select-only", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(argv)

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    bcfg = dict(cfg["data"]["binance"])
    archive = BinanceVisionArchive(
        bcfg.get("raw_dir", "data_store/real/raw"),
        min_interval=float(bcfg.get("min_interval_seconds", 0.12)),
        retries=int(bcfg.get("retries", 4)),
    )
    cohort_path = Path(bcfg["cohort_path"])
    started = time.time()

    if not cohort_path.is_file() or args.smoke:
        print(
            f"[bootstrap] 选择初始 cohort（{bcfg['select_start']}~{bcfg['select_end']}）…"
        )
        payload = select_liquidity_cohort(
            archive,
            start=str(bcfg["select_start"]),
            end=str(bcfg["select_end"]),
            top_n=int(bcfg["cohort_size"]),
            benchmark=str(bcfg["benchmark"]),
        )
        if args.smoke:
            payload["selected"] = payload["selected"][:3] + [str(bcfg["benchmark"])]
            payload["cohort_id"] += "_smoke"
        write_cohort(payload, cohort_path)
        print(
            f"[bootstrap] cohort={payload['cohort_id']} n={len(payload['selected'])} "
            f"eligible={payload['n_eligible']} archive_symbols={payload['n_archive_symbols']}"
        )
        print(f"[bootstrap] selected={payload['selected']}")
        if args.select_only:
            return 0

    cohort = load_cohort(cohort_path)
    print(f"[bootstrap] 构建 bundle：{len(cohort['selected'])} 个符号 …")
    _bundle, quality = build_bundle(
        archive,
        cohort,
        start=str(bcfg.get("warmup_start", "2022-09")),
        end=str(bcfg.get("data_end", "2025-12")),
        execution_delay_days=int(cfg.get("labels", {}).get("execution_delay_days", 2)),
    )
    out_dir = Path(cfg.get("paths", {}).get("data_dir", "data_store/real"))
    out_dir.mkdir(parents=True, exist_ok=True)
    quality.frame().to_csv(out_dir / "data_quality.csv", index=False)
    (out_dir / "data_quality.json").write_text(
        json.dumps(quality.checks, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    (out_dir / "missing_months.json").write_text(
        json.dumps(quality.missing, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(
        "[bootstrap] checks="
        + json.dumps(quality.checks, ensure_ascii=False, default=str)
    )
    print(quality.frame().to_string(index=False))
    print(
        f"[bootstrap] 完成：{time.time() - started:.1f}s，网络请求 {archive.n_requests}，"
        f"缓存命中 {archive.n_cache_hits}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
