"""OKX Demo 快照映射只用固定假响应，不连接账户。"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from position_engine.demo_adapter import (
    ObservedRows,
    SnapshotRejected,
    build_demo_decision,
    collect_demo_evidence,
)
from position_engine.pme.contracts import (
    Direction,
    ProductAllocation,
    RiskConfig,
    StrategySignal,
    Verdict,
)
from position_engine.pme.planner import plan
from position_engine.pme.risk import validate_batch


NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
MS = str(int(NOW.timestamp() * 1000))


def _fixture():
    config = RiskConfig(
        config_version="test-okx",
        venue="OKX",
        margin_mode="isolated",
        configured_perp_leverage=1,
        max_gross_exposure=Decimal("0.15"),
        max_abs_net_exposure=Decimal("0.15"),
        max_directional_btc=Decimal("0.03"),
        fixed_risk_fraction=Decimal("0.0025"),
        margin_buffer_fraction=Decimal("0.1"),
        fee_rate=Decimal("0.0005"),
        slippage_fraction=Decimal("0.0002"),
        max_liquidity_fraction=Decimal("0.1"),
        max_basis_stress_fraction=Decimal("0"),
        max_market_age_seconds=30,
        order_ttl_seconds=15,
        execution_latency_ms=0,
        allocations=(
            ProductAllocation(
                purpose="directional", spot_weight=Decimal(0), perp_weight=Decimal(1)
            ),
        ),
    )
    signal = StrategySignal(
        signal_id="test",
        strategy_version="test",
        purpose="directional",
        direction=Direction.LONG,
        event_at=NOW,
        available_at=NOW,
        expires_at=NOW + timedelta(seconds=20),
        entry_price=Decimal("50000"),
        stop_price=Decimal("49000"),
    )
    rule = {
        "instId": "BTC-USDT-SWAP",
        "groupId": "btc-group",
        "state": "live",
        "ctType": "linear",
        "settleCcy": "USDT",
        "ctValCcy": "BTC",
        "ctVal": "0.01",
        "lotSz": "0.01",
        "minSz": "0.01",
        "tickSz": "0.1",
    }
    rows = {
        "account_config": [{"posMode": "net_mode"}],
        "public_instrument": [rule],
        "account_instrument": [dict(rule)],
        "book": [{"ts": MS, "bids": [["49999.9", "100"]], "asks": [["50000", "100"]]}],
        "mark": [{"instId": "BTC-USDT-SWAP", "ts": MS, "markPx": "50000"}],
        "fee": [
            {
                "instType": "SWAP",
                "ts": MS,
                "taker": "",
                "feeGroup": [{"groupId": "btc-group", "taker": "-0.0005"}],
            }
        ],
        "margin_tiers": [
            {"instId": "BTC-USDT-SWAP", "maxSz": "1000", "maxLever": "1", "mmr": "0.01"}
        ],
        "isolated_collateral": [
            {
                "instId": "BTC-USDT-SWAP",
                "ts": MS,
                "isolatedEquity": "10000",
                "usedMargin": "0",
                "availableMargin": "10000",
            }
        ],
        "balance": [
            {
                "uTime": MS,
                "details": [
                    {
                        "ccy": "USDT",
                        "eq": "10000",
                        "availBal": "10000",
                        "imr": "0",
                        "availEq": "10000",
                    }
                ],
            }
        ],
        "positions": [],
        "pending_orders": [],
    }
    return (
        {key: ObservedRows(value, NOW) for key, value in rows.items()},
        config,
        signal,
    )


def test_complete_observed_snapshot_runs_pme_approval():
    evidence, config, signal = _fixture()
    decision = build_demo_decision(
        evidence, decision_at=NOW, config=config, signal=signal
    )
    result = plan(decision)
    assert result.intents
    assert all(
        item.verdict is Verdict.ALLOW
        for item in validate_batch(result.target, result.intents, decision)
    )


@pytest.mark.parametrize(
    "missing",
    [
        "book",
        "fee",
        "margin_tiers",
        "isolated_collateral",
        "balance",
        "positions",
        "pending_orders",
        "public_instrument",
    ],
)
def test_missing_source_rejects(missing):
    evidence, config, signal = _fixture()
    evidence.pop(missing)
    with pytest.raises(SnapshotRejected, match=f"missing_{missing}"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)


def test_future_book_and_mismatched_rules_reject():
    evidence, config, signal = _fixture()
    evidence["book"].rows[0]["ts"] = str(int(MS) + 1000)
    with pytest.raises(SnapshotRejected, match="stale_book_event"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
    evidence, config, signal = _fixture()
    evidence["account_instrument"].rows[0]["ctVal"] = "0.1"
    with pytest.raises(SnapshotRejected, match="instrument_mismatch"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)


def test_collector_uses_only_read_methods_and_requires_extra_evidence():
    evidence, _, _ = _fixture()

    class FakeClient:
        demo = True

        def account_config(self):
            return evidence["account_config"].rows

        def balance(self, _currency):
            return evidence["balance"].rows

        def positions(self, _kind):
            return evidence["positions"].rows

        def pending_orders(self, _kind):
            return evidence["pending_orders"].rows

        def instruments(self, _kind, _instrument):
            return evidence["public_instrument"].rows

        def account_instruments(self, _kind, _instrument):
            return evidence["account_instrument"].rows

        def mark_price(self, _instrument):
            return evidence["mark"].rows

        def place_order(self, **_kwargs):
            raise AssertionError("只读适配不能下单")

    with pytest.raises(SnapshotRejected, match="missing_book"):
        collect_demo_evidence(FakeClient())
    collected = collect_demo_evidence(
        FakeClient(),
        book=evidence["book"],
        fee=evidence["fee"],
        margin_tiers=evidence["margin_tiers"],
        isolated_collateral=evidence["isolated_collateral"],
    )
    assert set(collected) == set(evidence)


def test_unmapped_order_and_stale_balance_reject():
    evidence, config, signal = _fixture()
    evidence["pending_orders"].rows.append({"instId": "ETH-USDT-SWAP"})
    with pytest.raises(SnapshotRejected, match="unmapped_pending_order"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
    evidence, config, signal = _fixture()
    evidence["balance"].rows[0]["uTime"] = str(int(MS) - 31_000)
    with pytest.raises(SnapshotRejected, match="stale_balance_event"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)


def test_duplicate_or_malformed_net_position_rejects():
    evidence, config, signal = _fixture()
    position = {
        "instId": "BTC-USDT-SWAP",
        "posSide": "net",
        "mgnMode": "isolated",
        "uTime": MS,
        "pos": "1",
        "avgPx": "50000",
    }
    evidence["positions"].rows.extend([position, {**position, "pos": "-1"}])
    with pytest.raises(SnapshotRejected, match="duplicate_net_position"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
    evidence["positions"].rows[:] = [{**position, "pos": "not-a-number"}]
    with pytest.raises(SnapshotRejected, match="invalid_position"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)


def test_malformed_tiers_reject():
    evidence, config, signal = _fixture()
    evidence["margin_tiers"] = ObservedRows(
        evidence["margin_tiers"].rows, NOW.replace(tzinfo=None)
    )
    with pytest.raises(SnapshotRejected, match="stale_margin_tiers"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
    evidence, config, signal = _fixture()
    evidence["margin_tiers"].rows.append(dict(evidence["margin_tiers"].rows[0]))
    with pytest.raises(SnapshotRejected, match="nonincreasing_margin_tiers"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
    evidence, config, signal = _fixture()
    evidence["margin_tiers"].rows[0]["maxSz"] = "1"
    with pytest.raises(SnapshotRejected, match="insufficient_margin_tier_coverage"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
    evidence, config, signal = _fixture()
    evidence["margin_tiers"].rows[0] = "bad"
    with pytest.raises(SnapshotRejected, match="invalid_margin_tier_row"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)


def test_isolated_collateral_and_margin_modes_required():
    evidence, config, signal = _fixture()
    evidence.pop("isolated_collateral")
    with pytest.raises(SnapshotRejected, match="missing_isolated_collateral"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
    evidence, config, signal = _fixture()
    evidence["positions"].rows.append(
        {
            "instId": "BTC-USDT-SWAP",
            "posSide": "net",
            "mgnMode": "cross",
            "uTime": MS,
            "pos": "1",
            "avgPx": "50000",
        }
    )
    with pytest.raises(SnapshotRejected, match="position_margin_mode_mismatch"):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
    evidence, config, signal = _fixture()
    evidence["pending_orders"].rows.append(
        {
            "instId": "BTC-USDT-SWAP",
            "state": "live",
            "uTime": MS,
            "side": "buy",
            "ordType": "limit",
            "tdMode": "cross",
            "posSide": "net",
        }
    )
    with pytest.raises(
        SnapshotRejected, match="pending_margin_or_position_mode_mismatch"
    ):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        (
            lambda evidence: evidence["public_instrument"].rows[0].pop("groupId"),
            "missing_instrument_group_id",
        ),
        (
            lambda evidence: evidence["fee"].rows[0].update(instType="SPOT"),
            "fee_instrument_type_mismatch",
        ),
        (
            lambda evidence: evidence["fee"].rows[0].update(ts=str(int(MS) - 31_000)),
            "stale_fee_event",
        ),
        (
            lambda evidence: evidence["fee"].rows[0].update(feeGroup=[]),
            "fee_group_not_unique",
        ),
        (
            lambda evidence: (
                evidence["fee"].rows[0]["feeGroup"][0].update(groupId="other")
            ),
            "fee_group_not_unique",
        ),
        (
            lambda evidence: (
                evidence["fee"]
                .rows[0]["feeGroup"]
                .append({"groupId": "btc-group", "taker": "-0.0005"})
            ),
            "fee_group_not_unique",
        ),
    ],
)
def test_fee_group_must_match_unique_fresh_btc_contract(mutation, reason):
    evidence, config, signal = _fixture()
    mutation(evidence)
    with pytest.raises(SnapshotRejected, match=reason):
        build_demo_decision(evidence, decision_at=NOW, config=config, signal=signal)
