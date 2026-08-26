"""The AI provider interface.

Nothing outside this package knows which provider is configured. Providers are
constructed through :func:`webqa.providers.get_provider` and used only through
the two methods below.

Two invariants hold for every implementation:

* **Nothing secret is sent.** Prompts pass through redaction before leaving
  the process, and context is capped by ``ai.max_context_chars``.
* **Failure is explicit.** A provider that cannot answer raises
  :class:`ProviderError`; it never returns invented content.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from webqa.config.models import AIConfig
from webqa.util.logging import get_logger
from webqa.util.redaction import redact_text

log = get_logger("providers")

#: `finish_reason` values meaning the reply was cut off rather than completed.
TRUNCATED_REASONS = {"length", "max_tokens", "MAX_TOKENS"}


class ProviderError(RuntimeError):
    """The provider could not produce a usable response."""


class ProviderUnavailable(ProviderError):
    """The provider is not configured -- no API key, or no provider selected."""


@dataclass
class AIResponse:
    """A completion, plus what it cost."""

    text: str
    model: str
    provider: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    finish_reason: str | None = None
    #: Populated when the response was parsed as structured output.
    parsed: Any = None

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None and self.completion_tokens is None:
            return None
        return (self.prompt_tokens or 0) + (self.completion_tokens or 0)


@dataclass
class Usage:
    """Running token totals for a session."""

    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def record(self, response: AIResponse) -> None:
        self.requests += 1
        self.prompt_tokens += response.prompt_tokens or 0
        self.completion_tokens += response.completion_tokens or 0


class AIProvider(ABC):
    """Base class for every AI provider."""

    #: Short identifier, matching the value of ``ai.provider``.
    name: str = "base"
    #: Whether this provider reaches an HTTP endpoint. False for one that runs
    #: a local executable instead, where `ai.base_url` names no URL.
    needs_endpoint: bool = True

    def __init__(self, config: AIConfig) -> None:
        self.config = config
        self.usage = Usage()
        self._extra_secrets: list[str] = []

    # -- interface ---------------------------------------------------------

    @abstractmethod
    def _complete(self, system: str | None, prompt: str) -> AIResponse:
        """Send one request. Implemented per provider."""

    def generate(
        self, prompt: str, context: str | None = None, system: str | None = None
    ) -> AIResponse:
        """Produce free text for *prompt*, with optional *context*."""
        full_prompt = self._prepare(prompt, context)
        response = self._complete(system, full_prompt)
        self.usage.record(response)
        return response

    def structured_output(
        self,
        schema: type[BaseModel],
        prompt: str,
        context: str | None = None,
        system: str | None = None,
    ) -> BaseModel:
        """Produce output validated against a Pydantic *schema*.

        The model is asked for JSON matching the schema; the reply is parsed
        and validated here. A reply that does not validate raises
        :class:`ProviderError` rather than being coerced into something
        plausible.
        """
        instruction = (
            f"{prompt}\n\n"
            "Reply with a single JSON object and nothing else. No prose, no "
            "markdown fences. It must validate against this JSON Schema:\n"
            f"{json.dumps(schema.model_json_schema(), indent=2)}"
        )
        response = self.generate(instruction, context=context, system=system)
        payload = extract_json(response.text)
        if payload is None:
            # A reasoning model can spend its whole budget thinking and be cut
            # off before it writes any JSON. That is a limit to raise, not a
            # model that cannot follow instructions, and the two need
            # different fixes -- so say which one happened.
            if response.finish_reason in TRUNCATED_REASONS:
                raise ProviderError(
                    f"{self.name} was cut off at {self.config.max_tokens} tokens before "
                    f"returning JSON. Raise `ai.max_tokens` in .webqa/config.yaml, or "
                    f"choose a model that does not reason at length before answering."
                )
            raise ProviderError(
                f"{self.name} did not return JSON (first 200 chars: {response.text[:200]!r})"
            )
        try:
            response.parsed = schema.model_validate(payload)
        except Exception as exc:  # noqa: BLE001 - surfaced to the caller as-is
            raise ProviderError(
                f"{self.name} returned JSON that does not match the schema: {exc}"
            ) from exc
        return response.parsed

    # -- helpers -----------------------------------------------------------

    def is_available(self) -> bool:
        """Whether this provider can actually be used right now."""
        return True

    def set_extra_secrets(self, values: list[str]) -> None:
        """Literal values to scrub from prompts, such as test passwords."""
        self._extra_secrets = [v for v in values if v]

    def _prepare(self, prompt: str, context: str | None) -> str:
        """Redact and cap what is about to be sent."""
        text = prompt if not context else f"{context}\n\n---\n\n{prompt}"
        text = redact_text(text, self._extra_secrets)
        limit = self.config.max_context_chars
        if len(text) > limit:
            log.debug("truncating prompt from %d to %d characters", len(text), limit)
            head = int(limit * 0.7)
            tail = limit - head - 40
            text = f"{text[:head]}\n\n[... truncated by WebQA ...]\n\n{text[-tail:]}"
        return text

    def describe(self) -> str:
        model = self.config.resolve_model() or "unset"
        return f"{self.name}:{model}"


class NullProvider(AIProvider):
    """The provider used when none is configured.

    Every call raises, so a missing provider surfaces as an explicit message
    instead of silently degrading into invented output.
    """

    name = "null"

    def is_available(self) -> bool:
        return False

    def _complete(self, system: str | None, prompt: str) -> AIResponse:
        raise ProviderUnavailable(
            "No AI provider is configured. Set `ai.provider` in .webqa/config.yaml "
            "and export the matching API key."
        )


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> Any | None:
    """Pull a JSON value out of a model reply.

    Handles a bare object, a fenced block, and prose wrapped around either --
    all of which models produce despite instructions.
    """
    if not text:
        return None

    candidates: list[str] = [text.strip()]
    for match in _FENCE_RE.finditer(text):
        candidates.insert(0, match.group(1).strip())

    for candidate in candidates:
        try:
            return json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            pass

    # Fall back to the outermost balanced object or array.
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except (json.JSONDecodeError, ValueError):
                continue
    return None
