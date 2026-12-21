"""OKX REST client: signed private endpoints and public instrument metadata.

Demo trading is enforced by x-simulated-trading: 1. This is a REST baseline,
not a complete websocket/event-driven production adapter.
"""

import os
import json
import hmac
import base64
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import requests
from dotenv import load_dotenv, dotenv_values
from requests.adapters import HTTPAdapter


def _config_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


class NetworkAccessBlocked(RuntimeError):
    """This offline build never opens a real HTTP connection."""


class _OfflineHTTPAdapter(HTTPAdapter):
    """Refuse every send before any socket or DNS work happens.

    Tests replace ``Session.request`` with a fake, so this adapter is never
    called there and mocked sessions keep working unchanged.
    """

    def send(self, request, **kwargs):
        raise NetworkAccessBlocked(
            "network access is disabled in this offline V4.2 build"
        )


def _install_offline_guard(session):
    """Mount the offline adapter only on real ``requests.Session`` objects."""
    mount = getattr(session, "mount", None)
    adapters = getattr(session, "adapters", None)
    if not callable(mount) or not isinstance(adapters, dict):
        # Duck-typed test doubles and mocks must not be touched.
        return
    adapter = _OfflineHTTPAdapter()
    mount("http://", adapter)
    mount("https://", adapter)


class OKXAPIError(RuntimeError):
    def __init__(self, code, message, payload=None):
        super().__init__(f"OKX API error {code}: {message}")
        self.code, self.payload = str(code), payload or {}


