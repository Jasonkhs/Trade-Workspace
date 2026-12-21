"""八个因子的原始值由封闭公式独立复算。"""

import copy

import numpy as np
import pandas as pd
import pytest

from data import PITDataLoader
from factors import compute_factors


def test_eight_factors_match_closed_form_values(panel_bundle, research_config):
    bundle = copy.deepcopy(panel_bundle)
    decision = pd.Timestamp("2023-04-20", tz="UTC")
    bundle.unlocks = pd.DataFrame(
        [
            {
                "date": decision + pd.Timedelta(days=10),
                "symbol": "ALPHA",
                "unlock_amount_next_30d": 2000.0,
                "circ_supply": 1e6,
                "available_at": decision - pd.Timedelta(days=5),
            }
        ]
    )
    values = compute_factors(
        PITDataLoader(bundle), pd.DatetimeIndex([decision]), research_config
    )
    position = (decision - pd.Timestamp("2023-01-01", tz="UTC")).days
    expected = {
        "momentum_30d": np.exp(0.002 * 27) - 1,
        "reversal_3d": np.exp(0.002 * 3) - 1,
        "size_log_mcap": np.log(2e9),
        "max_30d": np.exp(0.002) - 1,
        "amihud_illiq_30d": (np.exp(0.002) - 1) / 1e7 * 1e9,
        "funding_rate_7d": 0.0002,
        "oi_mcap_change_7d": (1 + position * 0.01) / (1 + (position - 7) * 0.01) - 1,
        "unlock_30d_ratio": 0.002,
    }
    assert values.keys() == expected.keys()
    for name, value in expected.items():
        assert values[name].loc[decision, "ALPHA"] == pytest.approx(
            value, rel=1e-8, abs=1e-12
        ), name
