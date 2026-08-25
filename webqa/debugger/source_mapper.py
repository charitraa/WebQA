"""Mapping browser locations back to project source.

A stack frame from a page reads like this:

```text
at Dashboard (http://localhost:5173/src/pages/Dashboard.tsx:46:29)
```

That is a URL the dev server served, not a file. This module turns it into a
project-relative path, the line of code at that position, and the nearest
declaration around it -- or says it could not, which is a valid outcome.

Three kinds of frame come back:

``project``
    Resolved to a file that exists in the project. Usable as a source
    reference.
``dependency``
    Library code (`node_modules`, a pre-bundled dep). Real, but not the
    project's, so it is never presented as the place to look.
``unmapped``
    Nothing matched. Reported as-is, never approximated.

When a frame points at generated code with a source map beside it, the map is
consulted and the original position replaces the generated one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from webqa.analyzer.models import ProjectAnalysis, SourceRef
from webqa.debugger import sourcemaps
from webqa.util.logging import get_logger
from webqa.util.paths import relative_to_root
from webqa.util.redaction import redact_text

log = get_logger("debugger.source_mapper")

#: ``at name (url:line:col)`` / ``at url:line:col`` / ``url:line:col``
_FRAME_RE = re.compile(
    r"^\s*(?:at\s+)?(?:(?P<symbol>[^\s(][^()]*?)\s+)?\(?"
    r"(?P<location>\S+?):(?P<line>\d+):(?P<column>\d+)\)?\s*$"
)

#: Paths a dev server exposes that never correspond to project source.
_DEPENDENCY_MARKERS = ("/node_modules/", "/.vite/", "/@id/", "/@vite/", "/@react-refresh")

MAX_LINE_CHARS = 240


@dataclass
class MappedFrame:
    """One stack frame, resolved as far as the evidence allows."""

    raw: str
    file: str | None = None
    line: int | None = None
    column: int | None = None
    #: The function name the browser attached to the frame, when it gave one.
    symbol: str | None = None
    kind: str = "unmapped"
    note: str = ""
    #: The source line itself, so a claim can quote the code it is about.
    line_text: str | None = None
    #: Whether a source map was used to reach the original position.
    via_source_map: bool = False

    @property
    def is_project(self) -> bool:
        return self.kind == "project" and self.file is not None

    def to_source_ref(self) -> SourceRef | None:
        if not self.is_project:
            return None
        return SourceRef(
            file=self.file, line=self.line, column=self.column, symbol=self.symbol
        )

    def describe(self) -> str:
        if self.is_project:
            location = f"{self.file}:{self.line}" if self.line else self.file
            return f"{location}{f' ({self.symbol})' if self.symbol else ''}"
        return self.raw


class SourceMapper:
    """Resolves browser-reported locations against a project on disk."""

    def __init__(self, project_root: Path, analysis: ProjectAnalysis | None = None) -> None:
        self.project_root = Path(project_root).resolve()
        self.analysis = analysis
        self._line_cache: dict[str, list[str]] = {}
        self._map_cache: dict[str, sourcemaps.SourceMap | None] = {}
        self._declarations = _index_declarations(analysis)
        self._known_files = {ref for ref in self._declarations}

    # -- frames ------------------------------------------------------------

    def map_frame(self, raw: str) -> MappedFrame:
        """Resolve one frame. Always returns a frame, possibly unmapped."""
        raw = (raw or "").strip()
        match = _FRAME_RE.match(raw)
        if match is None:
            return MappedFrame(raw=raw, note="not a recognisable stack frame")

        symbol = (match.group("symbol") or "").strip() or None
        line = int(match.group("line"))
        column = int(match.group("column"))
        location = match.group("location")

        path = _url_to_path(location)
        if path is None:
            return MappedFrame(
                raw=raw, symbol=symbol, line=line, column=column, note="no path in the location"
            )
        if any(marker in f"/{path}" for marker in _DEPENDENCY_MARKERS):
            return MappedFrame(
                raw=raw,
                symbol=symbol,
                line=line,
                column=column,
                kind="dependency",
                note="library code, not project source",
            )

        resolved = self._resolve_file(path)
        if resolved is None:
            return MappedFrame(
                raw=raw,
                symbol=symbol,
                line=line,
                column=column,
                note=f"no file in the project matches {path}",
            )

        frame = MappedFrame(
            raw=raw,
            file=relative_to_root(resolved, self.project_root),
            line=line,
            column=column,
            symbol=symbol,
            kind="project",
        )
        self._apply_source_map(frame, resolved)
        frame.line_text = self.read_line(frame.file, frame.line)
        if frame.symbol is None:
            frame.symbol = self.enclosing_symbol(frame.file, frame.line)
        return frame

    def map_stack(self, stack: str | None, limit: int = 12) -> list[MappedFrame]:
        """Resolve a whole stack, in order, skipping lines that are not frames."""
        if not stack:
            return []
        frames: list[MappedFrame] = []
        for raw in stack.splitlines():
            if len(frames) >= limit:
                break
            candidate = raw.strip()
            if not candidate or not _FRAME_RE.match(candidate):
                continue
            frames.append(self.map_frame(candidate))
        return frames

    def first_project_frame(self, stack: str | None) -> MappedFrame | None:
        """The deepest frame that is the project's own code.

        A React error's top frames are usually the framework's; the first
        project frame is the one worth showing.
        """
        for frame in self.map_stack(stack):
            if frame.is_project:
                return frame
        return None

    # -- source lookups ----------------------------------------------------

    def read_line(self, file: str | None, line: int | None) -> str | None:
        """The text of one line, redacted and capped. ``None`` if unreadable."""
        if not file or not line or line < 1:
            return None
        lines = self._lines_of(file)
        if lines is None or line > len(lines):
            return None
        text = lines[line - 1].strip()
        return redact_text(text[:MAX_LINE_CHARS])

    def read_region(self, file: str | None, start: int, end: int) -> str | None:
        """A span of source, used to inspect a handler's body."""
        if not file or start < 1 or end < start:
            return None
        lines = self._lines_of(file)
        if lines is None:
            return None
        return "".join(lines[start - 1 : end]) or None

    def enclosing_symbol(self, file: str | None, line: int | None) -> str | None:
        """The nearest declaration at or above *line*, from the analysis.

        This is a correlation, not a parse of the enclosing scope: it names the
        closest thing the analyzer recorded in that file. Callers treat it as a
        label, never as proof that the line belongs to that symbol.
        """
        if not file or not line:
            return None
        candidates = [
            (declared_line, symbol)
            for declared_line, symbol in self._declarations.get(file, [])
            if declared_line <= line
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: item[0])[1]

    def source_ref(
        self, file: str, line: int | None = None, symbol: str | None = None
    ) -> SourceRef:
        return SourceRef(
            file=file, line=line, symbol=symbol or self.enclosing_symbol(file, line)
        )

    # -- internals ---------------------------------------------------------

    def _resolve_file(self, path: str) -> Path | None:
        """Find the project file a served path refers to."""
        candidate = Path(path)
        if candidate.is_absolute():
            return candidate if candidate.is_file() else None

        direct = self.project_root / candidate
        if direct.is_file():
            return direct

        # A dev server may serve from a subdirectory of the project (a
        # monorepo's app package). Accept a unique suffix match against the
        # files the analyzer already knows about; ambiguity resolves to
        # nothing rather than to a guess.
        suffix = candidate.as_posix()
        matches = [known for known in self._known_files if known.endswith(suffix)]
        if len(matches) == 1:
            resolved = self.project_root / matches[0]
            if resolved.is_file():
                return resolved
        return None

    def _apply_source_map(self, frame: MappedFrame, resolved: Path) -> None:
        """Replace a generated position with its original, when a map exists."""
        source_map = self._source_map_for(resolved)
        if source_map is None or frame.line is None:
            return
        original = source_map.original_for(frame.line, frame.column)
        if original is None:
            return
        original_path = self._resolve_file(_normalise_map_source(original.source))
        if original_path is None:
            return
        frame.file = relative_to_root(original_path, self.project_root)
        frame.line = original.line
        frame.column = original.column
        # The map is authoritative for the original position, name included:
        # the browser's symbol here is whatever the bundler called it.
        frame.symbol = original.name or frame.symbol
        frame.via_source_map = True

    def _source_map_for(self, path: Path) -> sourcemaps.SourceMap | None:
        key = str(path)
        if key not in self._map_cache:
            map_path = sourcemaps.find_map_for(path)
            self._map_cache[key] = sourcemaps.load(map_path) if map_path else None
        return self._map_cache[key]

    def _lines_of(self, file: str) -> list[str] | None:
        if file not in self._line_cache:
            path = self.project_root / file
            try:
                self._line_cache[file] = path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines(keepends=True)
            except OSError as exc:
                log.debug("could not read %s: %s", file, exc)
                return None
        return self._line_cache[file]


