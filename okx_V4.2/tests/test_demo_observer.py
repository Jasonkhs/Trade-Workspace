"""验证模拟盘观察记录的权益、盈亏与仓位计算。"""

from decimal import Decimal

from monitoring.demo_observer import account_snapshot


class FakeClient:
    def balance(self, currency):
        assert currency == "USDT"
        return [{"details": [{"ccy": "USDT", "eq": "10012.5",
                              "availBal": "9900"}]}]

    def positions(self, instrument_type):
        assert instrument_type == "SWAP"
        return [{"instId": "BTC-USDT-SWAP", "pos": "0.16"}]


class FakeLedger:
    def snapshot(self):
        return {"totals": {
            "realized_pnl": Decimal("5"),
            "unrealized_pnl": Decimal("8"),
            "total_fees": Decimal("0.5"),
            "total_funding_fees": Decimal("0"),
        }}


def test_account_snapshot_records_profit_from_starting_equity():
    row = account_snapshot(FakeClient(), FakeLedger(), Decimal("10000"))

    assert row["equity_usdt"] == "10012.5"
    assert row["available_usdt"] == "9900"
    assert row["profit_usdt"] == "12.5"
    assert row["return_pct"] == "0.12500"
    assert row["btc_contracts"] == "0.16"
    assert row["ledger_fees_usdt"] == "0.5"
