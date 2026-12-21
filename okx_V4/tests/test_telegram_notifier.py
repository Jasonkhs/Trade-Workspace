"""Focused tests for the fail-safe Telegram notifier."""
import os
import sys

import pytest
import requests
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from monitoring.telegram_notifier import (
    DIRECT_PROXIES,
    TelegramAPIError,
    TelegramNotifier,
    TelegramTransportError,
)


@pytest.fixture(autouse=True)
def _disable_env_file_loading():
    with patch("monitoring.telegram_notifier.load_project_env", lambda: None):
        yield


def test_not_configured_without_credentials():
    with patch.dict(os.environ, {}, clear=True):
        notifier = TelegramNotifier()
    assert notifier.configured is False
    assert notifier.send("ignored") is False


def test_configured_with_explicit_credentials():
    notifier = TelegramNotifier(token="tok", chat_id="123")
    assert notifier.configured is True


def test_legacy_aliases_fall_back_to_env():
    with patch.dict(os.environ, {"telapi": "legacy-token", "chatid": "legacy-chat"}, clear=True):
        notifier = TelegramNotifier()
    assert notifier.token == "legacy-token"
    assert notifier.chat_id == "legacy-chat"
    assert notifier.configured is True


def test_canonical_env_takes_precedence_over_legacy():
    env = {
        "TELEGRAM_BOT_TOKEN": "canonical-token",
        "TELEGRAM_CHAT_ID": "canonical-chat",
        "telapi": "legacy-token",
        "chatid": "legacy-chat",
    }
    with patch.dict(os.environ, env, clear=True):
        notifier = TelegramNotifier()
    assert notifier.token == "canonical-token"
    assert notifier.chat_id == "canonical-chat"


def test_from_env_uses_environment_variables():
    with patch.dict(os.environ, {"telapi": "t", "chatid": "c"}, clear=True):
        notifier = TelegramNotifier.from_env()
    assert notifier.configured is True
    assert (notifier.token, notifier.chat_id) == ("t", "c")


def test_send_posts_json_over_https_and_returns_true():
    notifier = TelegramNotifier(token="tok", chat_id="123", timeout=5)
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True}
    with patch("monitoring.telegram_notifier.requests.post", return_value=response) as post:
        assert notifier.send("hello") is True
    args, kwargs = post.call_args
    assert args[0] == "https://api.telegram.org/bottok/sendMessage"
    assert kwargs["json"] == {"chat_id": "123", "text": "hello"}
    assert kwargs["timeout"] == 5
    assert kwargs["proxies"] is None


def test_send_retries_without_proxy_on_transport_error():
    notifier = TelegramNotifier(token="tok", chat_id="123")
    success = Mock(status_code=200)
    success.json.return_value = {"ok": True}
    side_effects = [requests.exceptions.ProxyError("proxy down"), success]
    with patch("monitoring.telegram_notifier.requests.post", side_effect=side_effects) as post:
        assert notifier.send("hello") is True
    assert post.call_count == 2
    assert post.call_args_list[0].kwargs["proxies"] is None
    assert post.call_args_list[1].kwargs["proxies"] == DIRECT_PROXIES


def test_read_timeout_does_not_retry_and_duplicate_alert():
    notifier = TelegramNotifier(token="tok", chat_id="123")
    with patch("monitoring.telegram_notifier.requests.post",
               side_effect=requests.ReadTimeout("delivery uncertain")) as post:
        assert notifier.send("hello") is False
    assert post.call_count == 1


def test_send_does_not_retry_on_api_error():
    notifier = TelegramNotifier(token="tok", chat_id="123")
    response = Mock(status_code=401)
    response.json.return_value = {"ok": False}
    with patch("monitoring.telegram_notifier.requests.post", return_value=response) as post:
        assert notifier.send("hello") is False
    assert post.call_count == 1


def test_send_returns_false_when_api_reports_not_ok():
    notifier = TelegramNotifier(token="tok", chat_id="123")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": False, "description": "bad"}
    with patch("monitoring.telegram_notifier.requests.post", return_value=response) as post:
        assert notifier.send("hello") is False
    assert post.call_count == 1


def test_long_message_is_truncated_to_telegram_limit():
    notifier = TelegramNotifier(token="tok", chat_id="123")
    response = Mock(status_code=200)
    response.json.return_value = {"ok": True}
    with patch("monitoring.telegram_notifier.requests.post", return_value=response) as post:
        notifier.send("x" * 5000)
    assert len(post.call_args.kwargs["json"]["text"]) == 4096


@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), "nope"])
def test_invalid_timeout_raises_value_error(bad):
    with pytest.raises(ValueError):
        TelegramNotifier(token="tok", chat_id="123", timeout=bad)


def test_transport_error_message_does_not_leak_credentials():
    notifier = TelegramNotifier(token="supersecret", chat_id="secretchat")
    with patch("monitoring.telegram_notifier.requests.post", side_effect=requests.ConnectionError("boom")):
        with pytest.raises(TelegramTransportError) as excinfo:
            notifier._post(notifier.endpoint_url, {}, None)
    message = str(excinfo.value)
    assert "supersecret" not in message
    assert "secretchat" not in message


def test_api_error_message_does_not_leak_credentials():
    notifier = TelegramNotifier(token="supersecret", chat_id="secretchat")
    response = Mock(status_code=500)
    with patch("monitoring.telegram_notifier.requests.post", return_value=response):
        with pytest.raises(TelegramAPIError) as excinfo:
            notifier._post(notifier.endpoint_url, {}, None)
    message = str(excinfo.value)
    assert "supersecret" not in message
    assert "secretchat" not in message
