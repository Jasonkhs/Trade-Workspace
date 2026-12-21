"""横截面处理应遵守可投资币池和配置隔离。"""

from __future__ import annotations

import copy

import numpy as np
import pandas as pd


def test_preprocess_excludes_ineligible_symbols(panel_bundle, research_config):
    from data import PITDataLoader
    from preprocess import preprocess_factors

    day = pd.Timestamp("2023-04-20", tz="UTC")
    symbols = panel_bundle.meta["symbol"].tolist()
    factor = pd.DataFrame(
        [np.arange(len(symbols), dtype=float)], index=[day], columns=symbols
    )
    config = copy.deepcopy(research_config)
    config.setdefault("preprocess", {}).setdefault("universe", {})[
        "min_cross_section"
    ] = 3
    standardized, _ = preprocess_factors(
        {"dummy": factor}, PITDataLoader(panel_bundle), config
    )
    for symbol in ["STABLE", "WRAPPED", "YOUNG"]:
        result = standardized["dummy"]
        assert symbol not in result.columns or pd.isna(result.loc[day, symbol]), symbol


def test_custom_preprocess_config_does_not_mutate_defaults(panel_bundle):
    from data import PITDataLoader
    from preprocess import default_config, preprocess_factors

    before = default_config()
    day = pd.Timestamp("2023-04-20", tz="UTC")
    values = pd.DataFrame(
        [[1.0, 2.0, 3.0]], index=[day], columns=["BTC", "ALPHA", "BETA"]
    )
    preprocess_factors(
        {"test": values},
        PITDataLoader(panel_bundle),
        {"preprocess": {"winsorize": {"lower": 0.2}}},
    )
    assert default_config() == before


def test_constant_cross_section_is_zero_after_zscore():
    from preprocess import zscore_cross_section

    result = zscore_cross_section(pd.Series([4.0, 4.0, 4.0]), {"method": "zscore"})
    np.testing.assert_array_equal(result.to_numpy(), np.zeros(3))


def test_delayed_market_publication_uses_latest_known_cross_section(
    panel_bundle, research_config
):
    from data import PITDataLoader
    from preprocess import preprocess_factors

    bundle = copy.deepcopy(panel_bundle)
    bundle.market["available_at"] += pd.Timedelta(days=2)
    day = pd.Timestamp("2023-04-20", tz="UTC")
    factor = pd.DataFrame(
        [[1.0, 2.0, 4.0, 8.0, 16.0]],
        index=[day],
        columns=["BTC", "ALPHA", "BETA", "GAMMA", "DEAD"],
    )
    config = copy.deepcopy(research_config)
    config.setdefault("preprocess", {}).setdefault("universe", {})[
        "min_cross_section"
    ] = 3
    standardized, _ = preprocess_factors(
        {"dummy": factor}, PITDataLoader(bundle), config
    )
    assert standardized["dummy"].loc[day].notna().sum() >= 3, (
        "滞后发布不意味着已知历史市值不可用"
    )


def test_size_factor_keeps_information_under_self_neutralization_exemption(
    panel_bundle, research_config
):
    from data import PITDataLoader
    from preprocess import preprocess_factors

    day = pd.Timestamp("2023-04-20", tz="UTC")
    values = panel_bundle.market.loc[panel_bundle.market["date"] == day].set_index(
        "symbol"
    )["circ_mcap"]
    factor = pd.DataFrame([np.log(values)], index=[day])
    config = copy.deepcopy(research_config)
    config.setdefault("preprocess", {}).setdefault("universe", {})[
        "min_cross_section"
    ] = 3
    config["preprocess"].setdefault("winsorize", {}).update(lower=0.0, upper=1.0)
    standardized, _ = preprocess_factors(
        {"size_log_mcap": factor}, PITDataLoader(panel_bundle), config
    )
    result = standardized["size_log_mcap"].loc[day].dropna()
    assert result.nunique() > 2
    # 负向规模因子应保留明确单调方向，而不是放大浮点回归残差。
    correlation = result.corr(np.log(values).reindex(result.index), method="spearman")
    assert correlation < -0.99
