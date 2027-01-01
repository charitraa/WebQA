"""Network capture.

Every request the page makes is recorded, with credentials stripped at the
moment of capture -- never later. Response bodies are read only for API-shaped
requests and capped, so a large asset never ends up in an evidence bundle.

Nothing here is inferred: a record exists only because Playwright reported the
request, and a status is present only because a response arrived.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from webqa.util.logging import get_logger
from webqa.util.redaction import redact_body, redact_headers, redact_url

log = get_logger("browser.network")

#: Resource types whose bodies are worth keeping as evidence.
API_RESOURCE_TYPES = frozenset({"xhr", "fetch", "eventsource", "websocket"})

#: Resource types recorded only when they fail. A dev server serves hundreds of
#: module and asset requests per page; a successful one is noise, but a failing
#: one is real evidence, so these are held aside and promoted on failure.
MINOR_RESOURCE_TYPES = frozenset(
    {"image", "font", "media", "stylesheet", "script", "manifest", "other"}
)

MAX_BODY_CHARS = 8_000


@dataclass
class NetworkRecord:
    """One HTTP exchange observed in the browser."""

    method: str
    url: str
    path: str
    resource_type: str = "other"
    status: int | None = None
    status_text: str | None = None
    request_headers: dict[str, str] = field(default_factory=dict)
    request_body: str | None = None
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: str | None = None
    started_at: float = 0.0
    finished_at: float | None = None
    failed: bool = False
    failure_text: str | None = None
    from_service_worker: bool = False
    #: WebQA stopped this request itself, so nothing reached the server.
    blocked: bool = False

    @property
    def duration_ms(self) -> float | None:
        if self.finished_at is None:
            return None
        return round((self.finished_at - self.started_at) * 1000, 1)

    @property
    def ok(self) -> bool:
        """A completed request with a non-error status."""
        return not self.failed and self.status is not None and 200 <= self.status < 400

    @property
    def is_api(self) -> bool:
        return self.resource_type in API_RESOURCE_TYPES

    @property
    def signature(self) -> str:
        """``POST /api/auth/login`` -- how expectations refer to a request."""
        return f"{self.method} {self.path}"

    def describe(self) -> str:
        if self.blocked:
            return f"{self.signature} -> held back by WebQA (nothing was changed)"
        # Firefox also fails an image whose answer was an error page.
        if self.failed and (self.status or 0) < 400:
            return f"{self.signature} -> failed ({self.failure_text or 'unknown'})"
        if self.status is None:
            return f"{self.signature} -> no response"
        return f"{self.signature} -> {self.status}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "url": self.url,
            "path": self.path,
            "resource_type": self.resource_type,
            "status": self.status,
            "status_text": self.status_text,
            "request_headers": self.request_headers,
            "request_body": self.request_body,
            "response_headers": self.response_headers,
            "response_body": self.response_body,
            "duration_ms": self.duration_ms,
            "failed": self.failed,
            "failure_text": self.failure_text,
            "blocked": self.blocked,
        }


class NetworkRecorder:
    """Collects :class:`NetworkRecord` entries from a Playwright context."""

    def __init__(self, secret_values: list[str] | None = None) -> None:
        self.records: list[NetworkRecord] = []
        self.secret_values = secret_values or []
        self._by_request: dict[int, NetworkRecord] = {}
        #: Minor-resource records, promoted into `records` only if they fail.
        self._pending_minor: dict[int, NetworkRecord] = {}
        self._marker = 0

    # -- lifecycle ---------------------------------------------------------

    def attach(self, context) -> None:
        """Subscribe to a Playwright BrowserContext."""
        context.on("request", self._on_request)
        context.on("response", self._on_response)
        context.on("requestfailed", self._on_request_failed)

    def mark(self) -> int:
        """Return a cursor so a step can report only its own traffic."""
        self._marker = len(self.records)
        return self._marker

    def since(self, marker: int) -> list[NetworkRecord]:
        return self.records[marker:]

    def clear(self) -> None:
        self.records.clear()
        self._by_request.clear()
        self._pending_minor.clear()
        self._marker = 0

    # -- handlers ----------------------------------------------------------

    def _on_request(self, request) -> None:
        try:
            resource_type = request.resource_type or "other"
            record = NetworkRecord(
                method=request.method,
                url=redact_url(request.url, self.secret_values),
                path=_path_of(request.url),
                resource_type=resource_type,
                request_headers=redact_headers(dict(request.headers), self.secret_values),
                request_body=self._read_post_data(request),
                started_at=time.monotonic(),
            )
            self._by_request[id(request)] = record
            if resource_type in MINOR_RESOURCE_TYPES:
                self._pending_minor[id(request)] = record
            else:
                self.records.append(record)
        except Exception as exc:  # noqa: BLE001 - capture must never break a run
            log.debug("failed to record a request: %s", exc)

    def _on_response(self, response) -> None:
        try:
            record = self._by_request.get(id(response.request))
            if record is None:
                return
            record.status = response.status
            record.status_text = response.status_text or None
            record.finished_at = time.monotonic()
            self._settle_minor(response.request, failed=response.status >= 400)
            record.response_headers = redact_headers(
                dict(response.headers), self.secret_values
            )
            if record.is_api:
                record.response_body = self._read_response_body(response)
        except Exception as exc:  # noqa: BLE001
            log.debug("failed to record a response: %s", exc)

    def _on_request_failed(self, request) -> None:
        try:
            record = self._by_request.get(id(request))
            if record is None:
                return
            record.failed = True
            record.finished_at = time.monotonic()
            failure = getattr(request, "failure", None)
            record.failure_text = str(failure) if failure else "request failed"
            self._settle_minor(request, failed=True)
        except Exception as exc:  # noqa: BLE001
            log.debug("failed to record a request failure: %s", exc)

    def mark_blocked(self, request) -> None:
        """Note that WebQA, not the application, stopped this request."""
        record = self._by_request.get(id(request))
        if record is not None:
            record.blocked = True

    def attach_body(self, request, data_type: str, text: str | None) -> None:
        """Add a body that arrived after its exchange was recorded.

        Selenium's protocol delivers bodies separately from the events that
        announce them. A body whose record was since cleared is dropped.
        """
        record = self._by_request.get(id(request))
        if record is None or not text:
            return
        setattr(record, f"{data_type}_body", _cap(redact_body(text, self.secret_values)))

    def _settle_minor(self, request, failed: bool) -> None:
        """Promote a minor resource into the record only when it failed."""
        record = self._pending_minor.pop(id(request), None)
        if record is not None and failed:
            self.records.append(record)

    # -- body reading ------------------------------------------------------

    def _read_post_data(self, request) -> str | None:
        try:
            data = request.post_data
        except Exception:  # noqa: BLE001 - binary or unavailable payloads
            return None
        if not data:
            return None
        return _cap(redact_body(data, self.secret_values))

    def _read_response_body(self, response) -> str | None:
        """Read an API response body.

        Playwright raises for redirects and aborted requests; that is expected,
        and produces no body rather than a fabricated one.
        """
        try:
            text = response.text()
        except Exception as exc:  # noqa: BLE001
            log.debug("response body unavailable for %s: %s", response.url, exc)
            return None
        if not text:
            return None
        return _cap(redact_body(text, self.secret_values))


# -- helpers --------------------------------------------------------------


def _path_of(url: str) -> str:
    try:
        return urlsplit(url).path or "/"
    except ValueError:
        return url


def _cap(text: str | None) -> str | None:
    if text is None:
        return None
    if len(text) <= MAX_BODY_CHARS:
        return text
    return f"{text[:MAX_BODY_CHARS]}... [truncated, {len(text)} chars total]"


def find_matching(
    records: list[NetworkRecord], method: str, path_pattern: str
) -> list[NetworkRecord]:
    """Records matching ``METHOD /path``, treating ``:param`` as a wildcard."""
    method = method.upper()
    return [
        record
        for record in records
        if (method == "ANY" or record.method.upper() == method)
        and paths_match(record.path, path_pattern)
    ]


def paths_match(actual: str, pattern: str) -> bool:
    """Compare an observed path against a pattern containing ``:param``."""
    actual_parts = [p for p in actual.strip("/").split("/") if p]
    pattern_parts = [p for p in pattern.strip("/").split("/") if p]

    if len(actual_parts) != len(pattern_parts):
        # The client may be proxied under a prefix the pattern omits.
        if len(actual_parts) > len(pattern_parts):
            actual_parts = actual_parts[len(actual_parts) - len(pattern_parts) :]
        else:
            return False
    for actual_part, pattern_part in zip(actual_parts, pattern_parts, strict=False):
        if pattern_part.startswith(":") or pattern_part == "*":
            continue
        if actual_part != pattern_part:
            return False
    return True
