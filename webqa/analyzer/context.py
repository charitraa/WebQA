"""Shared state for a scan.

Files are walked and parsed exactly once; every analyzer then reads from the
same :class:`SourceIndex`. This keeps a large repository scan to a single pass
over the filesystem.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from webqa.analyzer.models import AnalysisWarning, ScanStats
from webqa.analyzer.sfc import SFC_SUFFIXES, markup_source, script_kind, split_sfc
from webqa.analyzer.tsparse import SUPPORTED_SUFFIXES, ParsedFile, parse_file
from webqa.config.models import ScanConfig
from webqa.util.logging import get_logger
from webqa.util.paths import relative_to_root

log = get_logger("analyzer")

#: Non-JS files that still carry analysable signal.
BACKEND_SUFFIXES = {".py", ".php", ".rb", ".go", ".java", ".kt"}
MANIFEST_NAMES = {
    "package.json",
    "pyproject.toml",
    "composer.json",
    "requirements.txt",
    "manage.py",
}


@dataclass
class SourceFile:
    """A discovered file, parsed lazily for JS/TS."""

    path: Path
    rel_path: str
    size: int
    suffix: str
    _text: str | None = None
    _parsed: ParsedFile | None = None
    _parse_failed: bool = False

    def text(self) -> str:
        if self._text is None:
            try:
                self._text = self.path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._text = ""
        return self._text

    @property
    def is_js_like(self) -> bool:
        """Whether this file's script can be handed to the JS/TS grammar.

        A single-file component counts: its script region is ordinary
        JavaScript or TypeScript once the markup around it is masked out.
        """
        return self.suffix in SUPPORTED_SUFFIXES or self.suffix in SFC_SUFFIXES

    @property
    def is_sfc(self) -> bool:
        return self.suffix in SFC_SUFFIXES


@dataclass
class SourceIndex:
    """All files discovered during a scan."""

    root: Path
    files: list[SourceFile] = field(default_factory=list)
    parsed: dict[str, ParsedFile] = field(default_factory=dict)
    stats: ScanStats = field(default_factory=ScanStats)

    def js_files(self) -> Iterator[SourceFile]:
        for source in self.files:
            if source.is_js_like:
                yield source

    def files_with_suffix(self, *suffixes: str) -> Iterator[SourceFile]:
        wanted = set(suffixes)
        for source in self.files:
            if source.suffix in wanted:
                yield source

    def by_name(self, *names: str) -> Iterator[SourceFile]:
        wanted = set(names)
        for source in self.files:
            if source.path.name in wanted:
                yield source

    def parsed_js(self) -> Iterator[ParsedFile]:
        """Yield every successfully parsed JS/TS file.

        Single-file components are included, represented by their script
        region. Positions are preserved by the masking in
        :mod:`webqa.analyzer.sfc`, so an API call found in a ``.vue`` file
        reports the line it occupies in that file.
        """
        for source in self.js_files():
            parsed = self.get_parsed(source)
            if parsed is not None:
                yield parsed

    def sfc_files(self) -> Iterator[SourceFile]:
        for source in self.files:
            if source.is_sfc:
                yield source

    def get_parsed(self, source: SourceFile) -> ParsedFile | None:
        if source._parse_failed:
            return None
        cached = self.parsed.get(source.rel_path)
        if cached is not None:
            return cached
        try:
            if source.is_sfc:
                parsed = _parse_sfc_script(source)
            else:
                parsed = parse_file(source.path, source.rel_path)
        except Exception as exc:  # noqa: BLE001 - a bad file must not abort a scan
            log.debug("parse failed for %s: %s", source.rel_path, exc)
            source._parse_failed = True
            self.stats.parse_errors += 1
            return None
        if parsed is None:
            source._parse_failed = True
            return None
        self.parsed[source.rel_path] = parsed
        return parsed

    def get_markup(self, source: SourceFile) -> bytes | None:
        """The markup region of an SFC, other regions masked to spaces."""
        if not source.is_sfc:
            return None
        raw = source.path.read_bytes() if source._text is None else source.text().encode("utf-8")
        return markup_source(raw, source.suffix)


def _parse_sfc_script(source: SourceFile) -> ParsedFile | None:
    """Parse the ``<script>`` of a single-file component.

    Returns ``None`` for a component with no script at all -- a presentational
    ``.vue`` file is legitimate, and counting it as a parse error would report
    a problem that does not exist.
    """
    raw = source.path.read_bytes()
    document = split_sfc(raw, source.suffix)
    if not document.has_script():
        return None
    return parse_file(
        source.path,
        source.rel_path,
        source=document.script_source(),
        kind=script_kind(document, source.path),
    )


@dataclass
class AnalysisContext:
    """Everything an analyzer needs, plus a place to record what it could not do."""

    root: Path
    index: SourceIndex
    scan_config: ScanConfig
    warnings: list[AnalysisWarning] = field(default_factory=list)
    #: Free-form data passed between analyzers (e.g. router import aliases).
    shared: dict = field(default_factory=dict)

    def warn(self, scope: str, message: str, file: str | None = None) -> None:
        self.warnings.append(AnalysisWarning(scope=scope, message=message, file=file))

    def rel(self, path: Path) -> str:
        return relative_to_root(path, self.root)


def walk_source_files(root: Path, scan_config: ScanConfig) -> SourceIndex:
    """Walk the project, collecting analysable files.

    Excluded directories, oversized files and unreadable entries are counted in
    :class:`ScanStats` rather than silently dropped.
    """
    index = SourceIndex(root=root)
    excluded = set(scan_config.exclude_dirs)
    wanted_suffixes = SUPPORTED_SUFFIXES | BACKEND_SUFFIXES | SFC_SUFFIXES

    roots: list[Path] = []
    if scan_config.source_dirs:
        for name in scan_config.source_dirs:
            candidate = (root / name).resolve()
            if candidate.is_dir():
                roots.append(candidate)
        if not roots:
            roots = [root]
    else:
        roots = [root]

    seen: set[Path] = set()
    for start in roots:
        for path in _iter_files(start, excluded):
            resolved = path
            if resolved in seen:
                continue
            seen.add(resolved)
            suffix = path.suffix.lower()
            if suffix not in wanted_suffixes and path.name not in MANIFEST_NAMES:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                index.stats.files_skipped += 1
                continue
            if size > scan_config.max_file_bytes:
                index.stats.files_skipped += 1
                continue
            if _looks_minified(path):
                index.stats.files_skipped += 1
                continue
            index.files.append(
                SourceFile(
                    path=path,
                    rel_path=relative_to_root(path, root),
                    size=size,
                    suffix=suffix,
                )
            )
            index.stats.files_scanned += 1
            index.stats.bytes_scanned += size
    index.files.sort(key=lambda f: f.rel_path)
    return index


def _iter_files(start: Path, excluded: set[str]) -> Iterator[Path]:
    """Iterative directory walk that prunes excluded directories."""
    stack = [start]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except (OSError, PermissionError):
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if entry.name in excluded or entry.name.startswith(".") and entry.name not in {
                        ".webqa"
                    }:
                        continue
                    stack.append(entry)
                elif entry.is_file():
                    yield entry
            except OSError:
                continue


def _looks_minified(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith((".min.js", ".min.mjs", ".bundle.js", ".min.ts"))
