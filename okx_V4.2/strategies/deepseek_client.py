"""Small DeepSeek Chat Completions client for optional research workflows.

This client is deliberately not connected to order execution. Model output must
not be treated as a trading signal or used to bypass the risk manager.
"""
import math
import os

import requests

try:  # Support both `strategies.*` imports from the project root and package imports.
    from ..env_config import load_project_env
except ImportError:
    from env_config import load_project_env


class DeepSeekAPIError(RuntimeError):
    """Raised when DeepSeek is not configured or returns an invalid response."""


class DeepSeekClient:
    """Call DeepSeek's OpenAI-compatible Chat Completions endpoint."""

    def __init__(self, api_key=None, base_url=None, model=None, timeout=None):
        load_project_env()
        self.api_key = api_key if api_key is not None else os.getenv("DEEPSEEK_API_KEY", "")
        self.base_url = (base_url or os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")).rstrip("/")
        self.model = model or os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
        timeout_value = timeout if timeout is not None else os.getenv("DEEPSEEK_TIMEOUT_SECONDS", "30")
        try:
            self.timeout = float(timeout_value)
        except (TypeError, ValueError) as exc:
            raise ValueError("DEEPSEEK_TIMEOUT_SECONDS must be a positive number") from exc
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("DEEPSEEK_TIMEOUT_SECONDS must be a positive number")

    def chat_completion(self, messages, *, temperature=None, max_tokens=None):
        """Return the raw JSON response from DeepSeek for a chat conversation."""
        if not self.api_key:
            raise DeepSeekAPIError("DeepSeek is not configured; set DEEPSEEK_API_KEY")
        if not isinstance(messages, list) or not messages:
            raise ValueError("messages must be a non-empty list")

        payload = {"model": self.model, "messages": messages}
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        try:
            response = requests.post(
                f"{self.base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=self.timeout,
            )
            response.raise_for_status()
            result = response.json()
        except ValueError as exc:
            raise DeepSeekAPIError("DeepSeek returned invalid JSON") from exc
        except requests.RequestException as exc:
            # Do not include request headers or body, which may contain secrets/data.
            raise DeepSeekAPIError(f"DeepSeek request failed: {exc}") from exc

        if not isinstance(result, dict):
            raise DeepSeekAPIError("DeepSeek returned an unexpected response")
        return result

    def complete(self, messages, *, temperature=None, max_tokens=None):
        """Return the first assistant message's text content."""
        result = self.chat_completion(messages, temperature=temperature, max_tokens=max_tokens)
        try:
            content = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise DeepSeekAPIError("DeepSeek response did not contain a completion") from exc
        if not isinstance(content, str):
            raise DeepSeekAPIError("DeepSeek returned no text content")
        return content
