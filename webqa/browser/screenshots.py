"""Screenshot capture.

A screenshot is evidence, so nothing here reports one that does not exist:
:func:`capture` returns ``None`` when the browser could not produce an image,
and only claims success after checking that the file on disk is a real,
non-empty PNG.

Retention follows ``browser.screenshot``, mirroring the trace setting:

``off``
    Never capture.
``on``
    Keep every capture.
``retain-on-failure``
    Keep a test's final screenshot only when the test did not pass.

A screenshot a plan asked for with an explicit ``screenshot`` step is always
kept -- it was requested, not collected speculatively.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from webqa.util.logging import get_logger

log = get_logger("browser.screenshots")

#: The first eight bytes of every PNG file.
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

DEFAULT_TIMEOUT_MS = 10_000


@dataclass
class Screenshot:
    """An image that was actually written to disk."""

    path: Path
    url: str = ""
    full_page: bool = True
    size_bytes: int = 0
    captured_at: str = ""

    @property
    def name(self) -> str:
        return self.path.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path.as_posix(),
            "url": self.url,
            "full_page": self.full_page,
            "size_bytes": self.size_bytes,
            "captured_at": self.captured_at,
        }


def capture(
    page,
    path: Path,
    full_page: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> Screenshot | None:
    """Write a screenshot of *page* to *path*.

    Never raises: a run must not die because an image could not be taken. A
    capture that fails -- or that produces something which is not a PNG --
    leaves no file behind and returns ``None``, so a report can never point at
    a broken or half-written image.
    """
    if page is None:
        return None

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(path), full_page=full_page, timeout=timeout_ms)
    except Exception as exc:  # noqa: BLE001 - capture is best-effort evidence
        log.debug("could not capture screenshot %s: %s", path.name, exc)
        discard(path)
        return None

    if not _is_png(path):
        log.debug("discarded %s: not a valid PNG", path.name)
        discard(path)
        return None

    return Screenshot(
        path=path,
        url=_url_of(page),
        full_page=full_page,
        size_bytes=path.stat().st_size,
        captured_at=datetime.now(UTC).isoformat(),
    )


def discard(path: Path) -> None:
    """Remove a screenshot, ignoring the case where it was never written."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:  # noqa: BLE001
        log.debug("could not remove %s: %s", path, exc)


def enabled(policy: str) -> bool:
    """Whether *policy* allows capturing at all."""
    return policy != "off"


def retain_final(policy: str, passed: bool) -> bool:
    """Whether a test's final screenshot is kept, given its verdict.

    The final screenshot has to be taken before the verdict exists -- the page
    is gone by the time expectations have been judged -- so the decision to
    keep it is made afterwards.
    """
    if policy == "on":
        return True
    if policy == "retain-on-failure":
        return not passed
    return False


def _is_png(path: Path) -> bool:
    try:
        if path.stat().st_size == 0:
            return False
        with path.open("rb") as handle:
            return handle.read(len(PNG_MAGIC)) == PNG_MAGIC
    except OSError:
        return False


def _url_of(page) -> str:
    try:
        return page.url or ""
    except Exception:  # noqa: BLE001 - a closed page has no url
        return ""
