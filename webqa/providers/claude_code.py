"""Claude via the Claude Code CLI, on a Pro/Max subscription.

A Claude Pro or Max subscription is **not** API access -- those are billed
separately, and there is no API key to put in ``ai.api_key_env``. What a
subscription does include is the Claude Code CLI, which authenticates against
the same account and has a non-interactive mode. This provider drives that:

    echo "<prompt>" | claude -p --output-format json --model sonnet

so WebQA gets a completion without an API key, and no credential passes
through WebQA at all -- the CLI holds the session.

Three things to know before choosing it.

**It spends your subscription's limits, not API credits.** Bulk automated use
is what those limits exist to bound; a plan of forty tests is fine, a loop is
not. If you hit the limit, the CLI says so and WebQA reports it verbatim.

**It is slower.** Every call spawns a process and starts an agent session,
which costs a couple of seconds before any token is generated. Compared with
an HTTP provider it is roughly an order of magnitude more latency per call.

**Its tools are switched off here.** Claude Code is an agent that can read and
edit files; this provider wants a text generator. Tool use is disabled on
every invocation, so a prompt that happens to name a path cannot cause the CLI
to go and read it. Source that WebQA sends is what the analyzer chose to send,
capped and redacted like every other provider.
"""

from __future__ import annotations

import json
import shutil
import subprocess

from webqa.providers.base import AIProvider, AIResponse, ProviderError, ProviderUnavailable
from webqa.util.logging import get_logger

log = get_logger("providers.claude_code")

#: The CLI accepts these aliases and resolves them to current models itself,
#: which is why they are preferred over a pinned model id that can go stale.
MODEL_ALIASES = {"sonnet", "haiku", "opus"}

#: Every tool the agent could otherwise reach for. WebQA wants prose, not an
#: agent acting on the project.
DISABLED_TOOLS = (
    "Bash", "Edit", "Write", "Read", "Glob", "Grep", "WebFetch", "WebSearch",
    "NotebookEdit", "Task", "TodoWrite",
)


class ClaudeCodeProvider(AIProvider):
    """Completions from the ``claude`` CLI rather than an HTTP endpoint."""

    name = "claude-code"
    requires_api_key = False
    #: There is no URL to configure: `ai.base_url` optionally names the
    #: executable when it is not simply `claude`.
    needs_endpoint = False

    def executable(self) -> str | None:
        return shutil.which(self.config.base_url or "claude")

    def is_available(self) -> bool:
        """Whether the CLI exists. Whether it is *logged in* is a separate
        question, answered by the first call rather than guessed at here."""
        return self.executable() is not None

    def _command(self, system: str | None) -> list[str]:
        command = [
            self.executable() or "claude",
            "-p",
            "--output-format",
            "json",
            "--disallowed-tools",
            *DISABLED_TOOLS,
        ]
        model = self.config.resolve_model()
        if model:
            command += ["--model", model]
        if system:
            command += ["--append-system-prompt", system]
        return command

    def _complete(self, system: str | None, prompt: str) -> AIResponse:
        if not self.is_available():
            raise ProviderUnavailable(
                "The `claude` CLI is not on PATH. Install Claude Code and run "
                "`claude login`, or set `ai.base_url` to the executable's name."
            )

        # The prompt goes on stdin, not argv: an analysis summary runs to tens
        # of thousands of characters and would exceed the argument limit.
        try:
            completed = subprocess.run(
                self._command(system),
                input=prompt,
                capture_output=True,
                text=True,
                timeout=self.config.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProviderError(
                f"claude-code did not answer within {self.config.timeout}s. "
                f"Raise `ai.timeout`, or use a smaller model with `ai.model: haiku`."
            ) from exc
        except OSError as exc:
            raise ProviderError(f"claude-code could not be run: {exc}") from exc

        if completed.returncode != 0:
            raise ProviderError(
                f"claude-code exited {completed.returncode}: "
                f"{_first_meaningful_line(completed.stderr or completed.stdout)}"
            )

        payload = _parse(completed.stdout)
        if payload.get("is_error"):
            raise ProviderError(
                f"claude-code reported an error: {payload.get('result') or payload}"
            )

        text = payload.get("result") or ""
        if not isinstance(text, str):
            raise ProviderError("claude-code returned a non-text result")

        usage = payload.get("usage") or {}
        return AIResponse(
            text=text,
            model=_model_used(payload) or (self.config.resolve_model() or "claude-code"),
            provider=self.name,
            prompt_tokens=usage.get("input_tokens"),
            completion_tokens=usage.get("output_tokens"),
            finish_reason=payload.get("stop_reason"),
        )

    def describe(self) -> str:
        return f"{self.name}:{self.config.resolve_model() or 'default'}"


def _parse(stdout: str) -> dict:
    """Read the CLI's JSON, tolerating warnings printed alongside it.

    The CLI occasionally writes a diagnostic line next to its JSON, so the
    object is located rather than assumed to be the whole of stdout.
    """
    text = (stdout or "").strip()
    if not text:
        raise ProviderError("claude-code returned nothing")
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except (json.JSONDecodeError, ValueError):
            pass
    raise ProviderError(f"claude-code returned unreadable output: {text[:200]!r}")


def _model_used(payload: dict) -> str | None:
    usage = payload.get("modelUsage")
    if isinstance(usage, dict) and usage:
        return next(iter(usage))
    return None


def _first_meaningful_line(text: str | None) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:300]
    return "no output"


__all__ = ["ClaudeCodeProvider", "MODEL_ALIASES"]
