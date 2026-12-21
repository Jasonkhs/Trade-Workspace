"""Read-only OKX account preflight for the configured swap universe."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import yaml

from execution.okx_client import OKXClient
from execution.preflight import audit_swap_account


DEFAULT_CONFIG = (Path(__file__).resolve().parents[1]
                  / "config" / "requested_universe.yaml")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--demo-env", type=Path,
                        help="use separate OKX Demo credentials from this file")
    parser.add_argument("--margin-mode", choices=("isolated", "cross"), default="isolated")
    args = parser.parse_args()
    config = yaml.safe_load(args.config.read_text(encoding="utf-8")) or {}
    instruments = config.get("universe", {}).get("instruments", [])
    if not isinstance(instruments, list) or not instruments:
        parser.error("config must contain a nonempty universe.instruments list")
    client = OKXClient.from_demo_env(args.demo_env) if args.demo_env else OKXClient()
    if not all((client.api_key, client.api_secret, client.passphrase)):
        print("OKX credentials are incomplete in .env", file=sys.stderr)
        return 2
    results = audit_swap_account(client, instruments, margin_mode=args.margin_mode)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(item["ready"] for item in results.values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
