"""Single-file components: ``.vue`` and ``.svelte``.

A single-file component is not one language. It is a script in one region of
the file and markup in another, and the two need different parsers. The trick
this module uses is to hand each parser the **whole file with the other
regions masked out**, byte for byte:

    <template>            ->  (spaces)
      <button>Go</button> ->  (spaces)
    </template>           ->  (spaces)
    <script setup>        ->  (spaces)
    const go = () => ...  ->  const go = () => ...
    </script>             ->  (spaces)

Masking replaces every byte except ``\\n`` with a space, so offsets, line
numbers and columns in the masked buffer are identical to the original file.
Nothing downstream has to know it is looking at an SFC: a ``SourceRef`` built
from the masked parse points at the right line of the real ``.vue`` file, and
the existing JS/TS analyzers -- API calls, handlers, imports -- work on the
script region unchanged.

The masked script is also valid input to the TypeScript grammar, which the
markup never would be: ``v-if``, ``@click`` and Svelte's ``{#each}`` are not
JavaScript, and feeding them to a JS parser produces confident nonsense.
Markup is handled by :mod:`webqa.analyzer.markup` instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

VUE_SUFFIX = ".vue"
SVELTE_SUFFIX = ".svelte"
SFC_SUFFIXES = {VUE_SUFFIX, SVELTE_SUFFIX}

_SCRIPT_OPEN = re.compile(rb"<script\b([^>]*)>", re.IGNORECASE)
_STYLE_OPEN = re.compile(rb"<style\b([^>]*)>", re.IGNORECASE)
_TEMPLATE_OPEN = re.compile(rb"<template\b([^>]*)>", re.IGNORECASE)
_TEMPLATE_ANY = re.compile(rb"<(/?)template\b[^>]*?(/?)>", re.IGNORECASE)
_LANG_ATTR = re.compile(rb"""lang\s*=\s*['"]([^'"]+)['"]""", re.IGNORECASE)


@dataclass(frozen=True)
class Region:
    """A half-open byte range ``[start, end)`` of the original file."""

    start: int
    end: int
    #: Raw attribute bytes of the opening tag, e.g. ``b' setup lang="ts"'``.
    attrs: bytes = b""

    def __len__(self) -> int:
        return max(0, self.end - self.start)

    @property
    def lang(self) -> str | None:
        match = _LANG_ATTR.search(self.attrs)
        return match.group(1).decode("utf-8", "replace").lower() if match else None

    @property
    def is_setup(self) -> bool:
        """Vue 3's ``<script setup>``, where top-level bindings reach the template."""
        return re.search(rb"\bsetup\b", self.attrs) is not None

    @property
    def is_module(self) -> bool:
        """Svelte's ``<script context="module">``, which runs once per module."""
        return re.search(rb"""context\s*=\s*['"]module['"]""", self.attrs) is not None


@dataclass
class SFCDocument:
    """The regions of one single-file component."""

    source: bytes
    #: Component-instance script: ``<script>`` / ``<script setup>``.
    script: Region | None = None
    #: Svelte's ``<script context="module">``, if present.
    module_script: Region | None = None
    #: Markup: a Vue ``<template>`` body, or everything left over in Svelte.
    template: Region | None = None
    styles: list[Region] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.styles is None:
            self.styles = []

    @property
    def uses_typescript(self) -> bool:
        return any(
            region is not None and region.lang in {"ts", "typescript"}
            for region in (self.script, self.module_script)
        )

    def script_source(self) -> bytes:
        """The file with everything but the script regions masked to spaces.

        Both scripts are kept, because a Svelte module script may declare the
        loader a handler in the instance script calls.
        """
        keep = [r for r in (self.script, self.module_script) if r is not None]
        return _mask_to(self.source, keep)

    def template_source(self) -> bytes:
        """The file with everything but the markup masked to spaces."""
        return _mask_to(self.source, [self.template] if self.template else [])

    def has_script(self) -> bool:
        return self.script is not None or self.module_script is not None


def _mask_to(source: bytes, keep: list[Region]) -> bytes:
    """Blank every byte outside *keep*, preserving length and line breaks.

    Masking byte-wise rather than character-wise matters: replacing a
    multi-byte character with one space would shorten the buffer and shift
    every position after it, which is exactly the kind of silent off-by-N that
    makes a source reference point at the wrong line.
    """
    if not keep:
        return bytes(b if b == 0x0A else 0x20 for b in source)

    out = bytearray(len(source))
    for index in range(len(source)):
        byte = source[index]
        out[index] = 0x0A if byte == 0x0A else 0x20
    for region in keep:
        out[region.start : region.end] = source[region.start : region.end]
    return bytes(out)


