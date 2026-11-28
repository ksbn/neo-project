"""Free LLM providers behind one small client (ADR 0004): OpenRouter, Google Gemini, Groq, local Ollama.

:class:`HttpLlmClient` is composed with a :class:`Dialect` (how to build the request and where the
answer's text is), not subclassed per provider. Plain HTTP via ``requests``; no provider SDKs.

Every call has a timeout and a bounded retry with exponential backoff on transient failures (429,
5xx, timeouts, dropped connections), honouring ``Retry-After`` up to :data:`MAX_RETRY_AFTER_S`. Any
failure ends as :class:`domain.errors.LlmUnavailable` with a short reason that never contains the
API key; the caller then falls back to deterministic text.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

import requests

from planetary_defense.config import LlmConfig
from planetary_defense.domain.errors import LlmUnavailable
from planetary_defense.domain.proposals import Provider

logger = logging.getLogger(__name__)

MAX_RETRY_AFTER_S: Final = 10.0
TRANSIENT_STATUS: Final = frozenset({408, 429, 500, 502, 503, 504})
TEMPERATURE: Final = 0.2
OLLAMA_DEFAULT_URL: Final = "http://localhost:11434"


@dataclass(frozen=True)
class Request:
    url: str
    headers: dict[str, str]
    body: dict[str, Any]


@dataclass(frozen=True)
class Dialect:
    build: Callable[[LlmConfig, str, str], Request]
    text: Callable[[Mapping[str, Any]], str]


def _chat_messages(system: str, user: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _openai_chat(url: str, json_mode: bool) -> Callable[[LlmConfig, str, str], Request]:
    def build(cfg: LlmConfig, system: str, user: str) -> Request:
        body: dict[str, Any] = {"model": cfg.model, "messages": _chat_messages(system, user),
                                "temperature": TEMPERATURE}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        return Request(url, {"Authorization": f"Bearer {cfg.api_key}", "Content-Type": "application/json"}, body)

    return build


def _openai_text(data: Mapping[str, Any]) -> str:
    return data["choices"][0]["message"]["content"]


def _gemini_build(cfg: LlmConfig, system: str, user: str) -> Request:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{cfg.model}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"temperature": TEMPERATURE, "responseMimeType": "application/json"},
    }
    # The key goes in a header, not the URL, so it never lands in logs or error messages.
    return Request(url, {"x-goog-api-key": cfg.api_key or "", "Content-Type": "application/json"}, body)


def _gemini_text(data: Mapping[str, Any]) -> str:
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts)


def _ollama_build(cfg: LlmConfig, system: str, user: str) -> Request:
    base = (cfg.base_url or OLLAMA_DEFAULT_URL).rstrip("/")
    body = {"model": cfg.model, "messages": _chat_messages(system, user), "stream": False, "format": "json",
            "options": {"temperature": TEMPERATURE}}
    return Request(f"{base}/api/chat", {"Content-Type": "application/json"}, body)


def _ollama_text(data: Mapping[str, Any]) -> str:
    return data["message"]["content"]


DIALECTS: Final[dict[Provider, Dialect]] = {
    # OpenRouter routes to many models; not all honour response_format, so the prompt asks for JSON.
    "openrouter": Dialect(_openai_chat("https://openrouter.ai/api/v1/chat/completions", json_mode=False),
                          _openai_text),
    "groq": Dialect(_openai_chat("https://api.groq.com/openai/v1/chat/completions", json_mode=True), _openai_text),
    "gemini": Dialect(_gemini_build, _gemini_text),
    "ollama": Dialect(_ollama_build, _ollama_text),
}


class HttpLlmClient:
    """Satisfies :class:`application.ports.LlmClient`."""

    def __init__(self, config: LlmConfig, *, session: requests.Session | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._config = config
        self._dialect = DIALECTS[config.provider]
        self._session = session or requests.Session()
        self._sleep = sleep

    @property
    def provider(self) -> Provider:
        return self._config.provider

    @property
    def model(self) -> str:
        return self._config.model

    def complete_json(self, system: str, user: str) -> str:
        request = self._dialect.build(self._config, system, user)
        name = self._config.provider
        last = "no attempt"
        last_response: requests.Response | None = None
        for attempt in range(self._config.max_retries + 1):
            if attempt:
                self._sleep(self._delay(attempt, last_response))
            last_response = None
            try:
                last_response = self._session.post(request.url, headers=request.headers, json=request.body,
                                                   timeout=self._config.timeout_s)
            except requests.Timeout:
                last = f"{name} timed out after {self._config.timeout_s:g} s"
                continue
            except requests.ConnectionError:
                last = f"{name} could not be reached"
                continue
            except requests.RequestException as exc:
                raise LlmUnavailable(f"{name} request failed: {type(exc).__name__}") from exc
            status = last_response.status_code
            if status in TRANSIENT_STATUS:
                last = f"{name} rate-limited" if status == 429 else f"{name} answered HTTP {status}"
                continue
            if status >= 400:  # 400/401/403/404: retrying won't help
                raise LlmUnavailable(f"{name} rejected the request (HTTP {status})")
            try:
                text = self._dialect.text(last_response.json())
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise LlmUnavailable(f"{name} answered in an unexpected shape") from exc
            if not isinstance(text, str) or not text.strip():
                raise LlmUnavailable(f"{name} returned an empty answer")
            return text
        logger.warning("LLM unavailable after %d attempts: %s", self._config.max_retries + 1, last)
        raise LlmUnavailable(last)

    @staticmethod
    def _delay(attempt: int, response: requests.Response | None) -> float:
        backoff = float(2 ** (attempt - 1))  # 1 s, 2 s, ...
        if response is not None:
            try:
                return min(MAX_RETRY_AFTER_S, max(backoff, float(response.headers.get("Retry-After", ""))))
            except ValueError:
                pass
        return min(MAX_RETRY_AFTER_S, backoff)
