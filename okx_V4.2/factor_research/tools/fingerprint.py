"""生成 v2 运行的 code/data/config 指纹，便于复现与审计。"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODE_GLOBS = [
    "main.py",
    "data/*.py",
    "factors/*.py",
    "preprocess/*.py",
    "evaluation/*.py",
    "combine/*.py",
    "risk/*.py",
    "optimize/*.py",
    "backtest/*.py",
    "reports/*.py",
    "tools/*.py",
]


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运行指纹")
    parser.add_argument("--config", default="configs/real_binance_v2.yaml")
    args = parser.parse_args(argv)

    import yaml

    cfg = yaml.safe_load((ROOT / args.config).read_text(encoding="utf-8"))
    out_dir = ROOT / cfg["paths"]["reports_dir"]
    frozen = ROOT / cfg["paths"]["frozen_dir"]

    code_files: list[Path] = []
    for pattern in CODE_GLOBS:
        code_files.extend(sorted(ROOT.glob(pattern)))
    code_files = sorted({p for p in code_files if p.is_file()})
    code_hash = sha256_bytes(
        b"".join(p.name.encode() + p.read_bytes() for p in code_files)
    )

    config_bytes = (ROOT / args.config).read_bytes()
    cohort = ROOT / cfg["data"]["binance"]["cohort_path"]
    raw = ROOT / cfg["data"]["binance"]["raw_dir"]
    zips = sorted(raw.rglob("*.zip"))
    data_hash = sha256_bytes(b"".join(p.name.encode() + p.read_bytes() for p in zips))
    provenance = raw.parent / "provenance.jsonl"

    payload = {
        "config_path": args.config,
        "config_sha256": sha256_bytes(config_bytes),
        "cohort_sha256": sha256_bytes(cohort.read_bytes()),
        "frozen_config_sha256": sha256_bytes(
            (frozen / "config_frozen.json").read_bytes()
        ),
        "provenance_sha256": sha256_bytes(provenance.read_bytes())
        if provenance.is_file()
        else None,
        "code_sha256": code_hash,
        "n_code_files": len(code_files),
        "data_sha256": data_hash,
        "n_archive_zips": len(zips),
        "archive_bytes": int(sum(p.stat().st_size for p in zips)),
        "combined_sha256": sha256_bytes(
            (sha256_bytes(config_bytes) + code_hash + data_hash).encode()
        ),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "run_fingerprint.json"
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