def split_sfc(source: bytes, suffix: str = VUE_SUFFIX) -> SFCDocument:
    """Locate the script, template and style regions of an SFC.

    Vue puts its markup in an explicit ``<template>`` block. Svelte has no
    wrapper: its markup is whatever is not a ``<script>`` or ``<style>``, so
    the two are found differently and the suffix decides which rule applies.
    """
    document = SFCDocument(source=source)

    for region in _paired_regions(source, _SCRIPT_OPEN, b"</script>"):
        if region.is_module and document.module_script is None:
            document.module_script = region
        elif document.script is None:
            document.script = region
        elif document.module_script is None:
            document.module_script = region

    document.styles = list(_paired_regions(source, _STYLE_OPEN, b"</style>"))

    if suffix.lower() == SVELTE_SUFFIX:
        document.template = _svelte_markup(source, document)
    else:
        document.template = _vue_template(source)
    return document


def _paired_regions(source: bytes, opener: re.Pattern[bytes], closer: bytes):
    """Yield the body of each ``<tag ...> ... </tag>`` pair, outermost first."""
    position = 0
    while True:
        match = opener.search(source, position)
        if match is None:
            return
        body_start = match.end()
        end = source.find(closer, body_start)
        if end == -1:
            # An unclosed block: take the rest of the file rather than nothing,
            # so a truncated component still yields what it does contain.
            yield Region(body_start, len(source), match.group(1))
            return
        yield Region(body_start, end, match.group(1))
        position = end + len(closer)


def _vue_template(source: bytes) -> Region | None:
    """The outermost ``<template>`` body, counting nested templates.

    ``<template v-if>`` and ``<template #slot>`` are ordinary inside a Vue
    template, so the first ``</template>`` is often not the right one.
    """
    opening = _TEMPLATE_OPEN.search(source)
    if opening is None:
        return None
    body_start = opening.end()

    depth = 1
    position = body_start
    while depth > 0:
        match = _TEMPLATE_ANY.search(source, position)
        if match is None:
            return Region(body_start, len(source), opening.group(1))
        is_closing = match.group(1) == b"/"
        self_closing = match.group(2) == b"/"
        if is_closing:
            depth -= 1
            if depth == 0:
                return Region(body_start, match.start(), opening.group(1))
        elif not self_closing:
            depth += 1
        position = match.end()
    return None


def _svelte_markup(source: bytes, document: SFCDocument) -> Region | None:
    """Svelte markup is the whole file minus its script and style blocks.

    Returned as one region spanning the file: the blocks inside it are masked
    out separately, so the markup scanner sees only markup while every
    position still refers to the real file.
    """
    if not source.strip():
        return None
    return Region(0, len(source))


def svelte_markup_source(source: bytes, document: SFCDocument) -> bytes:
    """Svelte's markup with its script and style blocks blanked out."""
    out = bytearray(source)
    for region in _block_spans(source, document):
        for index in range(region[0], region[1]):
            if out[index] != 0x0A:
                out[index] = 0x20
    return bytes(out)


def _block_spans(source: bytes, document: SFCDocument) -> list[tuple[int, int]]:
    """Byte spans of every ``<script>`` / ``<style>`` block, tags included."""
    spans: list[tuple[int, int]] = []
    for opener, closer in ((_SCRIPT_OPEN, b"</script>"), (_STYLE_OPEN, b"</style>")):
        position = 0
        while True:
            match = opener.search(source, position)
            if match is None:
                break
            end = source.find(closer, match.end())
            stop = len(source) if end == -1 else end + len(closer)
            spans.append((match.start(), stop))
            position = stop
    return spans


def markup_source(source: bytes, suffix: str) -> bytes:
    """The markup of an SFC, everything else masked, positions preserved."""
    document = split_sfc(source, suffix)
    if suffix.lower() == SVELTE_SUFFIX:
        return svelte_markup_source(source, document)
    return document.template_source()


def script_kind(document: SFCDocument, path: Path) -> str:
    """Which tree-sitter grammar the script region needs.

    ``tsx`` is wrong for an SFC script: there is no JSX in it, and the TSX
    grammar reads a ``<T>`` type assertion as an unclosed tag.
    """
    return "ts" if document.uses_typescript else "js"


__all__ = [
    "SFCDocument",
    "SFC_SUFFIXES",
    "SVELTE_SUFFIX",
    "VUE_SUFFIX",
    "Region",
    "markup_source",
    "script_kind",
    "split_sfc",
    "svelte_markup_source",
]
