"""AI provider registry.

The rest of WebQA calls :func:`get_provider` and never imports a concrete
provider. Adding one means writing a class and adding a line to
:data:`PROVIDERS`.
"""

from __future__ import annotations

from webqa.config.models import AIConfig
from webqa.providers.anthropic import AnthropicProvider
from webqa.providers.base import (
    AIProvider,
    AIResponse,
    NullProvider,
    ProviderError,
    ProviderUnavailable,
    Usage,
    extract_json,
)
from webqa.providers.gemini import GeminiProvider
from webqa.providers.openai import (
    NvidiaProvider,
    OllamaProvider,
    OpenAICompatibleProvider,
    OpenAIProvider,
)

PROVIDERS: dict[str, type[AIProvider]] = {
    "openai": OpenAIProvider,
    "nvidia": NvidiaProvider,
    "ollama": OllamaProvider,
    "anthropic": AnthropicProvider,
    "gemini": GeminiProvider,
    "null": NullProvider,
}


def get_provider(config: AIConfig) -> AIProvider:
    """Build the provider named by *config*.

    An unknown name yields a :class:`NullProvider`, so a typo degrades to
    "AI unavailable" rather than crashing a scan.
    """
    provider_class = PROVIDERS.get(config.provider, NullProvider)
    return provider_class(config)


def available_providers() -> list[str]:
    return [name for name in PROVIDERS if name != "null"]


__all__ = [
    "AIProvider",
    "AIResponse",
    "AnthropicProvider",
    "GeminiProvider",
    "NullProvider",
    "NvidiaProvider",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "OpenAIProvider",
    "PROVIDERS",
    "ProviderError",
    "ProviderUnavailable",
    "Usage",
    "available_providers",
    "extract_json",
    "get_provider",
]
