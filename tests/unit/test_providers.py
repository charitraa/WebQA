"""The AI provider abstraction."""

from __future__ import annotations

import httpx
import pytest
from pydantic import BaseModel

from webqa.config.models import AIConfig
from webqa.providers import available_providers, get_provider
from webqa.providers.base import (
    AIProvider,
    AIResponse,
    NullProvider,
    ProviderError,
    ProviderUnavailable,
    extract_json,
)
from webqa.providers.openai import NvidiaProvider, OllamaProvider, OpenAIProvider


class Answer(BaseModel):
    name: str
    count: int


class RecordingProvider(AIProvider):
    """A provider that records what it was asked, for testing the base class."""

    name = "recording"

    def __init__(self, config: AIConfig, reply: str = "{}") -> None:
        super().__init__(config)
        self.reply = reply
        self.seen: list[tuple[str | None, str]] = []

    def _complete(self, system, prompt):
        self.seen.append((system, prompt))
        return AIResponse(text=self.reply, model="test", provider=self.name)


# -- registry -------------------------------------------------------------


def test_every_named_provider_is_constructible() -> None:
    for name in available_providers():
        provider = get_provider(AIConfig(provider=name))
        assert provider.name == name


def test_unknown_provider_degrades_to_null() -> None:
    config = AIConfig()
    config.provider = "does-not-exist"  # bypasses the Literal at construction
    assert isinstance(get_provider(config), NullProvider)


def test_null_provider_refuses_rather_than_inventing() -> None:
    provider = get_provider(AIConfig(provider="null"))
    assert not provider.is_available()
    with pytest.raises(ProviderUnavailable):
        provider.generate("anything")


def test_nvidia_defaults(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nv-test-key")
    config = AIConfig(provider="nvidia")
    provider = get_provider(config)
    assert isinstance(provider, NvidiaProvider)
    assert config.resolve_base_url() == "https://integrate.api.nvidia.com/v1"
    assert config.resolve_model() == "meta/llama-3.1-8b-instruct"
    assert provider.is_available()


def test_nvidia_without_a_key_is_unavailable(monkeypatch) -> None:
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    assert not get_provider(AIConfig(provider="nvidia")).is_available()


def test_ollama_needs_no_key(monkeypatch) -> None:
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    provider = get_provider(AIConfig(provider="ollama"))
    assert isinstance(provider, OllamaProvider)
    assert provider.is_available()


def test_model_and_base_url_can_be_overridden() -> None:
    config = AIConfig(provider="nvidia", model="nvidia/nemotron", base_url="http://localhost:9/v1/")
    assert config.resolve_model() == "nvidia/nemotron"
    assert config.resolve_base_url() == "http://localhost:9/v1"


# -- base-class behaviour -------------------------------------------------


def test_prompts_are_redacted_before_leaving_the_process() -> None:
    provider = RecordingProvider(AIConfig())
    provider.set_extra_secrets(["hunter2"])
    provider.generate("the password is hunter2 and the token is sk-abcdefghijklmnopqrst")
    _, prompt = provider.seen[0]
    assert "hunter2" not in prompt
    assert "sk-abcdefghijklmnopqrst" not in prompt


def test_context_is_capped() -> None:
    config = AIConfig(max_context_chars=200)
    provider = RecordingProvider(config)
    provider.generate("question", context="x" * 5000)
    _, prompt = provider.seen[0]
    assert len(prompt) <= 260
    assert "truncated by WebQA" in prompt


def test_usage_is_accumulated() -> None:
    class Counting(RecordingProvider):
        def _complete(self, system, prompt):
            return AIResponse(
                text="{}", model="m", provider="recording", prompt_tokens=10, completion_tokens=4
            )

    provider = Counting(AIConfig())
    provider.generate("a")
    provider.generate("b")
    assert provider.usage.requests == 2
    assert provider.usage.prompt_tokens == 20
    assert provider.usage.completion_tokens == 8


def test_structured_output_validates_against_the_schema() -> None:
    provider = RecordingProvider(AIConfig(), reply='{"name": "x", "count": 2}')
    answer = provider.structured_output(Answer, "give me an answer")
    assert isinstance(answer, Answer)
    assert answer.count == 2


def test_structured_output_rejects_mismatched_json() -> None:
    provider = RecordingProvider(AIConfig(), reply='{"name": "x"}')
    with pytest.raises(ProviderError, match="does not match the schema"):
        provider.structured_output(Answer, "go")


def test_structured_output_rejects_non_json() -> None:
    provider = RecordingProvider(AIConfig(), reply="I am afraid I cannot do that")
    with pytest.raises(ProviderError, match="did not return JSON"):
        provider.structured_output(Answer, "go")


def test_structured_output_survives_fenced_and_chatty_replies() -> None:
    reply = 'Sure!\n```json\n{"name": "y", "count": 1}\n```\nHope that helps.'
    provider = RecordingProvider(AIConfig(), reply=reply)
    assert provider.structured_output(Answer, "go").name == "y"


# -- JSON extraction ------------------------------------------------------


def test_extract_json_variants() -> None:
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('prose before {"a": 1} prose after') == {"a": 1}
    assert extract_json("[1, 2, 3]") == [1, 2, 3]
    assert extract_json("no json at all") is None
    assert extract_json("") is None


# -- HTTP behaviour -------------------------------------------------------


def test_openai_compatible_request_shape(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nv-key")
    captured: dict = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, json=json)
        return httpx.Response(
            200,
            json={
                "model": "meta/llama-3.3-70b-instruct",
                "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = get_provider(AIConfig(provider="nvidia"))
    response = provider.generate("hi", system="be terse")

    assert captured["url"] == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer nv-key"
    assert captured["json"]["messages"][0] == {"role": "system", "content": "be terse"}
    assert response.text == "hello"
    assert response.total_tokens == 7


def test_http_error_becomes_a_provider_error(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key-value-1234")

    def fake_post(url, headers=None, json=None, timeout=None):
        return httpx.Response(
            429,
            json={"error": {"message": "rate limited"}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(ProviderError, match="rate limited"):
        get_provider(AIConfig(provider="openai")).generate("hi")


def test_network_failure_becomes_a_provider_error(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key-value-1234")

    def fake_post(url, headers=None, json=None, timeout=None):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(ProviderError, match="request failed"):
        get_provider(AIConfig(provider="openai")).generate("hi")


def test_missing_key_raises_before_any_request(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    def explode(*args, **kwargs):
        raise AssertionError("no request should be attempted without a key")

    monkeypatch.setattr(httpx, "post", explode)
    with pytest.raises(ProviderUnavailable):
        OpenAIProvider(AIConfig(provider="openai")).generate("hi")