class OKXClient:
    @classmethod
    def from_demo_env(cls, path=None):
        """Use a separate Demo key file; never fall back to production keys."""
        path = (
            Path(path)
            if path is not None
            else Path(__file__).resolve().parents[1] / ".env.demo"
        )
        values = dotenv_values(path)
        keys = [
            values.get(name)
            for name in ("OKX_API_KEY", "OKX_API_SECRET", "OKX_PASSPHRASE")
        ]
        if not all(keys):
            raise RuntimeError("OKX Demo credentials are incomplete in .env.demo")
        production_path = path.parent / ".env"
        production_key = dotenv_values(production_path).get("OKX_API_KEY")
        if production_key and keys[0] == production_key:
            raise RuntimeError(
                "OKX Demo API key matches the production key in .env; "
                "create a separate Demo Trading API key and put it in .env.demo"
            )
        return cls(api_key=keys[0], api_secret=keys[1], passphrase=keys[2], demo=True)

    def __init__(
        self,
        api_key=None,
        api_secret=None,
        passphrase=None,
        demo=None,
        base_url=None,
        timeout=15,
        allow_live_orders=False,
        live_trading_enabled=False,
    ):
        load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
        self.api_key = api_key if api_key is not None else os.getenv("OKX_API_KEY", "")
        self.api_secret = (
            api_secret if api_secret is not None else os.getenv("OKX_API_SECRET", "")
        )
        self.passphrase = (
            passphrase if passphrase is not None else os.getenv("OKX_PASSPHRASE", "")
        )
        self.demo = _config_bool(
            os.getenv("OKX_DEMO", "true") if demo is None else demo
        )
        self.allow_live_orders = _config_bool(allow_live_orders)
        self.live_trading_enabled = _config_bool(live_trading_enabled)
        self.base_url = self._validate_base_url(
            base_url or os.getenv("OKX_BASE_URL", "https://www.okx.com")
        )
        self.timeout = timeout
        self.session = requests.Session()
        _install_offline_guard(self.session)

    @staticmethod
    def _validate_base_url(base_url):
        parsed = urlsplit(str(base_url))
        allowed_hosts = {
            "okx.com",
            "www.okx.com",
            "my.okx.com",
            "aws.okx.com",
            "openapi.okx.com",
            "us.okx.com",
            "eea.okx.com",
        }
        if (
            parsed.scheme.lower() != "https"
            or parsed.hostname not in allowed_hosts
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("base_url must be an official HTTPS OKX API host")
        return f"https://{parsed.hostname}"

    def _timestamp(self):
        return (
            datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

    def _request(
        self, method, path, params=None, body=None, private=False, *, exp_time=None
    ):
        method = method.upper()
        if not path.startswith("/api/v5/") or ".." in path.split("/"):
            raise ValueError("path must be a safe OKX v5 API path")
        if not self.demo and method in {"POST", "PUT", "DELETE"}:
            env_live_orders = (
                os.getenv("OKX_ALLOW_LIVE_ORDERS", "").strip().lower() == "true"
            )
            env_live_enabled = (
                os.getenv("OKX_LIVE_TRADING_ENABLED", "").strip().lower() == "true"
            )
            if not (
                self.allow_live_orders
                and self.live_trading_enabled
                and env_live_orders
                and env_live_enabled
            ):
                raise RuntimeError(
                    "Production write blocked: pass both live config flags and explicitly set "
                    "OKX_ALLOW_LIVE_ORDERS=true and OKX_LIVE_TRADING_ENABLED=true"
                )
        query = ("?" + urlencode(params, doseq=True)) if params else ""
        request_path = path + query
        body_text = (
            json.dumps(body, separators=(",", ":"), ensure_ascii=False)
            if body is not None
            else ""
        )
        headers = {"Content-Type": "application/json"}
        if exp_time is not None:
            if (
                not self.demo
                or method != "POST"
                or path != "/api/v5/trade/order"
                or type(exp_time) is not int
                or exp_time <= 0
                or not private
            ):
                raise ValueError(
                    "exp_time requires a positive epoch millisecond value and a signed Demo order"
                )
            headers["expTime"] = str(exp_time)
        if self.demo:
            headers["x-simulated-trading"] = "1"
        if private:
            if not all([self.api_key, self.api_secret, self.passphrase]):
                raise RuntimeError("Missing OKX API credentials in environment")
            ts = self._timestamp()
            prehash = ts + method + request_path + body_text
            sign = base64.b64encode(
                hmac.new(
                    self.api_secret.encode(), prehash.encode(), hashlib.sha256
                ).digest()
            ).decode()
            headers.update(
                {
                    "OK-ACCESS-KEY": self.api_key,
                    "OK-ACCESS-SIGN": sign,
                    "OK-ACCESS-TIMESTAMP": ts,
                    "OK-ACCESS-PASSPHRASE": self.passphrase,
                }
            )
        response = self.session.request(
            method,
            self.base_url + request_path,
            data=body_text if body is not None else None,
            headers=headers,
            timeout=self.timeout,
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            raise RuntimeError("OKX API redirects are blocked")
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != "0":
            raise OKXAPIError(
                payload.get("code", "unknown"), payload.get("msg", ""), payload
            )
        return payload.get("data", [])

    # Public endpoints
    def instruments(self, inst_type="SWAP", inst_id=None):
        params = {"instType": inst_type}
        if inst_id:
            params["instId"] = inst_id
        return self._request("GET", "/api/v5/public/instruments", params=params)

    def candles(self, instrument, bar="1H", limit=100):
        return self._request(
            "GET",
            "/api/v5/market/candles",
            params={"instId": instrument, "bar": bar, "limit": str(limit)},
        )

    def mark_price(self, inst_id, inst_type="SWAP"):
        return self._request(
            "GET",
            "/api/v5/public/mark-price",
            params={"instType": inst_type, "instId": inst_id},
        )

    def books(self, inst_id, depth=5):
        """只读获取盘口；数量按交易所回包的合约张数解释。"""
        if type(depth) is not int or not 1 <= depth <= 400:
            raise ValueError("depth must be an integer in [1, 400]")
        return self._request(
            "GET", "/api/v5/market/books", params={"instId": inst_id, "sz": str(depth)}
        )

    # Private account / trade endpoints
    def account_config(self):
        return self._request("GET", "/api/v5/account/config", private=True)

    def account_instruments(self, inst_type="SWAP", inst_id=None):
        params = {"instType": inst_type}
        if inst_id:
            params["instId"] = inst_id
        return self._request(
            "GET", "/api/v5/account/instruments", params=params, private=True
        )

    def balance(self, ccy="USDT"):
        return self._request(
            "GET", "/api/v5/account/balance", params={"ccy": ccy}, private=True
        )

    def trade_fee(self, inst_family):
        """只读获取合约家族费率；调用方须按合约 groupId 核对费率组。"""
        if not inst_family:
            raise ValueError("inst_family is required")
        return self._request(
            "GET",
            "/api/v5/account/trade-fee",
            params={"instType": "SWAP", "instFamily": inst_family},
            private=True,
        )

    def max_size(self, inst_id, td_mode="isolated"):
        return self._request(
            "GET",
            "/api/v5/account/max-size",
            params={"instId": inst_id, "tdMode": td_mode},
            private=True,
        )

    def set_leverage(self, inst_id, leverage=1, mgn_mode="isolated"):
        if not self.demo:
            raise RuntimeError("automatic leverage changes require OKX Demo mode")
        if type(leverage) is not int or not 1 <= leverage <= 50:
            raise ValueError("leverage must be an integer in [1, 50]")
        return self._request(
            "POST",
            "/api/v5/account/set-leverage",
            body={"instId": inst_id, "lever": str(leverage), "mgnMode": mgn_mode},
            private=True,
        )

    def positions(self, inst_type="SWAP"):
        return self._request(
            "GET",
            "/api/v5/account/positions",
            params={"instType": inst_type},
            private=True,
        )

    def pending_orders(self, inst_type="SWAP"):
        return self._request(
            "GET",
            "/api/v5/trade/orders-pending",
            params={"instType": inst_type},
            private=True,
        )

    def order(self, inst_id, cl_ord_id=None, ord_id=None):
        params = {"instId": inst_id}
        if cl_ord_id:
            params["clOrdId"] = cl_ord_id
        elif ord_id:
            params["ordId"] = ord_id
        else:
            raise ValueError("cl_ord_id or ord_id is required")
        return self._request("GET", "/api/v5/trade/order", params=params, private=True)

    def fills(self, inst_id, ord_id=None, limit=100):
        params = {"instType": "SWAP", "instId": inst_id, "limit": str(limit)}
        if ord_id:
            params["ordId"] = ord_id
        return self._request("GET", "/api/v5/trade/fills", params=params, private=True)

    def fills_history(self, inst_id, ord_id=None, limit=100):
        params = {"instType": "SWAP", "instId": inst_id, "limit": str(limit)}
        if ord_id:
            params["ordId"] = ord_id
        return self._request(
            "GET", "/api/v5/trade/fills-history", params=params, private=True
        )

    def place_order(self, **payload):
        return self._request("POST", "/api/v5/trade/order", body=payload, private=True)

    def place_algo_order(self, **payload):
        return self._request(
            "POST", "/api/v5/trade/order-algo", body=payload, private=True
        )

    def cancel_order(self, inst_id, ord_id=None, cl_ord_id=None):
        payload = {"instId": inst_id}
        if ord_id:
            payload["ordId"] = ord_id
        if cl_ord_id:
            payload["clOrdId"] = cl_ord_id
        return self._request(
            "POST", "/api/v5/trade/cancel-order", body=payload, private=True
        )

    def cancel_algo_order(self, items):
        return self._request(
            "POST", "/api/v5/trade/cancel-algos", body=items, private=True
        )

    def close_position(self, inst_id, mgn_mode="isolated", pos_side=None):
        payload = {"instId": inst_id, "mgnMode": mgn_mode}
        if pos_side and pos_side != "net":
            payload["posSide"] = pos_side
        return self._request(
            "POST", "/api/v5/trade/close-position", body=payload, private=True
        )

    def pending_algo_orders(self, ord_type="conditional"):
        return self._request(
            "GET",
            "/api/v5/trade/orders-algo-pending",
            params={"ordType": ord_type},
            private=True,
        )

    def algo_order(self, algo_id):
        if not algo_id:
            raise ValueError("algo_id is required")
        return self._request(
            "GET", "/api/v5/trade/order-algo", params={"algoId": algo_id}, private=True
        )
