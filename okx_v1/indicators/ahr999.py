"""Trailing cost basis and growth valuation for Ahr999."""

import numpy as np


def ahr999_components(price, coin_age_days, window, growth_slope, growth_intercept):
    dca_cost_basis = price.rolling(window, min_periods=window).mean()
    growth_valuation = np.power(
        10.0, growth_slope * np.log10(coin_age_days) - growth_intercept
    )
    ahr999 = (price / dca_cost_basis) * (price / growth_valuation)
    return dca_cost_basis, growth_valuation, ahr999
