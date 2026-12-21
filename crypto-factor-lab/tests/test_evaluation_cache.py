"""缓存不能使结果依赖调用顺序，也不能忽略标签依赖的退市元数据。"""

import pandas as pd

from data import PITDataLoader


def test_market_index_later_request_extends_cached_history(panel_bundle):
    from evaluation import _market_index

    loader = PITDataLoader(panel_bundle)
    dates = pd.date_range("2023-01-01", periods=100, tz="UTC")
    _market_index(loader, dates[:40], "BTC")
    cached = _market_index(loader, dates, "BTC")
    fresh = _market_index(PITDataLoader(panel_bundle), dates, "BTC")
    pd.testing.assert_series_equal(cached, fresh)


def test_delisting_metadata_change_invalidates_label_cache(panel_bundle):
    from evaluation import make_labels

    decision = pd.Timestamp("2023-05-06", tz="UTC")
    first = make_labels(panel_bundle, horizon=7)
    assert pd.notna(first.loc[(decision, "DEAD"), "return"])
    panel_bundle.meta.loc[panel_bundle.meta.symbol == "DEAD", "delisting_date"] = pd.NaT
    actual = make_labels(panel_bundle, horizon=7)
    assert pd.isna(actual.loc[(decision, "DEAD"), "return"]), (
        "退市变停牌后不可沿用早结算标签"
    )
