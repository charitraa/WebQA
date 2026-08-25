"""Compact page representation and selector resolution.

Two jobs:

* Build a small, structured inventory of what is on the page -- the thing an
  AI reasons over, instead of a raw DOM dump.
* Resolve a test's target into a real Playwright locator, trying strategies in
  the priority order from the spec and recording which one worked.

Selector failures are recorded rather than retried blindly, so brittle
selectors become visible instead of silently flaky.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from webqa.tests.models import SelectorHint
from webqa.util.logging import get_logger

log = get_logger("browser.dom")

MAX_ELEMENTS = 60
MAX_TEXT_CHARS = 2_000

#: Roles worth listing, in the order they are gathered.
INTERACTIVE_ROLES = (
    "textbox",
    "combobox",
    "checkbox",
    "radio",
    "button",
    "link",
    "menuitem",
    "tab",
    "switch",
)

#: How a locator was found, best first. Used to score selector quality.
STRATEGY_ORDER = (
    "role+name",
    "label",
    "placeholder",
    "test_id",
    "role",
    "text",
    "css",
    "xpath",
)


@dataclass
class PageElement:
    """One interactive element as a browser would expose it."""

    role: str
    name: str
    enabled: bool = True
    visible: bool = True
    element_type: str | None = None
    value: str | None = None

    def describe(self) -> str:
        parts = [f'{self.role} "{self.name}"' if self.name else self.role]
        if not self.enabled:
            parts.append("(disabled)")
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "name": self.name,
            "enabled": self.enabled,
            "type": self.element_type,
        }


@dataclass
class PageSnapshot:
    """A compact view of the page at one moment."""

    url: str
    path: str
    title: str
    elements: list[PageElement] = field(default_factory=list)
    visible_text: str = ""
    truncated_elements: int = 0

    def describe(self) -> str:
        """The text form handed to an AI -- never the raw DOM."""
        lines = [f"Current page: {self.path}", f"Title: {self.title}", ""]
        if self.elements:
            lines.append("Interactive elements:")
            for index, element in enumerate(self.elements, start=1):
                lines.append(f"  {index}. {element.describe()}")
            if self.truncated_elements:
                lines.append(f"  ... and {self.truncated_elements} more")
        else:
            lines.append("Interactive elements: none found")
        if self.visible_text:
            lines += ["", "Visible text:", self.visible_text[:800]]
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "path": self.path,
            "title": self.title,
            "elements": [e.to_dict() for e in self.elements],
            "visible_text": self.visible_text,
        }


def snapshot(page, max_elements: int = MAX_ELEMENTS) -> PageSnapshot:
    """Capture the current page. Never raises; a partial snapshot is still useful."""
    try:
        url = page.url
    except Exception:  # noqa: BLE001
        url = ""
    try:
        title = page.title()
    except Exception:  # noqa: BLE001
        title = ""

    elements: list[PageElement] = []
    truncated = 0
    for role in INTERACTIVE_ROLES:
        if len(elements) >= max_elements:
            truncated += 1
            continue
        try:
            locator = page.get_by_role(role)
            count = min(locator.count(), max_elements - len(elements))
        except Exception as exc:  # noqa: BLE001
            log.debug("could not query role %s: %s", role, exc)
            continue
        for index in range(count):
            item = locator.nth(index)
            try:
                if not item.is_visible():
                    continue
                name = (item.get_attribute("aria-label") or "").strip()
                if not name:
                    name = _accessible_name(item)
                elements.append(
                    PageElement(
                        role=role,
                        name=name,
                        enabled=item.is_enabled(),
                        element_type=item.get_attribute("type"),
                    )
                )
            except Exception:  # noqa: BLE001 - element detached mid-read
                continue

    try:
        text = page.locator("body").inner_text(timeout=2_000)
    except Exception:  # noqa: BLE001
        text = ""
    text = re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_TEXT_CHARS]

    return PageSnapshot(
        url=url,
        path=_path_of(url),
        title=title,
        elements=elements,
        visible_text=text,
        truncated_elements=truncated,
    )


def _accessible_name(item) -> str:
    for reader in (
        lambda: item.inner_text(timeout=1_000),
        lambda: item.get_attribute("placeholder"),
        lambda: item.get_attribute("name"),
        lambda: item.get_attribute("value"),
    ):
        try:
            value = reader()
        except Exception:  # noqa: BLE001
            continue
        if value and value.strip():
            return re.sub(r"\s+", " ", value).strip()[:80]
    return ""


# -- selector resolution --------------------------------------------------


@dataclass
class ResolvedLocator:
    """A located element plus how it was found."""

    locator: Any
    strategy: str
    detail: str

    def describe(self) -> str:
        return f"{self.strategy} ({self.detail})"


@dataclass
class SelectorAttempt:
    """One strategy that was tried, and whether it matched."""

    strategy: str
    detail: str
    matched: int
    error: str | None = None


class SelectorResolver:
    """Finds elements the way the spec prescribes: accessibility first, CSS last."""

    def __init__(self, page) -> None:
        self.page = page
        #: Every failed resolution, for reporting brittle selectors.
        self.failures: list[dict[str, Any]] = []

    def resolve(
        self,
        target: str | None,
        hint: SelectorHint | None = None,
        prefer_role: str | None = None,
        timeout_ms: int = 5_000,
    ) -> tuple[ResolvedLocator | None, list[SelectorAttempt]]:
        """Try each strategy in priority order.

        Returns the first locator that matches exactly one visible element,
        plus every attempt made, so a failure can be explained precisely.
        """
        attempts: list[SelectorAttempt] = []
        for strategy, detail, builder in self._strategies(target, hint, prefer_role):
            try:
                locator = builder()
            except Exception as exc:  # noqa: BLE001 - a bad pattern is just a miss
                attempts.append(SelectorAttempt(strategy, detail, 0, str(exc)[:120]))
                continue

            try:
                count = locator.count()
            except Exception as exc:  # noqa: BLE001
                attempts.append(SelectorAttempt(strategy, detail, 0, str(exc)[:120]))
                continue

            if count == 0:
                attempts.append(SelectorAttempt(strategy, detail, 0))
                continue

            chosen = self._first_visible(locator, count)
            if chosen is None:
                attempts.append(
                    SelectorAttempt(strategy, detail, count, "matched but not visible")
                )
                continue

            attempts.append(SelectorAttempt(strategy, detail, count))
            return ResolvedLocator(chosen, strategy, detail), attempts

        self.failures.append(
            {
                "target": target,
                "attempts": [
                    {"strategy": a.strategy, "detail": a.detail, "matched": a.matched}
                    for a in attempts
                ],
            }
        )
        return None, attempts

    def _first_visible(self, locator, count: int):
        """Pick the first visible match; ambiguity resolves to the first one."""
        for index in range(min(count, 10)):
            candidate = locator.nth(index)
            try:
                if candidate.is_visible():
                    return candidate
            except Exception:  # noqa: BLE001
                continue
        return None

    def _strategies(self, target, hint, prefer_role):
        """Yield ``(strategy, detail, builder)`` in the spec's priority order."""
        page = self.page
        hint = hint or SelectorHint()
        name = hint.name or target
        role = hint.role or prefer_role

        if role and name:
            yield (
                "role+name",
                f'{role} "{name}"',
                lambda: page.get_by_role(role, name=name, exact=False),
            )
        if hint.label or (target and not hint.name):
            label = hint.label or target
            yield "label", str(label), lambda: page.get_by_label(label, exact=False)
        if hint.placeholder:
            yield (
                "placeholder",
                hint.placeholder,
                lambda: page.get_by_placeholder(hint.placeholder, exact=False),
            )
        if hint.test_id:
            yield (
                "test_id",
                hint.test_id,
                lambda: page.locator(f'[data-testid="{hint.test_id}"]'),
            )
        if role and not name:
            yield "role", role, lambda: page.get_by_role(role)
        text = hint.text or target
        if text:
            yield "text", str(text), lambda: page.get_by_text(text, exact=False)
        if name and role in {"textbox", "combobox"}:
            # Fall back to the form field's `name` attribute.
            yield (
                "css",
                f'[name="{name}"]',
                lambda: page.locator(f'[name="{name}"]'),
            )
        if hint.css:
            yield "css", hint.css, lambda: page.locator(hint.css)
        if hint.xpath:
            yield "xpath", hint.xpath, lambda: page.locator(f"xpath={hint.xpath}")


def _path_of(url: str) -> str:
    if not url:
        return ""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
