"""The AI provider abstraction."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import BaseModel

from webqa.config.models import AIConfig
from webqa.providers import available_providers, get_provider, provider_requires_key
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
    assert config.resolve_model() == "nvidia/nemotron-3-nano-30b-a3b"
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


# -- the provider catalogue -----------------------------------------------

#: provider -> (key env var, base URL, default model)
CATALOGUE = {
    "openai": ("OPENAI_API_KEY", "https://api.openai.com/v1", "gpt-4o-mini"),
    "nvidia": (
        "NVIDIA_API_KEY",
        "https://integrate.api.nvidia.com/v1",
        "nvidia/nemotron-3-nano-30b-a3b",
    ),
    "groq": ("GROQ_API_KEY", "https://api.groq.com/openai/v1", "openai/gpt-oss-20b"),
    "mistral": ("MISTRAL_API_KEY", "https://api.mistral.ai/v1", "mistral-small-latest"),
    "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com/v1", "deepseek-chat"),
    "openrouter": ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1", "openai/gpt-4o-mini"),
    "together": (
        "TOGETHER_API_KEY",
        "https://api.together.xyz/v1",
        "meta-llama/Llama-3.3-70B-Instruct-Turbo",
    ),
    "xai": ("XAI_API_KEY", "https://api.x.ai/v1", "grok-2-latest"),
    "anthropic": ("ANTHROPIC_API_KEY", "https://api.anthropic.com/v1", "claude-sonnet-4-5"),
    "gemini": (
        "GEMINI_API_KEY",
        "https://generativelanguage.googleapis.com/v1beta",
        "gemini-2.0-flash",
    ),
    "ollama": (None, "http://localhost:11434/v1", "llama3.1"),
}


@pytest.mark.parametrize("provider_name", sorted(CATALOGUE))
def test_documented_defaults(provider_name, monkeypatch) -> None:
    """Every provider the docs list resolves the endpoint and model they claim."""
    key_env, base_url, model = CATALOGUE[provider_name]
    config = AIConfig(provider=provider_name)
    assert config.resolve_base_url() == base_url
    assert config.resolve_model() == model

    if key_env is None:
        return
    monkeypatch.delenv(key_env, raising=False)
    assert not get_provider(config).is_available()
    monkeypatch.setenv(key_env, "a-test-key")
    assert get_provider(config).is_available()


@pytest.mark.parametrize("provider_name", ["azure", "custom"])
def test_deployment_providers_guess_nothing(provider_name) -> None:
    """Azure and a custom gateway have no defaults, on purpose.

    Guessing either would send the analysis to a host the user never named.
    """
    config = AIConfig(provider=provider_name)
    assert config.resolve_base_url() is None
    assert config.resolve_model() is None


def test_keyless_providers_are_reported_as_such() -> None:
    assert provider_requires_key("openai")
    assert provider_requires_key("azure")
    assert not provider_requires_key("ollama")
    assert not provider_requires_key("custom")


def test_every_provider_has_a_distinct_name() -> None:
    names = [get_provider(AIConfig(provider=n)).name for n in available_providers()]
    assert len(names) == len(set(names))


# -- Groq / OpenRouter / custom -------------------------------------------


def test_openrouter_identifies_itself(monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    captured: dict = {}

    monkeypatch.setattr(httpx, "post", _recording_post(captured))
    get_provider(AIConfig(provider="openrouter")).generate("hi")

    assert captured["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured["headers"]["X-Title"] == "WebQA"
    assert captured["headers"]["Authorization"] == "Bearer or-key"


def test_groq_uses_its_own_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk-key")
    captured: dict = {}
    monkeypatch.setattr(httpx, "post", _recording_post(captured))
    get_provider(AIConfig(provider="groq")).generate("hi")

    assert captured["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert captured["json"]["model"] == "openai/gpt-oss-20b"


def test_custom_provider_needs_no_key_but_does_need_an_endpoint(monkeypatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("no request should be attempted without an endpoint")

    monkeypatch.setattr(httpx, "post", explode)
    provider = get_provider(AIConfig(provider="custom"))
    assert provider.is_available()
    with pytest.raises(ProviderError, match="base_url"):
        provider.generate("hi")


def test_custom_provider_needs_a_model(monkeypatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("no request should be attempted without a model")

    monkeypatch.setattr(httpx, "post", explode)
    config = AIConfig(provider="custom", base_url="http://localhost:8080/v1")
    with pytest.raises(ProviderError, match="model"):
        get_provider(config).generate("hi")


def test_custom_provider_reaches_a_local_gateway(monkeypatch) -> None:
    captured: dict = {}
    monkeypatch.setattr(httpx, "post", _recording_post(captured))
    config = AIConfig(
        provider="custom", base_url="http://localhost:8080/v1/", model="my-model"
    )
    response = get_provider(config).generate("hi")

    assert captured["url"] == "http://localhost:8080/v1/chat/completions"
    assert "Authorization" not in captured["headers"]
    assert response.provider == "custom"


def test_custom_provider_uses_the_key_env_it_was_given(monkeypatch) -> None:
    monkeypatch.setenv("MY_GATEWAY_TOKEN", "gateway-secret")
    captured: dict = {}
    monkeypatch.setattr(httpx, "post", _recording_post(captured))
    config = AIConfig(
        provider="custom",
        base_url="http://localhost:8080/v1",
        model="my-model",
        api_key_env="MY_GATEWAY_TOKEN",
    )
    get_provider(config).generate("hi")
    assert captured["headers"]["Authorization"] == "Bearer gateway-secret"


# -- Azure ----------------------------------------------------------------


def test_azure_addresses_a_deployment(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-key")
    captured: dict = {}
    monkeypatch.setattr(httpx, "post", _recording_post(captured))

    config = AIConfig(
        provider="azure",
        base_url="https://my-resource.openai.azure.com",
        model="my-gpt-4o-deployment",
        api_version="2024-10-21",
    )
    response = get_provider(config).generate("hi", system="be terse")

    assert captured["url"] == (
        "https://my-resource.openai.azure.com/openai/deployments/"
        "my-gpt-4o-deployment/chat/completions?api-version=2024-10-21"
    )
    # Azure keys go in their own header, never as a bearer token.
    assert captured["headers"]["api-key"] == "azure-key"
    assert "Authorization" not in captured["headers"]
    # The deployment names the model, so the body must not repeat it.
    assert "model" not in captured["json"]
    assert captured["json"]["messages"][0] == {"role": "system", "content": "be terse"}
    assert response.provider == "azure"


def test_azure_without_an_endpoint_says_so(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-key")

    def explode(*args, **kwargs):
        raise AssertionError("no request should be attempted without an endpoint")

    monkeypatch.setattr(httpx, "post", explode)
    with pytest.raises(ProviderError, match="base_url"):
        get_provider(AIConfig(provider="azure", model="dep")).generate("hi")


def test_azure_without_a_deployment_says_so(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-key")

    def explode(*args, **kwargs):
        raise AssertionError("no request should be attempted without a deployment")

    monkeypatch.setattr(httpx, "post", explode)
    config = AIConfig(provider="azure", base_url="https://my-resource.openai.azure.com")
    with pytest.raises(ProviderError, match="deployment"):
        get_provider(config).generate("hi")


def test_azure_404_blames_the_deployment_not_the_network(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-key")

    def fake_post(url, headers=None, json=None, timeout=None):
        return httpx.Response(404, json={}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    config = AIConfig(
        provider="azure", base_url="https://r.openai.azure.com", model="missing-dep"
    )
    with pytest.raises(ProviderError, match="missing-dep"):
        get_provider(config).generate("hi")


def test_azure_content_filter_is_reported_as_a_refusal(monkeypatch) -> None:
    """Azure returns 200 with no choices when a filter blocks the prompt."""
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-key")

    def fake_post(url, headers=None, json=None, timeout=None):
        return httpx.Response(
            200,
            json={"choices": [], "prompt_filter_results": [{"content_filter_results": {}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    config = AIConfig(provider="azure", base_url="https://r.openai.azure.com", model="dep")
    with pytest.raises(ProviderError, match="content filter"):
        get_provider(config).generate("hi")


def test_azure_missing_key_raises_before_any_request(monkeypatch) -> None:
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)

    def explode(*args, **kwargs):
        raise AssertionError("no request should be attempted without a key")

    monkeypatch.setattr(httpx, "post", explode)
    config = AIConfig(provider="azure", base_url="https://r.openai.azure.com", model="dep")
    with pytest.raises(ProviderUnavailable):
        get_provider(config).generate("hi")


def _recording_post(captured: dict):
    """An ``httpx.post`` stand-in that records the call and returns a valid reply."""

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, json=json)
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
            request=httpx.Request("POST", url),
        )

    return fake_post


def test_a_truncated_reply_is_reported_as_truncation(monkeypatch) -> None:
    """A reasoning model cut off mid-thought needs a different fix than one
    that ignored the instruction, so the two errors must not read alike."""
    config = AIConfig(provider="null", max_tokens=64)
    provider = RecordingProvider(config, reply="We need to output a JSON object matching")
    provider._truncated = True

    def complete(system, prompt):
        return AIResponse(
            text=provider.reply, model="test", provider="recording", finish_reason="length"
        )

    monkeypatch.setattr(provider, "_complete", complete)
    with pytest.raises(ProviderError, match="cut off at 64 tokens"):
        provider.structured_output(Answer, "give me an answer")


def test_a_complete_reply_without_json_is_reported_as_such(monkeypatch) -> None:
    provider = RecordingProvider(AIConfig(provider="null"), reply="I would rather not.")

    def complete(system, prompt):
        return AIResponse(
            text=provider.reply, model="test", provider="recording", finish_reason="stop"
        )

    monkeypatch.setattr(provider, "_complete", complete)
    with pytest.raises(ProviderError, match="did not return JSON"):
        provider.structured_output(Answer, "give me an answer")


# -- Claude Code (subscription, not API) ----------------------------------


def test_claude_code_needs_neither_key_nor_endpoint() -> None:
    """A Pro subscription has no API key, and a subprocess has no URL."""
    from webqa.providers import provider_needs_endpoint

    assert not provider_requires_key("claude-code")
    assert not provider_needs_endpoint("claude-code")
    # An alias, so the CLI resolves it to a current model rather than a
    # pinned id that can reach end of life.
    assert AIConfig(provider="claude-code").resolve_model() == "sonnet"


def test_claude_code_is_unavailable_without_the_cli(monkeypatch) -> None:
    from webqa.providers import claude_code

    monkeypatch.setattr(claude_code.shutil, "which", lambda _name: None)
    provider = get_provider(AIConfig(provider="claude-code"))
    assert not provider.is_available()
    with pytest.raises(ProviderUnavailable, match="claude"):
        provider.generate("hi")


def test_claude_code_disables_tools_and_pipes_the_prompt(monkeypatch) -> None:
    """Claude Code is an agent; here it must be only a text generator."""
    from webqa.providers import claude_code

    seen: dict = {}

    def fake_run(command, input=None, **kwargs):
        seen.update(command=command, input=input)
        return _CompletedProcess(
            0,
            json.dumps(
                {
                    "is_error": False,
                    "result": "hello",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 3, "output_tokens": 4},
                }
            ),
        )

    monkeypatch.setattr(claude_code.shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(claude_code.subprocess, "run", fake_run)

    response = get_provider(AIConfig(provider="claude-code")).generate(
        "analyse this", system="Be terse."
    )

    assert "--disallowed-tools" in seen["command"]
    for tool in ("Bash", "Edit", "Write", "Read"):
        assert tool in seen["command"], tool
    # A 60k-character analysis would exceed the argument limit, so the prompt
    # goes on stdin rather than argv.
    assert seen["input"] == "analyse this"
    assert "analyse this" not in " ".join(seen["command"])
    assert "--append-system-prompt" in seen["command"]

    assert response.text == "hello"
    assert response.provider == "claude-code"
    assert response.total_tokens == 7


def test_claude_code_reports_a_cli_failure_verbatim(monkeypatch) -> None:
    from webqa.providers import claude_code

    monkeypatch.setattr(claude_code.shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(
        claude_code.subprocess,
        "run",
        lambda *a, **k: _CompletedProcess(1, "", "Usage limit reached"),
    )
    with pytest.raises(ProviderError, match="Usage limit reached"):
        get_provider(AIConfig(provider="claude-code")).generate("hi")


def test_claude_code_surfaces_an_error_result(monkeypatch) -> None:
    from webqa.providers import claude_code

    monkeypatch.setattr(claude_code.shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(
        claude_code.subprocess,
        "run",
        lambda *a, **k: _CompletedProcess(
            0, json.dumps({"is_error": True, "result": "credit balance too low"})
        ),
    )
    with pytest.raises(ProviderError, match="credit balance"):
        get_provider(AIConfig(provider="claude-code")).generate("hi")


def test_claude_code_tolerates_a_warning_beside_its_json(monkeypatch) -> None:
    """The CLI sometimes prints a diagnostic line next to its JSON."""
    from webqa.providers import claude_code

    noisy = (
        "Client.listTools() called but server does not advertise tools capability\n"
        + json.dumps({"is_error": False, "result": "ok", "usage": {}})
    )
    monkeypatch.setattr(claude_code.shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(
        claude_code.subprocess, "run", lambda *a, **k: _CompletedProcess(0, noisy)
    )
    assert get_provider(AIConfig(provider="claude-code")).generate("hi").text == "ok"


def test_claude_code_timeout_names_the_setting(monkeypatch) -> None:
    import subprocess as sp

    from webqa.providers import claude_code

    def explode(*args, **kwargs):
        raise sp.TimeoutExpired(cmd="claude", timeout=5)

    monkeypatch.setattr(claude_code.shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(claude_code.subprocess, "run", explode)
    config = AIConfig(provider="claude-code", timeout=5)
    with pytest.raises(ProviderError, match="ai.timeout"):
        get_provider(config).generate("hi")


class _CompletedProcess:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
