"""Read-only public OKX universe audit for the requested research assets."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import requests
from dotenv import load_dotenv

from backtest.data_paths import dated_data_dir


ASSETS = {
    "QQQ": "QQQ", "SPY": "SPY", "闪迪": "SNDK", "苹果": "AAPL",
    "AMD": "AMD", "英伟达": "NVDA", "英特尔": "INTC",
    "黄金": "XAU", "石油_WTI": "CL", "BTC": "BTC", "ETH": "ETH",
    "SOL": "SOL", "XRP": "XRP",
}


def audit_public_instruments(session=None) -> dict:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    session = session or requests.Session()
    listings = {}
    for inst_type in ("SPOT", "SWAP"):
        response = session.get("https://www.okx.com/api/v5/public/instruments",
                               params={"instType": inst_type}, timeout=20)
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != "0" or not isinstance(payload.get("data"), list):
            raise RuntimeError(f"OKX public instrument request failed: {inst_type}")
        listings[inst_type] = {row["instId"]: row for row in payload["data"]}
    out = {}
    for label, base in ASSETS.items():
        candidates = {"SPOT": f"{base}-USDT", "SWAP": f"{base}-USDT-SWAP"}
        found = {}
        for inst_type, inst_id in candidates.items():
            row = listings[inst_type].get(inst_id)
            found[inst_type] = None if row is None else {
                key: row.get(key) for key in (
                    "instId", "state", "instType", "instCategory", "ctType",
                    "settleCcy", "ctVal", "ctValCcy", "ctMult", "minSz", "lotSz", "tickSz")
            }
        out[label] = found
    return {
        "source": "https://www.okx.com/api/v5/public/instruments",
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "scope": "Public product listing only; account permissions, margin and order capacity require private preflight.",
        "oil_mapping": "石油_WTI maps to CL; Brent BZ is a separate product.",
        "products": out,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", help="output JSON; default data/YYYY-MM-DD/instrument_audit.json")
    args = parser.parse_args()
    result = audit_public_instruments()
    target = Path(args.output) if args.output else dated_data_dir() / "instrument_audit.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(target)


if __name__ == "__main__":
    main()
