"""Azure OpenAI.

Azure serves the same chat-completions JSON as OpenAI, but reaches it
differently, and the three differences are the whole of this module:

* the model is a **deployment name you chose**, and it lives in the path --
  ``{endpoint}/openai/deployments/{deployment}/chat/completions``;
* the key goes in an ``api-key`` header, not ``Authorization: Bearer``;
* an ``api-version`` query parameter is mandatory, and omitting it returns a
  404 that reads as if the deployment does not exist.

Because a deployment name is not a public model id, nothing here is guessed.
``ai.base_url`` and ``ai.model`` must both be set, and the error says which one
is missing rather than sending a request that cannot succeed.
"""

from __future__ import annotations

import httpx

from webqa.providers.base import AIResponse, ProviderError, ProviderUnavailable
from webqa.providers.openai import OpenAICompatibleProvider, _error_detail
from webqa.util.logging import get_logger

log = get_logger("providers.azure")


class AzureOpenAIProvider(OpenAICompatibleProvider):
    """Azure OpenAI Service.

    ```yaml
    ai:
      provider: azure
      base_url: https://my-resource.openai.azure.com
      model: my-gpt-4o-deployment    # the deployment name, not "gpt-4o"
      api_version: "2024-10-21"
    ```

    keyed by ``AZURE_OPENAI_API_KEY``.
    """

    name = "azure"
    requires_api_key = True

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = self.config.resolve_api_key()
        if key:
            headers["api-key"] = key
        return headers

    def _payload(self, system: str | None, prompt: str) -> dict:
        # The deployment already names the model, so Azure ignores a `model`
        # field in the body. Sending one anyway is harmless but misleading.
        payload = super()._payload(system, prompt)
        payload.pop("model", None)
        return payload

    def _complete(self, system: str | None, prompt: str) -> AIResponse:
        if not self.is_available():
            env_name = self.config.api_key_env or "AZURE_OPENAI_API_KEY"
            raise ProviderUnavailable(
                f"No API key for azure. Export {env_name} or set `ai.api_key_env`."
            )

        endpoint = self.config.resolve_base_url()
        if not endpoint:
            raise ProviderError(
                "No Azure endpoint configured. Set `ai.base_url` to your resource "
                "URL, e.g. https://my-resource.openai.azure.com"
            )
        deployment = self.config.resolve_model()
        if not deployment:
            raise ProviderError(
                "No Azure deployment configured. Set `ai.model` to the name of the "
                "deployment you created in the Azure portal."
            )

        url = (
            f"{endpoint}/openai/deployments/{deployment}/chat/completions"
            f"?api-version={self.config.api_version}"
        )

        try:
            response = httpx.post(
                url,
                headers=self._headers(),
                json=self._payload(system, prompt),
                timeout=self.config.timeout,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"azure request failed: {exc}") from exc

        if response.status_code == 404:
            raise ProviderError(
                f"azure returned HTTP 404 for deployment '{deployment}'. Check the "
                f"deployment name and that api_version '{self.config.api_version}' "
                f"is one your resource supports."
            )
        if response.status_code >= 400:
            raise ProviderError(
                f"azure returned HTTP {response.status_code}: {_error_detail(response)}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError("azure returned a non-JSON body") from exc

        choices = data.get("choices") or []
        if not choices:
            # Azure's content filter returns 200 with no choices, which is a
            # refusal, not an outage. Say which it was.
            filtered = data.get("prompt_filter_results")
            detail = " (the prompt was blocked by a content filter)" if filtered else ""
            raise ProviderError(f"azure returned no choices{detail}")

        message = choices[0].get("message") or {}
        text = message.get("content") or ""
        usage = data.get("usage") or {}
        return AIResponse(
            text=text,
            model=data.get("model") or deployment,
            provider=self.name,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            finish_reason=choices[0].get("finish_reason"),
        )


__all__ = ["AzureOpenAIProvider"]
