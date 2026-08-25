"""Ollama provider.

Ollama exposes an OpenAI-compatible endpoint, so the implementation lives in
:mod:`webqa.providers.openai` and is re-exported here to match the documented
module layout.
"""

from __future__ import annotations

from webqa.providers.openai import OllamaProvider

__all__ = ["OllamaProvider"]
