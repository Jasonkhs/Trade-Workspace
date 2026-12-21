"""数据层公共接口（契约见 ``.agentdocs/architecture.md``）。

对外固定导出：

- ``DataBundle``：五张长表的数据包。
- ``generate_synthetic(config) -> DataBundle``
- ``PITDataLoader``：``snapshot`` / ``get_table`` 只返回 as-of 当时可得的数据。
- ``get_universe(loader, date, config) -> (list[str], DataFrame)``
- ``load_bundle_from_csv`` / ``save_bundle_to_csv``：本地真实 schema CSV 导入导出。
"""

from __future__ import annotations

from .csv_loader import load_bundle_from_csv, save_bundle_to_csv
from .pit import (
    PITDataLoader,
    asof_panel,
    cutoff_for,
    label_cutoff,
    latest_known_panel,
    meta_panel,
    normalize_dates,
    to_utc_timestamp,
)
from .schema import TABLE_COLUMNS, TABLES, DataBundle, validate_bundle
from .synthetic import SyntheticParams, generate_synthetic
from .universe import (
    AUDIT_COLUMNS,
    UniverseParams,
    build_universe_panel,
    get_universe,
    universe_params,
)

__all__ = [
    "AUDIT_COLUMNS",
    "TABLES",
    "TABLE_COLUMNS",
    "DataBundle",
    "PITDataLoader",
    "SyntheticParams",
    "UniverseParams",
    "asof_panel",
    "build_universe_panel",
    "cutoff_for",
    "generate_synthetic",
    "get_universe",
    "label_cutoff",
    "latest_known_panel",
    "load_bundle_from_csv",
    "meta_panel",
    "normalize_dates",
    "save_bundle_to_csv",
    "to_utc_timestamp",
    "universe_params",
    "validate_bundle",
]
