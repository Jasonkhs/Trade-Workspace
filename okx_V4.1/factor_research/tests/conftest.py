"""独立验收样本：明确发布时点、退市及资金费率事件。"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture
def panel_bundle():
    """返回价格增长率与事件日期均可手算的完整数据包。"""
    from data import DataBundle

    dates = pd.date_range("2023-01-01", periods=150, tz="UTC")
    symbols = ["BTC", "ALPHA", "BETA", "GAMMA", "DEAD", "STABLE", "WRAPPED", "YOUNG"]
    prices, market, derivs, meta, unlocks = [], [], [], [], []
    for offset, symbol in enumerate(symbols):
        growth = 0.001 * (offset + 1)
        listing = dates[120] if symbol == "YOUNG" else dates[0] - pd.Timedelta(days=120)
        delisting = dates[130] if symbol == "DEAD" else pd.NaT
        meta.append(
            {
                "symbol": symbol,
                "listing_date": listing,
                "perp_listing_date": dates[100],
                "delisting_date": delisting,
                "is_stablecoin": symbol == "STABLE",
                "is_wrapped": symbol == "WRAPPED",
                "available_at": dates[0] - pd.Timedelta(days=121),
            }
        )
        for position, date in enumerate(dates):
            if date < listing or (pd.notna(delisting) and date > delisting):
                continue
            close = 100 * np.exp(growth * position)
            if date == delisting:
                close = 0.01
            open_price = 100 * np.exp(growth * (position - 0.5))
            prices.append(
                {
                    "date": date,
                    "symbol": symbol,
                    "open": open_price,
                    "high": max(open_price, close) * 1.01,
                    "low": min(open_price, close) * 0.99,
                    "close": close,
                    "volume_usd": 10_000_000.0,
                    "available_at": date,
                }
            )
            market.append(
                {
                    "date": date,
                    "symbol": symbol,
                    "circ_mcap": 1e9 * (offset + 1),
                    "sector": "L1" if offset % 2 == 0 else "DeFi",
                    "available_at": date,
                }
            )
            unlocks.append(
                {
                    "date": date,
                    "symbol": symbol,
                    "unlock_amount_next_30d": 1000.0 * (offset + 1),
                    "circ_supply": 1_000_000.0,
                    "available_at": date,
                }
            )
            for hours in (0, 8, 16):
                event = date + pd.Timedelta(hours=hours)
                derivs.append(
                    {
                        "date": event,
                        "symbol": symbol,
                        "funding_rate_8h": 0.0001 * (offset + 1),
                        "open_interest_usd": 10_000_000.0 * (1 + position * 0.01),
                        "available_at": event,
                    }
                )
    return DataBundle(
        **{
            name: pd.DataFrame(rows)
            for name, rows in {
                "prices": prices,
                "market": market,
                "derivs": derivs,
                "meta": meta,
                "unlocks": unlocks,
            }.items()
        }
    )


@pytest.fixture
def research_config():
    """使用真实默认配置，不在测试里复制一套默认参数。"""
    import yaml

    with (ROOT / "configs" / "default.yaml").open(encoding="utf-8") as stream:
        return copy.deepcopy(yaml.safe_load(stream))