# -- helpers --------------------------------------------------------------


def _url_to_path(location: str) -> str | None:
    """Strip a dev server's URL down to the path it served."""
    if not location:
        return None
    if location.startswith(("http://", "https://")):
        parts = urlsplit(location)
        path = parts.path
    else:
        path = location.split("?", 1)[0].split("#", 1)[0]

    path = unquote(path.split("?", 1)[0].split("#", 1)[0])
    # Vite serves files outside its root under /@fs/<absolute path>.
    if path.startswith("/@fs/"):
        return path[len("/@fs") :]
    for prefix in ("webpack-internal:///", "webpack://"):
        if path.startswith(prefix):
            path = path[len(prefix) :]
    path = path.lstrip("/")
    while path.startswith("./"):
        path = path[2:]
    return path or None


def _normalise_map_source(source: str) -> str:
    """Turn a `sources` entry into something resolvable against the project."""
    cleaned = source
    for prefix in ("webpack://", "webpack:///"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    cleaned = cleaned.lstrip("/")
    while cleaned.startswith("./") or cleaned.startswith("../"):
        cleaned = cleaned.split("/", 1)[1] if "/" in cleaned else cleaned
    return cleaned


def _index_declarations(
    analysis: ProjectAnalysis | None,
) -> dict[str, list[tuple[int, str]]]:
    """Map each source file to the declarations the analyzer found in it."""
    index: dict[str, list[tuple[int, str]]] = {}
    if analysis is None:
        return index

    def add(ref: SourceRef | None, label: str | None) -> None:
        if ref is None or not ref.file or not label:
            return
        index.setdefault(ref.file, []).append((ref.line or 1, label))

    for component in analysis.components:
        add(component.source, component.name)
    for call in analysis.api_calls:
        add(call.source, call.enclosing_function or call.id)
    for form in analysis.forms:
        add(form.source, form.submit_handler or f"form {form.id}")
    for element in analysis.elements:
        add(element.source, element.handler or element.label)
    for endpoint in analysis.endpoints:
        add(endpoint.source, endpoint.handler or f"{endpoint.method} {endpoint.path}")
    for route in analysis.routes:
        add(route.source, route.component or route.path)
    return index
