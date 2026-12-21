"""Telegram notifications via environment variables.

The notifier is deliberately fail-safe: send returns False instead of raising
into caller code, resolves credentials from environment variables with legacy
aliases as fallback, and retries without a proxy on confirmed proxy connection
failure. The bot token and chat id are never written to logs.
"""
import logging
import math
import os

import requests

try:  # Support both monitoring.* imports and package-relative imports.
    from ..env_config import load_project_env
except ImportError:
    from env_config import load_project_env

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
DIRECT_PROXIES = {"http": None, "https": None}
MAX_MESSAGE_LENGTH = 4096

_TOKEN_ENV_VARS = ("TELEGRAM_BOT_TOKEN", "telapi")
_CHAT_ID_ENV_VARS = ("TELEGRAM_CHAT_ID", "chatid")


class TelegramNotifierError(RuntimeError):
    """Base class for non-fatal Telegram delivery failures."""


class TelegramTransportError(TelegramNotifierError):
    """Network-level failure such as proxy, DNS, TLS, or timeout."""

    def __init__(self, kind, retry_direct=False):
        super().__init__(kind)
        self.retry_direct = retry_direct


class TelegramAPIError(TelegramNotifierError):
    """Telegram responded with an error status or an invalid body."""


def _first_defined(value, env_names):
    if value is not None and str(value).strip():
        return str(value).strip()
    for name in env_names:
        candidate = os.getenv(name)
        if candidate is not None and candidate.strip():
            return candidate.strip()
    return None


def _validate_timeout(value):
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout must be a positive number") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive number")
    return timeout


def _clamp_text(text):
    if len(text) <= MAX_MESSAGE_LENGTH:
        return text
    return text[: MAX_MESSAGE_LENGTH - 3] + "..."


class TelegramNotifier:
    """Send plain-text messages to a Telegram chat over HTTPS."""

    def __init__(self, token=None, chat_id=None, timeout=10.0):
        load_project_env()
        self.token = _first_defined(token, _TOKEN_ENV_VARS)
        self.chat_id = _first_defined(chat_id, _CHAT_ID_ENV_VARS)
        self.timeout = _validate_timeout(timeout if timeout is not None else 10.0)

    @classmethod
    def from_env(cls, *, timeout=None):
        """Build a notifier from framework and repository .env values."""
        load_project_env()
        return cls(timeout=timeout)

    @property
    def configured(self):
        """Return True when both a bot token and a chat id are available."""
        return bool(self.token and self.chat_id)

    @property
    def endpoint_url(self):
        return f"{TELEGRAM_API_BASE}/bot{self.token}/sendMessage"

    def send(self, message):
        """Deliver message and return True on success, otherwise False."""
        if not self.configured:
            logger.warning("Telegram notifier is not configured; skipping send")
            return False

        payload = {"chat_id": self.chat_id, "text": _clamp_text(str(message))}
        url = self.endpoint_url

        try:
            self._post(url, payload, proxies=None)
            return True
        except TelegramTransportError as exc:
            if not exc.retry_direct:
                logger.warning("Telegram send failed: %s", exc)
                return False
            logger.warning("Telegram proxy connection failed; retrying directly")
        except TelegramNotifierError as exc:
            logger.warning("Telegram send failed: %s", exc)
            return False
        except Exception as exc:  # Fail safe: never propagate into caller code.
            logger.warning("Telegram send failed: %s", type(exc).__name__)
            return False

        try:
            self._post(url, payload, proxies=DIRECT_PROXIES)
            return True
        except TelegramNotifierError as exc:
            logger.warning("Telegram direct send failed: %s", exc)
        except Exception as exc:
            logger.warning("Telegram direct send failed: %s", type(exc).__name__)
        return False

    def _post(self, url, payload, proxies):
        try:
            response = requests.post(
                url, json=payload, timeout=self.timeout, proxies=proxies
            )
        except requests.RequestException as exc:
            # Never include exc: it may embed the request URL, which holds the token.
            retry_direct = isinstance(exc, (requests.exceptions.ProxyError, requests.ConnectTimeout))
            raise TelegramTransportError(type(exc).__name__, retry_direct=retry_direct) from exc

        if response.status_code >= 400:
            raise TelegramAPIError(f"HTTP {response.status_code}")

        try:
            result = response.json()
        except ValueError as exc:
            raise TelegramAPIError("Telegram returned invalid JSON") from exc

        if not isinstance(result, dict) or result.get("ok") is not True:
            raise TelegramAPIError("Telegram reported a delivery failure")

        return result
