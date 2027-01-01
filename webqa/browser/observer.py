"""Assembling one observation of the browser.

An :class:`Observation` is the complete record of what a browser was doing at
one moment: where it was, what was on the page, what it asked the network for,
what it logged, and what it stored. Expectations are judged against this and
nothing else -- see :mod:`webqa.tests.assertions`.

Every field is either something the browser reported or empty. There is no
default that stands in for a missing measurement, because "not observed" and
"observed as empty" lead to different verdicts and must stay distinguishable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from webqa.browser import storage as browser_storage
from webqa.browser.console import ConsoleEntry
from webqa.browser.dom import PageElement, PageSnapshot, snapshot
from webqa.browser.network import NetworkRecord
from webqa.browser.screenshots import Screenshot, capture
from webqa.util.logging import get_logger
from webqa.util.redaction import redact_text

log = get_logger("browser.observer")

#: Cap on the raw HTML kept as evidence. Large enough for any real page, small
#: enough that a bundle stays openable.
MAX_HTML_CHARS = 500_000


@dataclass
class Observation:
    """Everything observed during a test, against which expectations are judged."""

    url: str = ""
    path: str = ""
    title: str = ""
    visible_text: str = ""
    network: list[NetworkRecord] = field(default_factory=list)
    console: list[ConsoleEntry] = field(default_factory=list)
    storage: dict[str, dict[str, str]] = field(default_factory=dict)
    element_names: list[str] = field(default_factory=list)

    #: Captured evidence. ``None`` means it was not captured, never "empty".
    elements: list[PageElement] = field(default_factory=list)
    cookies: list[str] = field(default_factory=list)
    html: str | None = None
    screenshot: Screenshot | None = None
    #: Every control an ``explore`` step used.
    interactions: list = field(default_factory=list)
    captured_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def storage_keys(self) -> set[str]:
        keys: set[str] = set()
        for store in self.storage.values():
            keys.update(store.keys())
        return keys

    def console_errors(self) -> list[ConsoleEntry]:
        return [entry for entry in self.console if entry.is_error]

    def failed_requests(self) -> list[NetworkRecord]:
        return [
            record
            for record in self.network
            if not record.blocked
            and (record.failed or (record.status is not None and record.status >= 400))
        ]

    def source_frames(self) -> list[str]:
        """Source locations the *browser* reported, not ones WebQA inferred.

        These come from console message locations and exception stacks, so they
        are observations. Mapping them onto project files is the debugger's
        job, and happens later.
        """
        frames: list[str] = []
        for entry in self.console:
            if entry.location and entry.location not in frames:
                frames.append(entry.location)
        return frames

    def describe(self) -> str:
        """A compact text form -- never a raw DOM dump."""
        lines = [f"Current page: {self.path or self.url}"]
        if self.title:
            lines.append(f"Title: {self.title}")
        lines.append("")
        if self.elements:
            lines.append("Interactive elements:")
            lines += [
                f"  {index}. {element.describe()}"
                for index, element in enumerate(self.elements, start=1)
            ]
        else:
            lines.append("Interactive elements: none found")

        errors = self.console_errors()
        lines += ["", f"Console errors: {len(errors) or 'none'}"]
        lines += [f"  {entry.describe()}" for entry in errors[:5]]

        lines += ["", f"Network: {len(self.network)} request(s)"]
        lines += [f"  {record.describe()}" for record in self.network[-10:]]

        keys = sorted(self.storage_keys())
        lines += ["", f"Storage keys: {', '.join(keys) if keys else 'none'}"]
        return "\n".join(lines)


def observe(
    manager,
    screenshot_path: Path | None = None,
    capture_html: bool = True,
    secret_values: list[str] | None = None,
) -> Observation:
    """Capture the browser's current state through *manager*.

    The screenshot is taken first, while the page still looks the way it did
    when the test ended; reading the DOM afterwards cannot change what the
    image shows.
    """
    secrets = secret_values if secret_values is not None else list(manager.secret_values)
    page = manager.page

    shot = None
    if screenshot_path is not None:
        shot = capture(
            page,
            screenshot_path,
            full_page=manager.config.browser.full_page_screenshots,
        )

    page_snapshot: PageSnapshot = snapshot(page)
    state = browser_storage.read(page, manager.context, secrets)

    return Observation(
        url=page_snapshot.url,
        path=_route(page_snapshot.path, page_snapshot.url),
        title=page_snapshot.title,
        visible_text=page_snapshot.visible_text,
        network=list(manager.network.records),
        console=list(manager.console.entries),
        storage=state.as_mapping(),
        element_names=[e.name for e in page_snapshot.elements if e.name],
        elements=list(page_snapshot.elements),
        cookies=state.cookie_names,
        html=read_html(page, secrets) if capture_html else None,
        screenshot=shot,
    )


def read_html(page, secret_values: list[str] | None = None) -> str | None:
    """The page's serialised DOM, redacted and capped.

    Returns ``None`` when the browser could not give one, so a bundle never
    contains an empty file pretending to be a DOM snapshot.
    """
    if page is None:
        return None
    try:
        html = page.content()
    except Exception as exc:  # noqa: BLE001 - a navigating page has no content
        log.debug("could not read page content: %s", exc)
        return None
    if not html:
        return None
    if len(html) > MAX_HTML_CHARS:
        html = f"{html[:MAX_HTML_CHARS]}\n<!-- truncated, {len(html)} chars total -->"
    return redact_text(html, secret_values or [])


def _route(path: str, url: str) -> str:
    """The app's own idea of where it is, which may sit after a ``#``."""
    fragment = url.partition("#")[2].lstrip("!")
    return fragment if fragment.startswith("/") else path
