"""PIT 独立测试，防止最终修订值泄漏到历史。"""

from __future__ import annotations

import copy

import pandas as pd


def test_late_revision_does_not_replace_original_before_publication(panel_bundle):
    from data import PITDataLoader

    day = pd.Timestamp("2023-04-01", tz="UTC")
    revised = panel_bundle.market.loc[
        (panel_bundle.market["date"] == day)
        & (panel_bundle.market["symbol"] == "ALPHA")
    ].copy()
    original_value = float(revised.iloc[0]["circ_mcap"])
    revised["circ_mcap"] = original_value * 100
    revised["available_at"] = day + pd.Timedelta(days=3)
    bundle = copy.deepcopy(panel_bundle)
    bundle.market = pd.concat([bundle.market, revised], ignore_index=True)
    loader = PITDataLoader(bundle)
    early = loader.get_table("market", day)
    late = loader.get_table("market", day + pd.Timedelta(days=3))
    selection = lambda table: table.loc[
        (table["date"] == day) & (table["symbol"] == "ALPHA"), "circ_mcap"
    ]
    assert selection(early).tolist() == [original_value]
    assert selection(late).tolist() == [original_value * 100]


def test_snapshot_excludes_future_records_and_delayed_first_publication(panel_bundle):
    from data import PITDataLoader

    day = pd.Timestamp("2023-04-01", tz="UTC")
    bundle = copy.deepcopy(panel_bundle)
    mask = (bundle.unlocks["date"] == day) & (bundle.unlocks["symbol"] == "ALPHA")
    bundle.unlocks.loc[mask, "available_at"] = day + pd.Timedelta(days=10)
    snapshot = PITDataLoader(bundle).snapshot(day)
    for name in ("prices", "market", "derivs", "unlocks"):
        table = getattr(snapshot, name)
        assert (table["date"] <= day).all(), name
        assert (table["available_at"] <= day).all(), name
    assert not (
        (snapshot.unlocks["date"] == day) & (snapshot.unlocks["symbol"] == "ALPHA")
    ).any()


def test_historical_universe_retains_later_delisted_assets(
    panel_bundle, research_config
):
    from data import PITDataLoader, get_universe

    loader = PITDataLoader(panel_bundle)
    before, audit = get_universe(
        loader, pd.Timestamp("2023-04-20", tz="UTC"), research_config
    )
    after, _ = get_universe(
        loader, pd.Timestamp("2023-05-20", tz="UTC"), research_config
    )
    assert "DEAD" in before
    assert "DEAD" not in after
    assert "STABLE" not in before
    assert "WRAPPED" not in before
    assert "YOUNG" not in after
    assert {"symbol", "reason", "eligible"}.issubset(audit.columns)


def test_universe_is_unchanged_when_future_market_cap_is_rewritten(
    panel_bundle, research_config
):
    from data import PITDataLoader, get_universe

    day = pd.Timestamp("2023-04-20", tz="UTC")
    changed = copy.deepcopy(panel_bundle)
    changed.market.loc[changed.market["date"] > day, "circ_mcap"] = 1.0
    original, _ = get_universe(PITDataLoader(panel_bundle), day, research_config)
    actual, _ = get_universe(PITDataLoader(changed), day, research_config)
    assert original == actual
