"""OpenAI-compatible providers.

One wire format -- ``POST {base_url}/chat/completions`` with a bearer token --
covers OpenAI itself and every host that copied it: NVIDIA NIM, Groq, Mistral,
DeepSeek, OpenRouter, Together, xAI and a local Ollama server. They share one
implementation and differ only in defaults, so adding the next one is a
subclass and two dictionary entries.

Azure OpenAI speaks the same JSON but addresses it differently, so it lives in
:mod:`webqa.providers.azure` rather than being bent into this class.
"""

from __future__ import annotations

from typing import Any

import httpx

from webqa.providers.base import AIProvider, AIResponse, ProviderError, ProviderUnavailable
from webqa.util.logging import get_logger

log = get_logger("providers.openai")


class OpenAICompatibleProvider(AIProvider):
    """Chat-completions over the OpenAI wire format."""

    name = "openai"
    #: Whether a missing API key makes the provider unusable.
    requires_api_key = True
    #: Headers a specific host wants on top of the common ones.
    extra_headers: dict[str, str] = {}

    def is_available(self) -> bool:
        if not self.requires_api_key:
            return True
        return bool(self.config.resolve_api_key())

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", **self.extra_headers}
        key = self.config.resolve_api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _payload(self, system: str | None, prompt: str) -> dict[str, Any]:
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return {
            "model": self.config.resolve_model(),
            "messages": messages,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "stream": False,
        }

    def _complete(self, system: str | None, prompt: str) -> AIResponse:
        if not self.is_available():
            env_name = self.config.api_key_env or f"{self.name.upper()}_API_KEY"
            raise ProviderUnavailable(
                f"No API key for {self.name}. Export {env_name} or set `ai.api_key_env`."
            )

        base_url = self.config.resolve_base_url()
        if not base_url:
            raise ProviderError(
                f"No base URL configured for {self.name}. Set `ai.base_url` in "
                ".webqa/config.yaml."
            )
        if not self.config.resolve_model():
            raise ProviderError(
                f"No model configured for {self.name}. Set `ai.model` in "
                ".webqa/config.yaml."
            )
        url = f"{base_url}/chat/completions"

        try:
            response = httpx.post(
                url,
                headers=self._headers(),
                json=self._payload(system, prompt),
                timeout=self.config.timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name} request failed: {exc}") from exc

        if response.status_code >= 400:
            raise ProviderError(
                f"{self.name} returned HTTP {response.status_code}: "
                f"{_error_detail(response)}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(f"{self.name} returned a non-JSON body") from exc

        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(f"{self.name} returned no choices")
        message = choices[0].get("message") or {}
        text = message.get("content") or ""
        if isinstance(text, list):
            # Some gateways return content as a list of parts.
            text = "".join(part.get("text", "") for part in text if isinstance(part, dict))

        usage = data.get("usage") or {}
        return AIResponse(
            text=text,
            model=data.get("model") or (self.config.resolve_model() or "unknown"),
            provider=self.name,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            finish_reason=choices[0].get("finish_reason"),
        )


class OpenAIProvider(OpenAICompatibleProvider):
    name = "openai"


class NvidiaProvider(OpenAICompatibleProvider):
    """NVIDIA NIM / build.nvidia.com.

    OpenAI-compatible, keyed by ``NVIDIA_API_KEY``. Model ids are namespaced,
    for example ``nvidia/nemotron-3-super-120b-a12b``. NVIDIA retires models on
    a published end-of-life date and then returns HTTP 410, so a default that
    worked last month may not work today -- ``webqa status`` and the error
    itself both name the model.
    """

    name = "nvidia"


class OllamaProvider(OpenAICompatibleProvider):
    """A local Ollama server, which needs no API key."""

    name = "ollama"
    requires_api_key = False


class GroqProvider(OpenAICompatibleProvider):
    """Groq's hosted inference, keyed by ``GROQ_API_KEY``.

    Fast enough that the default ``ai.timeout`` is never the binding
    constraint. Groq rotates its catalogue; ``GET /openai/v1/models`` lists
    what it serves today.
    """

    name = "groq"


class MistralProvider(OpenAICompatibleProvider):
    """Mistral's La Plateforme, keyed by ``MISTRAL_API_KEY``."""

    name = "mistral"


class DeepSeekProvider(OpenAICompatibleProvider):
    """DeepSeek, keyed by ``DEEPSEEK_API_KEY``.

    ``deepseek-reasoner`` emits a long chain of thought before its answer;
    :func:`~webqa.providers.base.extract_json` still finds the JSON, but raise
    ``ai.max_tokens`` if replies come back truncated.
    """

    name = "deepseek"


class OpenRouterProvider(OpenAICompatibleProvider):
    """OpenRouter, a gateway in front of many vendors.

    Model ids are namespaced by vendor (``anthropic/claude-sonnet-4-5``,
    ``openai/gpt-4o-mini``). The ``X-Title`` header is what OpenRouter shows in
    its own dashboard, so runs are attributable to WebQA rather than anonymous.
    """

    name = "openrouter"
    extra_headers = {"X-Title": "WebQA"}


class TogetherProvider(OpenAICompatibleProvider):
    """Together AI, keyed by ``TOGETHER_API_KEY``."""

    name = "together"


class XAIProvider(OpenAICompatibleProvider):
    """xAI (Grok), keyed by ``XAI_API_KEY``."""

    name = "xai"


class CustomProvider(OpenAICompatibleProvider):
    """Any other OpenAI-compatible endpoint: a proxy, vLLM, LM Studio, LiteLLM.

    Nothing is assumed. There is no default endpoint, no default model and no
    default key variable, because a wrong guess here means sending an
    application's structure to a host the user never named. ``ai.base_url`` and
    ``ai.model`` are required; ``ai.api_key_env`` is optional, since a gateway
    on localhost may want no key at all.
    """

    name = "custom"
    requires_api_key = False


def _error_detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error)[:300]
        if error:
            return str(error)[:300]
        if data.get("detail"):
            return str(data["detail"])[:300]
    return str(data)[:300]
