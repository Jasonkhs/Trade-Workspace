import hashlib
import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from backtest.performance import summarize
from backtest.research_report import build_report


SOURCE = Path(__file__).resolve().parents[1] / "data" / "2026-11-16" / "okx_1H"
INST = "BTC-USDT-SWAP"


def _copy_single_instrument(tmp_path):
    for name in (f"{INST}_1H.csv", f"funding_{INST}.csv", "metadata_1H.json"):
        shutil.copy2(SOURCE / name, tmp_path / name)
    return tmp_path


def test_report_rejects_changed_candle_file(tmp_path):
    root = _copy_single_instrument(tmp_path)
    path = root / f"{INST}_1H.csv"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="modified data artifact"):
        build_report(root, [INST])


def test_report_rejects_missing_funding_settlement_even_with_updated_hash(tmp_path):
    root = _copy_single_instrument(tmp_path)
    path = root / f"funding_{INST}.csv"
    funding = pd.read_csv(path).drop(index=10)
    funding.to_csv(path, index=False)
    manifest_path = root / "metadata_1H.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for record in manifest["artifacts"]:
        if record["file"] == path.name:
            record["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="funding settlement schedule"):
        build_report(root, [INST])


def test_performance_rejects_missing_return():
    with pytest.raises(ValueError, match="finite"):
        summarize(np.array([0.01, np.nan, -0.01]))
