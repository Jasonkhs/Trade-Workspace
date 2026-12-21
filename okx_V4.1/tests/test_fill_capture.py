import pytest

from execution.fill_capture import capture_order_fills


class FakeClient:
    def __init__(self):
        self.order_row = {"instId": "BTC-USDT-SWAP", "clOrdId": "cid1",
                          "ordId": "oid1", "accFillSz": "2"}
        self.fill_rows = [
            {"instId": "BTC-USDT-SWAP", "ordId": "oid1", "fillId": "f1",
             "side": "buy", "fillSz": "1", "fillPx": "100", "fee": "-0.05",
             "feeCcy": "USDT", "ts": "1000"},
            {"instId": "BTC-USDT-SWAP", "ordId": "oid1", "fillId": "f2",
             "side": "buy", "fillSz": "1", "fillPx": "101", "fee": "-0.05",
             "feeCcy": "USDT", "ts": "1001"},
        ]

    def order(self, inst_id, cl_ord_id):
        return [self.order_row]

    def fills(self, inst_id, ord_id, limit):
        return self.fill_rows

    def fills_history(self, inst_id, ord_id, limit):
        return self.fill_rows


def test_capture_reconciles_partial_fills_and_signed_fees():
    _, fills = capture_order_fills(FakeClient(), "BTC-USDT-SWAP", "cid1")
    assert [row["fill_id"] for row in fills] == ["f1", "f2"]
    assert [row["fee_usdt"] for row in fills] == ["0.05", "0.05"]


def test_capture_rejects_missing_execution_and_wrong_fee_currency():
    client = FakeClient()
    client.fill_rows = client.fill_rows[:1]
    with pytest.raises(RuntimeError, match="do not reconcile"):
        capture_order_fills(client, "BTC-USDT-SWAP", "cid1")
    client = FakeClient()
    client.fill_rows[0]["feeCcy"] = "BTC"
    with pytest.raises(RuntimeError, match="non-USDT"):
        capture_order_fills(client, "BTC-USDT-SWAP", "cid1")


def test_capture_accepts_okx_bill_id_when_fill_id_is_absent():
    client = FakeClient()
    for index, row in enumerate(client.fill_rows, start=1):
        row.pop("fillId")
        row["billId"] = f"bill-{index}"
        row["tradeId"] = f"trade-{index}"

    _, fills = capture_order_fills(client, "BTC-USDT-SWAP", "cid1")

    assert [row["fill_id"] for row in fills] == ["bill-1", "bill-2"]
