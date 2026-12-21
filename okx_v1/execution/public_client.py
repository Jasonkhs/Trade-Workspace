"""Read-only OKX public market client placeholder. Private order methods are intentionally absent."""
import requests

class OKXPublicClient:
    def __init__(self, base_url="https://www.okx.com", timeout=15):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def candles(self, instrument, bar="1H", limit=100):
        response = requests.get(
            self.base_url + "/api/v5/market/candles",
            params={"instId": instrument, "bar": bar, "limit": str(limit)},
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != "0":
            raise RuntimeError(f"OKX API error: {payload}")
        return payload["data"]
