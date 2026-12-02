"""Free LLM providers behind one chat client with tool calling (ADR 0004, ADR 0005).

OpenRouter, Groq, Google Gemini and a local Ollama all serve an OpenAI-compatible
``chat/completions`` endpoint with ``tools``, so :class:`HttpLlmClient` speaks only that format and
differs per provider just in the URL and the auth header. Plain HTTP via ``requests``; no SDKs.

Every call has a timeout and a bounded retry with exponential backoff on transient failures (429,
5xx, timeouts, dropped connections), honouring ``Retry-After`` up to :data:`MAX_RETRY_AFTER_S`. Any
failure ends as :class:`domain.errors.LlmUnavailable` with a short reason that never contains the
API key; the caller then falls back to the deterministic rules.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any, Final

import requests

from planetary_defense.application import metrics as telemetry
from planetary_defense.application.ports import ChatTurn, ToolCall
from planetary_defense.config import LlmConfig
from planetary_defense.domain.errors import LlmUnavailable
from planetary_defense.domain.proposals import Provider

logger = logging.getLogger(__name__)

MAX_RETRY_AFTER_S: Final = 10.0
TRANSIENT_STATUS: Final = frozenset({408, 429, 500, 502, 503, 504})
TEMPERATURE: Final = 0.2
OLLAMA_DEFAULT_URL: Final = "http://localhost:11434"
ENDPOINTS: Final[dict[Provider, str]] = {
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "ollama": "/v1/chat/completions",  # appended to OLLAMA_BASE_URL
}
_ERROR_CODE: Final = re.compile(r"^[a-z_]{1,40}$")


def outcome_of(reason: str) -> str:
    """A small closed set for metrics, from an LlmUnavailable reason (never its free text)."""
    for needle, outcome in (("rate-limited", "rate_limited"), ("timed out", "timeout"),
                            ("valid tool call", "bad_tool_call"), ("unexpected shape", "bad_answer"),
                            ("could not be reached", "unreachable"), ("rejected the request", "rejected")):
        if needle in reason:
            return outcome
    return "error"


def _record_tokens(provider: str, data: Any) -> None:
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return
    for field, kind in (("prompt_tokens", "prompt"), ("completion_tokens", "completion")):
        if isinstance(usage.get(field), int):
            telemetry.LLM_TOKENS.add(usage[field], {"provider": provider, "type": kind})


def endpoint(config: LlmConfig) -> str:
    if config.provider == "ollama":
        return (config.base_url or OLLAMA_DEFAULT_URL).rstrip("/") + ENDPOINTS["ollama"]
    return ENDPOINTS[config.provider]


def parse_turn(data: Mapping[str, Any]) -> ChatTurn:
    """The first choice as a :class:`ChatTurn`, with tool-call arguments normalised to JSON text."""
    message = data["choices"][0]["message"]
    content = message.get("content")
    calls = []
    for i, raw in enumerate(message.get("tool_calls") or ()):
        fn = raw["function"]
        args = fn.get("arguments")
        text = args if isinstance(args, str) else json.dumps(args or {})  # some servers send an object
        calls.append(ToolCall(id=str(raw.get("id") or f"call_{i}"), name=str(fn["name"]), arguments=text or "{}"))
    if not calls and not (isinstance(content, str) and content.strip()):
        raise ValueError("neither text nor tool calls")
    echo: dict[str, Any] = {"role": "assistant", "content": content or ""}
    if calls:
        echo["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                              for c in calls]
    return ChatTurn(content=content if isinstance(content, str) else None, tool_calls=tuple(calls), message=echo)


class HttpLlmClient:
    """Satisfies :class:`application.ports.ChatClient`."""

    def __init__(self, config: LlmConfig, *, session: requests.Session | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._config = config
        self._url = endpoint(config)
        self._session = session or requests.Session()
        self._sleep = sleep

    @property
    def provider(self) -> Provider:
        return self._config.provider

    @property
    def model(self) -> str:
        return self._config.model

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ChatTurn:
        body: dict[str, Any] = {"model": self._config.model, "messages": messages, "temperature": TEMPERATURE}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        started, outcome = time.perf_counter(), "ok"
        try:
            data = self._post(body)
            _record_tokens(self.provider, data)
            try:
                return parse_turn(data)
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise LlmUnavailable(f"{self.provider} answered in an unexpected shape") from exc
        except LlmUnavailable as exc:
            outcome = outcome_of(str(exc))
            raise
        finally:
            labels = {"provider": self.provider, "outcome": outcome}
            telemetry.LLM_REQUESTS.add(1, labels)
            telemetry.LLM_DURATION.record(time.perf_counter() - started, labels)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"
        return headers

    def _post(self, body: dict[str, Any]) -> Any:
        name = self._config.provider
        last = "no attempt"
        response: requests.Response | None = None
        for attempt in range(self._config.max_retries + 1):
            if attempt:
                self._sleep(self._delay(attempt, response))
            response = None
            try:
                response = self._session.post(self._url, headers=self._headers(), json=body,
                                              timeout=self._config.timeout_s)
            except requests.Timeout:
                last = f"{name} timed out after {self._config.timeout_s:g} s"
                continue
            except requests.ConnectionError:
                last = f"{name} could not be reached"
                continue
            except requests.RequestException as exc:
                raise LlmUnavailable(f"{name} request failed: {type(exc).__name__}") from exc
            status = response.status_code
            if status in TRANSIENT_STATUS:
                last = f"{name} rate-limited" if status == 429 else f"{name} answered HTTP {status}"
                continue
            code = self._error_code(response) if status >= 400 else None
            if status == 400 and code == "tool_use_failed":  # the model wrote a malformed tool call: regenerate
                last = f"{name} could not produce a valid tool call"
                continue
            if status >= 400:  # 400/401/403/404: retrying won't help
                raise LlmUnavailable(f"{name} rejected the request (HTTP {status}{f': {code}' if code else ''})")
            try:
                return response.json()
            except ValueError as exc:
                raise LlmUnavailable(f"{name} answered in an unexpected shape") from exc
        logger.warning("LLM unavailable after %d attempts: %s", self._config.max_retries + 1, last)
        raise LlmUnavailable(last)

    @staticmethod
    def _error_code(response: requests.Response) -> str | None:
        """A provider's short error code (e.g. Groq's ``tool_use_failed``), never its free-text message."""
        try:
            error = response.json().get("error")
            code = error.get("code") if isinstance(error, dict) else None
        except (ValueError, AttributeError):
            return None
        return code if isinstance(code, str) and _ERROR_CODE.match(code) else None

    @staticmethod
    def _delay(attempt: int, response: requests.Response | None) -> float:
        backoff = float(2 ** (attempt - 1))  # 1 s, 2 s, ...
        if response is not None:
            try:
                return min(MAX_RETRY_AFTER_S, max(backoff, float(response.headers.get("Retry-After", ""))))
            except ValueError:
                pass
        return min(MAX_RETRY_AFTER_S, backoff)
