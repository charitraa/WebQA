"""Google Gemini provider (generateContent API)."""

from __future__ import annotations

from typing import Any

import httpx

from webqa.providers.base import AIProvider, AIResponse, ProviderError, ProviderUnavailable


class GeminiProvider(AIProvider):
    name = "gemini"

    def is_available(self) -> bool:
        return bool(self.config.resolve_api_key())

    def _complete(self, system: str | None, prompt: str) -> AIResponse:
        key = self.config.resolve_api_key()
        if not key:
            raise ProviderUnavailable(
                "No API key for gemini. Export GEMINI_API_KEY or set `ai.api_key_env`."
            )

        model = self.config.resolve_model()
        base_url = self.config.resolve_base_url()
        url = f"{base_url}/models/{model}:generateContent"

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": self.config.temperature,
                "maxOutputTokens": self.config.max_tokens,
            },
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}

        try:
            response = httpx.post(
                url,
                headers={"Content-Type": "application/json", "x-goog-api-key": key},
                json=payload,
                timeout=self.config.timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"gemini request failed: {exc}") from exc

        if response.status_code >= 400:
            raise ProviderError(
                f"gemini returned HTTP {response.status_code}: {response.text[:300]}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError("gemini returned a non-JSON body") from exc

        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError("gemini returned no candidates")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))

        usage = data.get("usageMetadata") or {}
        return AIResponse(
            text=text,
            model=model or "unknown",
            provider=self.name,
            prompt_tokens=usage.get("promptTokenCount"),
            completion_tokens=usage.get("candidatesTokenCount"),
            finish_reason=candidates[0].get("finishReason"),
        )
