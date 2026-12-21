"""本地 CSV 数据导入（真实 schema 导入，非占位实现）。

目录下五张 CSV 与合成器 schema 完全一致；缺失 ``available_at`` 时按配置的
发布延迟推断，并在文档字符串中明确写出推断规则，便于后续换成交易所/数据商
导出文件时逐个表核对：

- ``prices``：默认 ``date + prices_hours``（默认 0，即 bar_end 标签即可见）。
- ``market``：默认 ``date + market_hours``（默认 6 小时，市值晚于收盘发布）。
- ``derivs``：默认 ``date + derivs_minutes``（默认 0，结算即公开）。
- ``meta``：默认 ``listing_date`` 减 3 天（上市公告早于上市）。
- ``unlocks``：默认事件日减 ``unlock_announce_days``（解锁日程提前公布）。

额外列（如 ``bar_end``、``execution_time``、``delist_reason``）会原样保留。
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pandas as pd

from .schema import TABLES, DataBundle, ensure_utc

DEFAULT_FILES: dict[str, str] = {
    "prices": "prices.csv",
    "market": "market.csv",
    "derivs": "derivs.csv",
    "meta": "meta.csv",
    "unlocks": "unlocks.csv",
}

DEFAULT_LAGS: dict[str, float] = {
    "prices_hours": 0.0,
    "market_hours": 6.0,
    "derivs_minutes": 0.0,
    "unlock_announce_days": 30.0,
}


def _csv_config(config: Mapping[str, Any] | None) -> dict:
    if not config:
        return {}
    data_section = config.get("data")
    if isinstance(data_section, Mapping) and isinstance(
        data_section.get("csv"), Mapping
    ):
        return dict(data_section["csv"])
    if isinstance(config.get("csv"), Mapping):
        return dict(config["csv"])
    return {}


def _fill_available_at(
    name: str, frame: pd.DataFrame, lags: Mapping[str, float]
) -> pd.DataFrame:
    """按表规则补 ``available_at``；已有该列时只做时间标准化。"""

    out = frame.copy()
    if "available_at" in out.columns and out["available_at"].notna().all():
        return out

    if name == "prices":
        default = ensure_utc(out["date"]) + pd.Timedelta(
            hours=float(lags["prices_hours"])
        )
    elif name == "market":
        default = ensure_utc(out["date"]) + pd.Timedelta(
            hours=float(lags["market_hours"])
        )
    elif name == "derivs":
        default = ensure_utc(out["date"]) + pd.Timedelta(
            minutes=float(lags["derivs_minutes"])
        )
    elif name == "meta":
        default = ensure_utc(out["listing_date"]) - pd.Timedelta(days=3)
    elif name == "unlocks":
        default = ensure_utc(out["date"]) - pd.Timedelta(
            days=float(lags["unlock_announce_days"])
        )
    else:  # pragma: no cover - TABLES 已限制
        raise KeyError(name)

    if "available_at" in out.columns:
        provided = ensure_utc(out["available_at"])
        out["available_at"] = provided.fillna(default)
    else:
        out["available_at"] = default
    return out


def load_bundle_from_csv(
    data_dir: str | Path,
    config: Mapping[str, Any] | None = None,
) -> DataBundle:
    """从目录读取五张 CSV 并返回 PIT 就绪的 ``DataBundle``。

    缺少文件或必需列会抛出带路径的 ``FileNotFoundError`` / ``ValueError``，
    不会静默降级成空表。
    """

    directory = Path(data_dir)
    if not directory.is_dir():
        raise FileNotFoundError(f"CSV 数据目录不存在：{directory}")

    options = _csv_config(config)
    files = {**DEFAULT_FILES, **dict(options.get("files", {}))}
    lags = {**DEFAULT_LAGS, **dict(options.get("default_lags", {}))}

    tables: dict[str, pd.DataFrame] = {}
    for name in TABLES:
        path = directory / files[name]
        if not path.is_file():
            raise FileNotFoundError(f"缺少 {name} 数据文件：{path}")
        frame = pd.read_csv(path)
        tables[name] = _fill_available_at(name, frame, lags)

    return DataBundle(**tables)


def save_bundle_to_csv(bundle: DataBundle, data_dir: str | Path) -> dict[str, str]:
    """把 bundle 落盘为可直接回读的 CSV（用于合成数据留存与对账）。"""

    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}
    for name in TABLES:
        path = directory / DEFAULT_FILES[name]
        frame = getattr(bundle, name)
        frame.to_csv(path, index=False, date_format="%Y-%m-%dT%H:%M:%S%z")
        written[name] = str(path)
    return written
