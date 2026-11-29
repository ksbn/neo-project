"""The free LLM providers' chat client: one OpenAI-compatible format, auth, tool calls, bounded retry."""

from __future__ import annotations

import json

import pytest
import requests
import responses

from planetary_defense.config import LlmConfig
from planetary_defense.domain.errors import LlmUnavailable
from planetary_defense.infrastructure.llm import HttpLlmClient

OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"
GROQ = "https://api.groq.com/openai/v1/chat/completions"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
OLLAMA = "http://ollama.local:11434/v1/chat/completions"
SECRET = "sk-test-secret-123"
MESSAGES = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]
TOOLS = [{"type": "function", "function": {"name": "get_object", "parameters": {"type": "object"}}}]


def client(provider: str, model: str = "m", sleeps: list[float] | None = None, **kw) -> HttpLlmClient:
    cfg = LlmConfig(provider, model, api_key=None if provider == "ollama" else SECRET, **kw)  # type: ignore[arg-type]
    return HttpLlmClient(cfg, sleep=(sleeps.append if sleeps is not None else lambda _s: None))


def body_of(request: requests.PreparedRequest) -> dict:
    assert isinstance(request.body, (str, bytes))
    return json.loads(request.body)


def text(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


def tool_calls(*calls: tuple[str, str, object]) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": name, "arguments": args}} for cid, name, args in calls]}}]}


@pytest.mark.parametrize(("provider", "url"), [("openrouter", OPENROUTER), ("groq", GROQ), ("gemini", GEMINI)])
@responses.activate
def test_hosted_providers_share_one_format_with_a_bearer_key(provider, url):
    responses.post(url, json=text("done"))
    turn = client(provider, "some-model").chat(MESSAGES, TOOLS)
    assert (turn.content, turn.tool_calls) == ("done", ())
    sent = responses.calls[0].request
    assert sent.headers["Authorization"] == f"Bearer {SECRET}" and SECRET not in (sent.url or "")
    body = body_of(sent)
    assert body["model"] == "some-model" and body["messages"] == MESSAGES
    assert body["tools"] == TOOLS and body["tool_choice"] == "auto"


@responses.activate
def test_ollama_is_local_and_needs_no_key():
    responses.post(OLLAMA, json=text("done"))
    c = client("ollama", "llama3.2", base_url="http://ollama.local:11434/")
    c.chat(MESSAGES, TOOLS)
    assert "Authorization" not in responses.calls[0].request.headers
    assert (c.provider, c.model) == ("ollama", "llama3.2")


@responses.activate
def test_without_tools_none_are_sent():
    responses.post(GROQ, json=text("ok"))
    client("groq").chat(MESSAGES, [])
    assert "tools" not in body_of(responses.calls[0].request)


@responses.activate
def test_tool_calls_are_parsed_and_echoed_back_for_the_next_turn():
    responses.post(GROQ, json=tool_calls(("c1", "get_object", '{"neo_reference_id": "1"}'),
                                         ("c2", "past_decisions", {"limit": 3})))  # an object, as some servers send
    turn = client("groq").chat(MESSAGES, TOOLS)
    assert [(c.id, c.name, json.loads(c.arguments)) for c in turn.tool_calls] == [
        ("c1", "get_object", {"neo_reference_id": "1"}), ("c2", "past_decisions", {"limit": 3})]
    assert turn.message["role"] == "assistant"
    assert [c["function"]["arguments"] for c in turn.message["tool_calls"]] == [
        '{"neo_reference_id": "1"}', '{"limit": 3}']


@responses.activate
def test_a_tool_call_without_an_id_gets_one():
    responses.post(GEMINI, json={"choices": [{"message": {"tool_calls": [
        {"function": {"name": "skip", "arguments": "{}"}}]}}]})
    assert client("gemini").chat(MESSAGES, TOOLS).tool_calls[0].id == "call_0"


@responses.activate
def test_a_rate_limit_is_retried_with_backoff_honouring_retry_after():
    responses.post(GROQ, status=429, headers={"Retry-After": "3"})
    responses.post(GROQ, status=503)
    responses.post(GROQ, json=text("ok"))
    sleeps: list[float] = []
    assert client("groq", sleeps=sleeps).chat(MESSAGES, TOOLS).content == "ok"
    assert len(responses.calls) == 3 and sleeps == [3.0, 2.0]


@responses.activate
def test_retry_after_is_capped():
    responses.post(GROQ, status=429, headers={"Retry-After": "3600"})
    responses.post(GROQ, json=text("ok"))
    sleeps: list[float] = []
    client("groq", sleeps=sleeps).chat(MESSAGES, TOOLS)
    assert sleeps == [10.0]


@responses.activate
def test_retries_are_bounded_then_the_reason_says_what_happened():
    for _ in range(5):
        responses.post(GROQ, status=429)
    with pytest.raises(LlmUnavailable, match="groq rate-limited"):
        client("groq", max_retries=2).chat(MESSAGES, TOOLS)
    assert len(responses.calls) == 3


@responses.activate
def test_timeouts_are_retried_and_reported():
    responses.post(GROQ, body=requests.Timeout())
    responses.post(GROQ, body=requests.Timeout())
    with pytest.raises(LlmUnavailable, match="timed out after 5 s"):
        client("groq", max_retries=1, timeout_s=5).chat(MESSAGES, TOOLS)


@pytest.mark.parametrize("status", [400, 401, 403, 404])
@responses.activate
def test_a_client_error_is_not_retried_and_the_key_never_leaks(status):
    responses.post(OPENROUTER, status=status, json={"error": {"message": f"bad key {SECRET}"}})
    with pytest.raises(LlmUnavailable) as info:
        client("openrouter").chat(MESSAGES, TOOLS)
    assert len(responses.calls) == 1
    assert str(info.value) == f"openrouter rejected the request (HTTP {status})"
    assert SECRET not in repr(LlmConfig("groq", "m", api_key=SECRET))


@responses.activate
def test_a_short_provider_error_code_is_reported_but_not_its_message():
    responses.post(GROQ, status=400, json={"error": {"code": "context_length_exceeded", "message": "text " + SECRET}})
    with pytest.raises(LlmUnavailable) as info:
        client("groq").chat(MESSAGES, TOOLS)
    assert str(info.value) == "groq rejected the request (HTTP 400: context_length_exceeded)"
    assert len(responses.calls) == 1


@responses.activate
def test_a_malformed_tool_call_is_regenerated():
    """Groq rejects a tool call that doesn't match the schema (tool_use_failed); a new attempt usually works."""
    responses.post(GROQ, status=400, json={"error": {"code": "tool_use_failed", "failed_generation": "{...}"}})
    responses.post(GROQ, json=tool_calls(("c1", "decide", '{"decisions": []}')))
    sleeps: list[float] = []
    turn = client("groq", sleeps=sleeps).chat(MESSAGES, TOOLS)
    assert turn.tool_calls[0].name == "decide" and len(responses.calls) == 2 and sleeps == [1.0]


@responses.activate
def test_repeated_malformed_tool_calls_are_reported():
    for _ in range(3):
        responses.post(GROQ, status=400, json={"error": {"code": "tool_use_failed"}})
    with pytest.raises(LlmUnavailable, match="groq could not produce a valid tool call"):
        client("groq", max_retries=2).chat(MESSAGES, TOOLS)


@pytest.mark.parametrize("payload", [{"choices": []}, {"unexpected": True}, [1, 2], text("   "),
                                     {"choices": [{"message": {"tool_calls": [{"function": {}}]}}]}])
@responses.activate
def test_an_unexpected_answer_shape_is_unavailable(payload):
    responses.post(GROQ, json=payload)
    with pytest.raises(LlmUnavailable, match="unexpected shape"):
        client("groq").chat(MESSAGES, TOOLS)
