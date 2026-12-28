"""Frozen C-P0 data contract for the 17 inner-zone OKX crypto spot pairs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

DISCLAIMER = "历史仿真，非当年实录，不构成实盘可交易证明"
MODE = "SIMULATION_ONLY"
PROJECT = "SPOT17-C-P0"
STAGE = "C-P0"
ZONE = "inner"
STRICT_ACCESS = 0
EXCLUDED_SEALED_ASSETS = 54
ROSTER_TOTAL_ASSETS = 71

INNER_START_MS = 1640995200000  # 2022-01-01T00:00:00.000Z
INNER_END_MS = 1763683200000  # 2025-11-21T00:00:00.000Z (exclusive)
MINUTE_MS = 60_000
HOUR_MS = 3_600_000
GRID_HOURS = 34_080  # (INNER_END_MS - INNER_START_MS) // HOUR_MS
GRID_CELLS = 579_360  # 17 * 34_080

EXPECTED_TOTAL_FILES = 67
EXPECTED_TOTAL_BYTES = 958_431_107
EXPECTED_TOTAL_MINUTES = 33_549_650
EXPECTED_TOTAL_ZERO_VOL = 1_534_999
EXPECTED_TOTAL_ANOMALIES = 221_880
EXPECTED_BELOW_LOW = 104_395
EXPECTED_ABOVE_HIGH = 117_485
EXPECTED_ZERO_DISAGREEMENTS = 0
EXPECTED_CLEAN_MINUTES = 31_792_771
EXPECTED_COMPLETE_HOURS = 559_160
EXPECTED_INCOMPLETE_HOURS = 1
EXPECTED_UNLISTED_HOURS = 20_199
EXPECTED_ANOMALY_HOURS = 26_347
EXPECTED_ALL_ZERO_VOL_HOURS = 153
EXPECTED_TRACE_MISMATCH_DIFF = 6
EXPECTED_TRACE_MATCHED_CHANGED = 11

SURVIVOR_BIAS_DISCLOSURE = (
    "17 个加密现货交易对源自 2026 年现存 71 项晨研名单回看，仅保留内层 [2022-01-01, 2025-11-21) "
    "有真实确认记录的 17 项，其余 54 项（TAO 及 53 项股/基/商品标的）因内层全为空而整项剔除。"
    "本池存在不可消除的 2026 幸存者偏差，仅限现货无杠杆 SIMULATION_ONLY 离线研究，严禁外推全市场。"
)

UPSTREAM_ANCHORS: dict[str, str] = {
    "data/quality/morning_inner_files.tsv": (
        "0e4d1f1e605191e7645d2ff8c0a6a4dc9afae622b67910dfeaa6a0b6b1151faa"
    ),
    "data/quality/morning_inner_issues/issues.csv.gz": (
        "d5d79ab0e1b039dceb62361b31bf20a0040ad1e7535bc901dce5318233e0702a"
    ),
    "data/quality/morning_trace_inner.json": (
        "69c237b5741ff4e1c8df270121cc5098f45c3fe31f307cf3fa424f83f327c24f"
    ),
    "protocol/MF-02/morning71.json": (
        "2ac9a96c670602bfd9588e5f1645505f2dcafea40d2d6e00de2c4f9ca3fd5d64"
    ),
}

DEFAULT_SOURCE_ROOT = Path(r"D:\Work\Trade\mf02-research")
DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True, slots=True)
class SpotContract:
    inst_id: str
    first_minute_utc: str
    first_minute_ms: int
    expected_minutes: int
    expected_zero_vol: int
    expected_anomalies: int
    expected_complete_hours: int
    expected_incomplete_hours: int
    expected_unlisted_hours: int


FROZEN_SPOTS: tuple[SpotContract, ...] = (
    SpotContract(
        "BTC-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        1_388,
        804,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "ETH-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        1_559,
        1_105,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "DOGE-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        19_835,
        4_580,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "BCH-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        174_836,
        8_616,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "XRP-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        7_105,
        1_385,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "SOL-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        18_005,
        13_248,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "LTC-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        39_666,
        7_260,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "OKB-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        69_165,
        4_294,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "AAVE-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        264_030,
        23_115,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "UNI-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        210_364,
        22_928,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "BNB-USDT",
        "2022-12-21T03:00:00.000Z",
        1671591600000,
        1_534_860,
        45_676,
        8_447,
        25_581,
        0,
        8_499,
    ),
    SpotContract(
        "TRX-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        10_203,
        10_300,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "ADA-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        87_128,
        2_642,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "AVAX-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        159_637,
        43_958,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "SUI-USDT",
        "2023-05-03T12:10:00.000Z",
        1683115800000,
        1_342_790,
        29_223,
        0,
        22_379,
        1,
        11_700,
    ),
    SpotContract(
        "FIL-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        53_553,
        14_983,
        34_080,
        0,
        0,
    ),
    SpotContract(
        "ICP-USDT",
        "2022-01-01T00:00:00.000Z",
        1640995200000,
        2_044_800,
        343_626,
        54_215,
        34_080,
        0,
        0,
    ),
)

FROZEN_SPOT_MAP: dict[str, SpotContract] = {s.inst_id: s for s in FROZEN_SPOTS}
FROZEN_SPOT_IDS: tuple[str, ...] = tuple(s.inst_id for s in FROZEN_SPOTS)

_SYMBOL_YEARS: dict[str, tuple[int, ...]] = {
    s.inst_id: (
        (2023, 2024, 2025) if s.inst_id == "SUI-USDT" else (2022, 2023, 2024, 2025)
    )
    for s in FROZEN_SPOTS
}

FROZEN_INNER_FILES: frozenset[str] = frozenset(
    f"data/inner/minute/csv/{inst_id}/{year}.csv.gz"
    for inst_id, years in _SYMBOL_YEARS.items()
    for year in years
)

FROZEN_SOURCE_WHITELIST: frozenset[str] = (
    frozenset(UPSTREAM_ANCHORS) | FROZEN_INNER_FILES
)

EXPECTED_PANEL_COLUMNS: tuple[str, ...] = (
    "inst_id",
    "hour_ts",
    "hour_utc",
    "status",
    "bar_count",
    "open",
    "high",
    "low",
    "close",
    "vol",
    "vol_ccy",
    "vol_quote",
    "zero_vol_minutes",
    "all_zero_vol",
    "anomaly_minutes",
    "below_low_minutes",
    "above_high_minutes",
    "has_anomaly",
    "trace_flag",
    "strict_access",
)

EXPECTED_SHA256SUMS_FILES: frozenset[str] = frozenset(
    {
        "data/c_p0/hourly_panel.sqlite3",
        "evidence/c_p0/panel_manifest.json",
        "evidence/c_p0/panel_summary.csv",
    }
)
