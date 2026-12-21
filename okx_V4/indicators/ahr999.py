"""Trailing cost basis and growth valuation for Ahr999."""

import numpy as np

from .technical import sma


def ahr999_components(price, coin_age_days, window, growth_slope, growth_intercept):
    if price.empty:
        dca_cost_basis = price.rolling(window, min_periods=window).mean()
    else:
        dca_cost_basis = sma(price, window).rename(price.name)
    growth_valuation = np.power(
        10.0, growth_slope * np.log10(coin_age_days) - growth_intercept
    )
    ahr999 = (price / dca_cost_basis) * (price / growth_valuation)
    return dca_cost_basis, growth_valuation, ahr999
