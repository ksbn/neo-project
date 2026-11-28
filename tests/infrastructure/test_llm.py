"""The free LLM providers' HTTP adapter: request shapes, auth, bounded retry, and failures as LlmUnavailable."""

from __future__ import annotations

import json

import pytest
import requests
import responses

from planetary_defense.config import LlmConfig
from planetary_defense.domain.errors import LlmUnavailable
from planetary_defense.infrastructure.llm import HttpLlmClient

ANSWER = '{"proposals": []}'
OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"
GROQ = "https://api.groq.com/openai/v1/chat/completions"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent"
OLLAMA = "http://ollama.local:11434/api/chat"
SECRET = "sk-test-secret-123"


def client(provider: str, model: str, sleeps: list[float] | None = None, **kw) -> HttpLlmClient:
    cfg = LlmConfig(provider, model, api_key=None if provider == "ollama" else SECRET, **kw)  # type: ignore[arg-type]
    return HttpLlmClient(cfg, sleep=(sleeps.append if sleeps is not None else lambda _s: None))


def body_of(request: requests.PreparedRequest) -> dict:
    assert isinstance(request.body, (str, bytes))
    return json.loads(request.body)


def chat(text: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


@responses.activate
def test_openrouter_sends_an_openai_chat_request_with_a_bearer_key():
    responses.post(OPENROUTER, json=chat(ANSWER))
    c = client("openrouter", "meta-llama/llama-3.3-70b-instruct:free")
    assert c.complete_json("SYS", "USER") == ANSWER
    sent = responses.calls[0].request
    assert sent.headers["Authorization"] == f"Bearer {SECRET}"
    body = body_of(sent)
    assert body["model"] == "meta-llama/llama-3.3-70b-instruct:free"
    assert body["messages"] == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "USER"}]
    assert "response_format" not in body  # not every OpenRouter model honours it
    assert (c.provider, c.model) == ("openrouter", "meta-llama/llama-3.3-70b-instruct:free")


@responses.activate
def test_groq_asks_for_json_mode():
    responses.post(GROQ, json=chat(ANSWER))
    assert client("groq", "llama-3.1-8b-instant").complete_json("S", "U") == ANSWER
    assert body_of(responses.calls[0].request)["response_format"] == {"type": "json_object"}


@responses.activate
def test_gemini_puts_the_key_in_a_header_never_the_url():
    responses.post(GEMINI, json={"candidates": [{"content": {"parts": [{"text": '{"proposals":'}, {"text": " []}"}]}}]})
    assert client("gemini", "gemini-2.0-flash").complete_json("S", "U") == '{"proposals": []}'
    sent = responses.calls[0].request
    assert sent.headers["x-goog-api-key"] == SECRET and SECRET not in (sent.url or "")
    body = body_of(sent)
    assert body["systemInstruction"] == {"parts": [{"text": "S"}]}
    assert body["generationConfig"]["responseMimeType"] == "application/json"


@responses.activate
def test_ollama_is_local_needs_no_key_and_asks_for_json():
    responses.post(OLLAMA, json={"message": {"role": "assistant", "content": ANSWER}})
    c = client("ollama", "llama3.2", base_url="http://ollama.local:11434/")
    assert c.complete_json("S", "U") == ANSWER
    sent = responses.calls[0].request
    assert "Authorization" not in sent.headers
    assert body_of(sent).items() >= {"format": "json", "stream": False, "model": "llama3.2"}.items()


@responses.activate
def test_a_rate_limit_is_retried_with_backoff_honouring_retry_after():
    responses.post(GROQ, status=429, headers={"Retry-After": "3"})
    responses.post(GROQ, status=503)
    responses.post(GROQ, json=chat(ANSWER))
    sleeps: list[float] = []
    assert client("groq", "m", sleeps).complete_json("S", "U") == ANSWER
    assert len(responses.calls) == 3
    assert sleeps == [3.0, 2.0]  # Retry-After beat the 1 s backoff; then 2 s


@responses.activate
def test_retry_after_is_capped():
    responses.post(GROQ, status=429, headers={"Retry-After": "3600"})
    responses.post(GROQ, json=chat(ANSWER))
    sleeps: list[float] = []
    client("groq", "m", sleeps).complete_json("S", "U")
    assert sleeps == [10.0]


@responses.activate
def test_retries_are_bounded_then_the_reason_says_what_happened():
    for _ in range(5):
        responses.post(GROQ, status=429)
    with pytest.raises(LlmUnavailable, match="groq rate-limited"):
        client("groq", "m", max_retries=2).complete_json("S", "U")
    assert len(responses.calls) == 3  # first try + 2 retries


@responses.activate
def test_timeouts_are_retried_and_reported():
    responses.post(GROQ, body=requests.Timeout())
    responses.post(GROQ, body=requests.Timeout())
    with pytest.raises(LlmUnavailable, match="timed out after 5 s"):
        client("groq", "m", max_retries=1, timeout_s=5).complete_json("S", "U")
    assert len(responses.calls) == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404])
@responses.activate
def test_a_client_error_is_not_retried_and_the_key_never_leaks(status):
    responses.post(OPENROUTER, status=status, json={"error": {"message": f"bad key {SECRET}"}})
    with pytest.raises(LlmUnavailable) as info:
        client("openrouter", "m").complete_json("S", "U")
    assert len(responses.calls) == 1
    assert str(info.value) == f"openrouter rejected the request (HTTP {status})"
    assert SECRET not in str(info.value) and SECRET not in repr(LlmConfig("groq", "m", api_key=SECRET))


@pytest.mark.parametrize("payload", [{"choices": []}, {"unexpected": True}, [1, 2]])
@responses.activate
def test_an_unexpected_answer_shape_is_unavailable(payload):
    responses.post(GROQ, json=payload)
    with pytest.raises(LlmUnavailable, match="unexpected shape"):
        client("groq", "m").complete_json("S", "U")


@responses.activate
def test_an_empty_answer_is_unavailable():
    responses.post(GROQ, json=chat("  "))
    with pytest.raises(LlmUnavailable, match="empty answer"):
        client("groq", "m").complete_json("S", "U")
