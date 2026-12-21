"""Date-organized backtest data locations (Asia/Shanghai local calendar)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path


DATA_ROOT = Path(__file__).resolve().parents[1] / "data"
SHANGHAI = timezone(timedelta(hours=8))


def dated_data_dir(now: datetime | None = None) -> Path:
    clock = now or datetime.now(SHANGHAI)
    return DATA_ROOT / clock.astimezone(SHANGHAI).strftime("%Y-%m-%d")


def latest_dataset(name: str) -> Path:
    """Find the newest dated snapshot of a named dataset, without creating it."""
    if not name or Path(name).name != name:
        raise ValueError("dataset name must be a single directory name")
    candidates = sorted(
        (folder / name for folder in DATA_ROOT.iterdir()
         if folder.is_dir() and _valid_date(folder.name) and (folder / name).is_dir()),
        reverse=True,
    ) if DATA_ROOT.exists() else []
    if not candidates:
        raise FileNotFoundError(f"no dated {name} dataset found under {DATA_ROOT}")
    return candidates[0]


def snapshot_dir(config_path: str | Path, bar: str) -> Path:
    """Choose a dated dataset folder from the config identity and bar."""
    stem = Path(config_path).stem
    aliases = {"settings": "okx", "requested_universe": "requested",
               "btc_ahr_hourly": "btc_ahr"}
    name = aliases.get(stem, stem)
    if not name.replace("_", "").isalnum() or not bar.replace("_", "").isalnum():
        raise ValueError("invalid config or bar name for snapshot folder")
    return dated_data_dir() / f"{name}_{bar}"


def _valid_date(value: str) -> bool:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") == value
    except ValueError:
        return False
