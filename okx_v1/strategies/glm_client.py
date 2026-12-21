"""Small GLM Chat Completions client for optional research workflows.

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


class GLMAPIError(RuntimeError):
    """Raised when GLM is not configured or returns an invalid response."""


class GLMClient:
    """Call GLM's OpenAI-compatible Chat Completions endpoint."""

    def __init__(self, api_key=None, base_url=None, model=None, timeout=None):
        load_project_env()
        self.api_key = api_key if api_key is not None else os.getenv("GLM_API_KEY", "")
        self.base_url = (base_url or os.getenv(
            "GLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4"
        )).rstrip("/")
        self.model = model or os.getenv("GLM_MODEL", "glm-5.3-flash")
        timeout_value = timeout if timeout is not None else os.getenv("GLM_TIMEOUT_SECONDS", "30")
        try:
            self.timeout = float(timeout_value)
        except (TypeError, ValueError) as exc:
            raise ValueError("GLM_TIMEOUT_SECONDS must be a positive number") from exc
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("GLM_TIMEOUT_SECONDS must be a positive number")

    def chat_completion(self, messages, *, temperature=None, max_tokens=None):
        """Return the raw JSON response from GLM for a chat conversation."""
        if not self.api_key:
            raise GLMAPIError("GLM is not configured; set GLM_API_KEY")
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
            raise GLMAPIError("GLM returned invalid JSON") from exc
        except requests.RequestException as exc:
            # Do not include request headers or body, which may contain secrets/data.
            raise GLMAPIError(f"GLM request failed: {exc}") from exc

        if not isinstance(result, dict):
            raise GLMAPIError("GLM returned an unexpected response")
        return result

    def complete(self, messages, *, temperature=None, max_tokens=None):
        """Return the first assistant message's text content."""
        result = self.chat_completion(messages, temperature=temperature, max_tokens=max_tokens)
        try:
            content = result["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise GLMAPIError("GLM response did not contain a completion") from exc
        if not isinstance(content, str):
            raise GLMAPIError("GLM returned no text content")
        return content
