"""Anthropic provider (Messages API)."""

from __future__ import annotations

from typing import Any

import httpx

from webqa.providers.base import AIProvider, AIResponse, ProviderError, ProviderUnavailable

API_VERSION = "2023-06-01"


class AnthropicProvider(AIProvider):
    name = "anthropic"

    def is_available(self) -> bool:
        return bool(self.config.resolve_api_key())

    def _complete(self, system: str | None, prompt: str) -> AIResponse:
        key = self.config.resolve_api_key()
        if not key:
            raise ProviderUnavailable(
                "No API key for anthropic. Export ANTHROPIC_API_KEY or set `ai.api_key_env`."
            )

        base_url = self.config.resolve_base_url()
        payload: dict[str, Any] = {
            "model": self.config.resolve_model(),
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            payload["system"] = system

        try:
            response = httpx.post(
                f"{base_url}/messages",
                headers={
                    "x-api-key": key,
                    "anthropic-version": API_VERSION,
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=self.config.timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"anthropic request failed: {exc}") from exc

        if response.status_code >= 400:
            raise ProviderError(
                f"anthropic returned HTTP {response.status_code}: {response.text[:300]}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError("anthropic returned a non-JSON body") from exc

        blocks = data.get("content") or []
        text = "".join(
            block.get("text", "") for block in blocks if isinstance(block, dict)
        )
        usage = data.get("usage") or {}
        return AIResponse(
            text=text,
            model=data.get("model") or (self.config.resolve_model() or "unknown"),
            provider=self.name,
            prompt_tokens=usage.get("input_tokens"),
            completion_tokens=usage.get("output_tokens"),
            finish_reason=data.get("stop_reason"),
        )
