"""执行验收的小型手算样本，无随机收益或外部报告依赖。"""

import numpy as np
import pandas as pd

from data import DataBundle, PITDataLoader


def execution_case():
    dates = pd.date_range("2024-01-01", periods=40, tz="UTC")
    symbols = ["BTC", "ALPHA", "BETA", "GAMMA", "DELTA"]
    prices, market, derivs, meta, unlocks = [], [], [], [], []
    for symbol in symbols:
        meta.append(
            {
                "symbol": symbol,
                "listing_date": dates[0] - pd.Timedelta(days=200),
                "perp_listing_date": dates[0] - pd.Timedelta(days=200),
                "delisting_date": pd.NaT,
                "is_stablecoin": False,
                "is_wrapped": False,
                "available_at": dates[0] - pd.Timedelta(days=201),
            }
        )
        for date in dates:
            prices.append(
                {
                    "date": date,
                    "symbol": symbol,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume_usd": 10_000_000.0,
                    "available_at": date,
                }
            )
            market.append(
                {
                    "date": date,
                    "symbol": symbol,
                    "circ_mcap": 1e9,
                    "sector": "L1",
                    "available_at": date,
                }
            )
            unlocks.append(
                {
                    "date": date,
                    "symbol": symbol,
                    "unlock_amount_next_30d": 0.0,
                    "circ_supply": 1e6,
                    "available_at": date,
                }
            )
            for hour in (0, 8, 16):
                event = date + pd.Timedelta(hours=hour)
                derivs.append(
                    {
                        "date": event,
                        "symbol": symbol,
                        "funding_rate_8h": 0.0,
                        "open_interest_usd": 1e7,
                        "available_at": event,
                    }
                )
    bundle = DataBundle(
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
    scores = pd.DataFrame(
        [[0.0, 2.0, -2.0, 0.5, -0.5]], index=[dates[30]], columns=symbols
    )
    config = {
        "universe": {"min_listing_days": 90, "min_adv_usd": 5e6},
        "risk": {"min_obs": 5},
        "backtest": {
            "initial_nav": 10_000.0,
            "fee_bps": 0.0,
            "slippage_bps": 0.0,
            "impact_coef": 0.0,
            "rebalance_days": 999,
            "execution_delay": 1,
            "leg_gross": 0.25,
            "long_gross": 0.25,
            "maintenance_margin_ratio": 0.1,
            "liquidation_fee_bps": 50.0,
            "min_trade_usd": 1.0,
        },
    }
    return bundle, scores, config, dates


def run_case(bundle, scores, config):
    from backtest import run_backtest

    return run_backtest(
        PITDataLoader(bundle), scores, config, portfolio_method="long_short"
    )


def diagonal_risk(symbols, betas=None):
    return {
        "covariance": pd.DataFrame(
            np.eye(len(symbols)) * 0.01, index=symbols, columns=symbols
        ),
        "beta": pd.Series(1.0 if betas is None else betas, index=symbols),
        "diagnostics": {},
    }
