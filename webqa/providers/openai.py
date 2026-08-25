"""OpenAI-compatible providers.

One wire format covers OpenAI itself, NVIDIA NIM
(``https://integrate.api.nvidia.com/v1``) and a local Ollama server, so they
share an implementation and differ only in defaults.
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

    def is_available(self) -> bool:
        if not self.requires_api_key:
            return True
        return bool(self.config.resolve_api_key())

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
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
            raise ProviderError(f"No base URL configured for {self.name}.")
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
    for example ``meta/llama-3.3-70b-instruct``.
    """

    name = "nvidia"


class OllamaProvider(OpenAICompatibleProvider):
    """A local Ollama server, which needs no API key."""

    name = "ollama"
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
