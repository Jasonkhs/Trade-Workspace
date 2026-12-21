from execution.preflight import audit_swap_account


INST = "BTC-USDT-SWAP"
SPEC = {"instId": INST, "state": "live", "ctType": "linear",
        "settleCcy": "USDT", "ctValCcy": "BTC", "ctVal": "0.01",
        "ctMult": "1", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.1"}


class FakeClient:
    def account_config(self):
        return [{"posMode": "net_mode"}]

    def balance(self, ccy):
        return [{"details": [{"ccy": ccy, "availBal": "100"}]}]

    def instruments(self, inst_type, inst_id):
        return [SPEC]

    def account_instruments(self, inst_type, inst_id):
        return [SPEC]

    def max_size(self, inst_id, td_mode):
        return [{"instId": inst_id, "maxBuy": "2", "maxSell": "1"}]


def test_preflight_requires_private_account_and_direction_capacity():
    client = FakeClient()
    assert audit_swap_account(client, [INST])[INST]["ready"] is True
    client.max_size = lambda *_: [{"instId": INST, "maxBuy": "0", "maxSell": "0"}]
    assert audit_swap_account(client, [INST])[INST]["reason"] == "no_direction_capacity"


def test_preflight_rejects_spec_mismatch():
    client = FakeClient()
    client.account_instruments = lambda *_: [{**SPEC, "ctVal": "1"}]
    assert audit_swap_account(client, [INST])[INST]["reason"] == "public_private_spec_mismatch"
