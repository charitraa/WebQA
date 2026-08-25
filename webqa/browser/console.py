"""Console and page-error capture.

Uncaught exceptions and console errors are first-class evidence: several of the
bugs WebQA is built to find surface only here. Messages are redacted on capture
and stack traces are kept intact so the debugger can map them back to source.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from webqa.util.logging import get_logger
from webqa.util.redaction import redact_text

log = get_logger("browser.console")

ERROR_LEVELS = frozenset({"error", "pageerror"})
WARNING_LEVELS = frozenset({"warning", "warn"})

#: Noise every React/Vite dev server produces, which is not an application bug.
IGNORED_PATTERNS = (
    "Download the React DevTools",
    "[vite] connecting...",
    "[vite] connected.",
    "[HMR]",
    "React Router Future Flag Warning",
)

MAX_MESSAGE_CHARS = 2_000


@dataclass
class ConsoleEntry:
    """One console message or uncaught page error."""

    level: str
    text: str
    #: ``file:line:column`` reported by the browser, when it gives one.
    location: str | None = None
    stack: str | None = None
    at: float = field(default_factory=time.monotonic)

    @property
    def is_error(self) -> bool:
        return self.level in ERROR_LEVELS

    @property
    def is_warning(self) -> bool:
        return self.level in WARNING_LEVELS

    def describe(self) -> str:
        where = f" ({self.location})" if self.location else ""
        return f"{self.level}: {self.text}{where}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "text": self.text,
            "location": self.location,
            "stack": self.stack,
        }


class ConsoleRecorder:
    """Collects console output and uncaught errors from a Playwright context."""

    def __init__(self, secret_values: list[str] | None = None) -> None:
        self.entries: list[ConsoleEntry] = []
        self.secret_values = secret_values or []
        self._marker = 0

    def attach(self, page) -> None:
        page.on("console", self._on_console)
        page.on("pageerror", self._on_page_error)

    def mark(self) -> int:
        self._marker = len(self.entries)
        return self._marker

    def since(self, marker: int) -> list[ConsoleEntry]:
        return self.entries[marker:]

    def clear(self) -> None:
        self.entries.clear()
        self._marker = 0

    def errors(self) -> list[ConsoleEntry]:
        return [e for e in self.entries if e.is_error]

    # -- handlers ----------------------------------------------------------

    def _on_console(self, message) -> None:
        try:
            text = message.text or ""
            if _is_noise(text):
                return
            location = message.location or {}
            url = location.get("url") or ""
            line = location.get("lineNumber")
            column = location.get("columnNumber")
            where = f"{url}:{line}:{column}" if url else None
            self.entries.append(
                ConsoleEntry(
                    level=(message.type or "log").lower(),
                    text=_cap(redact_text(text, self.secret_values)),
                    location=where,
                )
            )
        except Exception as exc:  # noqa: BLE001 - capture must never break a run
            log.debug("failed to record a console message: %s", exc)

    def _on_page_error(self, error) -> None:
        """An uncaught exception in the page."""
        try:
            message = getattr(error, "message", None) or str(error)
            stack = getattr(error, "stack", None)
            self.entries.append(
                ConsoleEntry(
                    level="pageerror",
                    text=_cap(redact_text(message, self.secret_values)),
                    location=_first_source_frame(stack),
                    stack=_cap(redact_text(stack, self.secret_values)) if stack else None,
                )
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("failed to record a page error: %s", exc)


def _is_noise(text: str) -> bool:
    return any(pattern in text for pattern in IGNORED_PATTERNS)


def _cap(text: str) -> str:
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return f"{text[:MAX_MESSAGE_CHARS]}... [truncated]"


def _first_source_frame(stack: str | None) -> str | None:
    """The first stack frame that points at application source, not a library."""
    if not stack:
        return None
    for line in stack.splitlines():
        line = line.strip()
        if not line.startswith("at "):
            continue
        if "node_modules" in line or "/@vite/" in line:
            continue
        start = line.find("(")
        if start != -1 and line.endswith(")"):
            return line[start + 1 : -1]
        return line[3:]
    return None
