"""Minimal source-map reading.

A browser reports the file it executed. When that file is a bundle, the frame
points at generated code and is useless as a source reference, so WebQA looks
for the `.map` beside it and translates the position back.

Only what is needed to answer "which original file and line is this?" is
implemented: the `mappings` VLQ stream, `sources` and `names`. It is used
strictly as an improvement -- when there is no map, or the map does not cover
a position, the caller keeps the generated location and says so rather than
guessing at an original.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from webqa.util.logging import get_logger

log = get_logger("debugger.sourcemaps")

_BASE64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_BASE64_INDEX = {char: index for index, char in enumerate(_BASE64)}

#: Refuse absurd maps rather than spending a run's time decoding one.
MAX_MAP_BYTES = 32 * 1024 * 1024


@dataclass
class OriginalPosition:
    """Where a generated position came from."""

    source: str
    line: int
    column: int
    name: str | None = None


@dataclass
class SourceMap:
    """A decoded source map, indexed by generated line."""

    sources: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    source_root: str = ""
    #: generated line (1-based) -> segments of
    #: ``(generated_col, source_index, original_line, original_col, name_index)``
    lines: dict[int, list[tuple[int, int, int, int, int | None]]] = field(
        default_factory=dict
    )

    def original_for(self, line: int, column: int | None = None) -> OriginalPosition | None:
        """The original position for a 1-based generated *line* and column.

        Picks the last segment that starts at or before *column*, which is how
        a source map is defined to be read. Returns ``None`` when the map does
        not cover the line -- an honest miss, not a nearby guess.
        """
        segments = self.lines.get(line)
        if not segments:
            return None

        chosen = segments[0]
        if column is not None:
            for segment in segments:
                if segment[0] <= column:
                    chosen = segment
                else:
                    break

        _, source_index, original_line, original_column, name_index = chosen
        if not (0 <= source_index < len(self.sources)):
            return None
        name = (
            self.names[name_index]
            if name_index is not None and 0 <= name_index < len(self.names)
            else None
        )
        source = self.sources[source_index]
        if self.source_root:
            source = f"{self.source_root.rstrip('/')}/{source.lstrip('/')}"
        return OriginalPosition(
            source=source, line=original_line + 1, column=original_column, name=name
        )


def load(path: Path) -> SourceMap | None:
    """Read and decode a `.map` file. Never raises; a bad map is simply absent."""
    try:
        if path.stat().st_size > MAX_MAP_BYTES:
            log.debug("ignoring oversized source map %s", path)
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.debug("could not read source map %s: %s", path, exc)
        return None
    return parse(raw)


def parse(raw: dict) -> SourceMap | None:
    """Decode an already-loaded source map object."""
    if not isinstance(raw, dict) or "mappings" not in raw:
        return None
    if "sections" in raw:
        # Indexed maps are rare and would be decoded wrongly by this reader.
        log.debug("indexed source maps are not supported")
        return None

    source_map = SourceMap(
        sources=[str(s) for s in raw.get("sources", [])],
        names=[str(n) for n in raw.get("names", [])],
        source_root=str(raw.get("sourceRoot") or ""),
    )
    try:
        _decode_mappings(str(raw.get("mappings", "")), source_map)
    except (ValueError, IndexError) as exc:
        log.debug("could not decode source map mappings: %s", exc)
        return None
    return source_map


def find_map_for(path: Path) -> Path | None:
    """The `.map` belonging to a generated file, if one sits beside it.

    Both the conventional ``file.js.map`` and whatever the file's own
    ``sourceMappingURL`` comment names are accepted; a data-URI or remote URL
    is ignored, because reading it would mean fetching during analysis.
    """
    sibling = path.with_name(path.name + ".map")
    if sibling.is_file():
        return sibling

    declared = _declared_map_url(path)
    if not declared or declared.startswith(("data:", "http://", "https://")):
        return None
    candidate = (path.parent / declared).resolve()
    return candidate if candidate.is_file() else None


def _declared_map_url(path: Path) -> str | None:
    """Read the trailing ``sourceMappingURL`` comment, if there is one."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - 2048))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    marker = "sourceMappingURL="
    index = tail.rfind(marker)
    if index == -1:
        return None
    return tail[index + len(marker) :].strip().split()[0].strip("*/ ")


def _decode_mappings(mappings: str, source_map: SourceMap) -> None:
    """Walk the VLQ stream, whose fields are deltas against running totals."""
    source_index = 0
    original_line = 0
    original_column = 0
    name_index = 0

    for line_number, group in enumerate(mappings.split(";"), start=1):
        if not group:
            continue
        generated_column = 0
        segments: list[tuple[int, int, int, int, int | None]] = []
        for segment in group.split(","):
            if not segment:
                continue
            values = _decode_vlq(segment)
            if not values:
                continue
            generated_column += values[0]
            if len(values) < 4:
                # A segment with only a generated column carries no origin.
                continue
            source_index += values[1]
            original_line += values[2]
            original_column += values[3]
            resolved_name: int | None = None
            if len(values) >= 5:
                name_index += values[4]
                resolved_name = name_index
            segments.append(
                (
                    generated_column,
                    source_index,
                    original_line,
                    original_column,
                    resolved_name,
                )
            )
        if segments:
            source_map.lines[line_number] = segments


def _decode_vlq(segment: str) -> list[int]:
    """Base64 VLQ: six bits per character, low bit of the first is the sign."""
    values: list[int] = []
    shift = 0
    accumulator = 0
    for char in segment:
        digit = _BASE64_INDEX.get(char)
        if digit is None:
            raise ValueError(f"invalid base64 character {char!r}")
        continuation = digit & 32
        digit &= 31
        accumulator += digit << shift
        if continuation:
            shift += 5
            continue
        negative = accumulator & 1
        accumulator >>= 1
        values.append(-accumulator if negative else accumulator)
        accumulator = 0
        shift = 0
    return values
