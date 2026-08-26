"""AI provider registry.

The rest of WebQA calls :func:`get_provider` and never imports a concrete
provider. Adding one means writing a class and adding a line to
:data:`PROVIDERS`.
"""

from __future__ import annotations

from webqa.config.models import AIConfig
from webqa.providers.anthropic import AnthropicProvider
from webqa.providers.azure import AzureOpenAIProvider
from webqa.providers.base import (
    AIProvider,
    AIResponse,
    NullProvider,
    ProviderError,
    ProviderUnavailable,
    Usage,
    extract_json,
)
from webqa.providers.claude_code import ClaudeCodeProvider
from webqa.providers.gemini import GeminiProvider
from webqa.providers.openai import (
    CustomProvider,
    DeepSeekProvider,
    GroqProvider,
    MistralProvider,
    NvidiaProvider,
    OllamaProvider,
    OpenAICompatibleProvider,
    OpenAIProvider,
    OpenRouterProvider,
    TogetherProvider,
    XAIProvider,
)

PROVIDERS: dict[str, type[AIProvider]] = {
    "openai": OpenAIProvider,
    "azure": AzureOpenAIProvider,
    "nvidia": NvidiaProvider,
    "groq": GroqProvider,
    "mistral": MistralProvider,
    "deepseek": DeepSeekProvider,
    "openrouter": OpenRouterProvider,
    "together": TogetherProvider,
    "xai": XAIProvider,
    "ollama": OllamaProvider,
    "anthropic": AnthropicProvider,
    "claude-code": ClaudeCodeProvider,
    "gemini": GeminiProvider,
    "custom": CustomProvider,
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


def provider_needs_endpoint(name: str) -> bool:
    """Whether an unset ``ai.base_url`` is a misconfiguration for *name*.

    A provider that runs a local executable reaches no URL, so asking it for
    an endpoint would report a problem that does not exist.
    """
    provider_class = PROVIDERS.get(name)
    return bool(getattr(provider_class, "needs_endpoint", True))


def provider_requires_key(name: str) -> bool:
    """Whether *name* needs an API key to work.

    Asked by ``webqa status`` so that "no key found" is only reported for
    providers where a missing key is actually a problem -- a local Ollama or a
    keyless gateway is fully configured with nothing exported.
    """
    provider_class = PROVIDERS.get(name)
    return bool(getattr(provider_class, "requires_api_key", True))


__all__ = [
    "AIProvider",
    "AIResponse",
    "AnthropicProvider",
    "AzureOpenAIProvider",
    "ClaudeCodeProvider",
    "CustomProvider",
    "DeepSeekProvider",
    "GeminiProvider",
    "GroqProvider",
    "MistralProvider",
    "NullProvider",
    "NvidiaProvider",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "OpenAIProvider",
    "OpenRouterProvider",
    "PROVIDERS",
    "ProviderError",
    "ProviderUnavailable",
    "TogetherProvider",
    "Usage",
    "XAIProvider",
    "available_providers",
    "provider_needs_endpoint",
    "extract_json",
    "get_provider",
    "provider_requires_key",
]
