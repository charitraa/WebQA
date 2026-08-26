"""A scanner for Vue and Svelte template markup.

Templates are HTML plus a directive language, and the directive language is
where the testable information lives: which handler a button calls, which
variable an input is bound to, whether an element is conditional. Both
frameworks express the same three ideas with different spelling:

============  ==========================  ===========================
idea          Vue                         Svelte
============  ==========================  ===========================
event         ``@click="save"``           ``on:click={save}``
              ``v-on:click="save"``       ``on:submit|preventDefault={s}``
bound value   ``:href="url"``             ``href={url}``
              ``v-bind:href="url"``
two-way bind  ``v-model="email"``         ``bind:value={email}``
============  ==========================  ===========================

:class:`MarkupTag` normalises both into ``event()``, ``bound()`` and
``model()``, so the analyzers above this layer are written once.

This is a scanner, not a parser: it finds tags and attributes and the text
between them. It does not build a document tree, resolve components or
evaluate expressions, and anything it reports about a *value* is the source
expression rather than a computed result. Whatever it cannot resolve is left
as ``None`` for the caller to record as unknown -- an interpolated label such
as ``{{ t('signIn') }}`` yields no label at all rather than a literal one that
no browser would ever match.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

#: Markup that carries no testable signal.
_COMMENT = re.compile(rb"<!--.*?-->", re.DOTALL)
_TAG = re.compile(
    rb"""<(/?)([A-Za-z][\w.:-]*)((?:[^>"']|"[^"]*"|'[^']*')*?)(/?)>""",
    re.DOTALL,
)
_ATTR = re.compile(
    rb"""([@:#]?[A-Za-z_][\w.:|-]*)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|(\{[^}]*\})|([^\s"'>]+)))?""",
)
#: ``{{ vue }}`` and ``{svelte}`` interpolation.
_INTERPOLATION = re.compile(rb"\{\{.*?\}\}|\{[^}]*\}", re.DOTALL)
#: Svelte block markers -- ``{#if}``, ``{:else}``, ``{/each}``.
_SVELTE_BLOCK = re.compile(rb"\{[#:/][^}]*\}", re.DOTALL)

#: Elements with no closing tag, so a stack must not wait for one.
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


@dataclass
class Attribute:
    """One attribute, with its directive spelling already decoded."""

    #: The name as written, e.g. ``@click`` or ``bind:value``.
    raw_name: str
    #: What it acts on: ``click`` for ``@click``, ``value`` for ``bind:value``.
    name: str
    #: ``static``, ``event``, ``bound``, ``model`` or ``directive``.
    kind: str
    #: The literal text, or the expression source for a bound value.
    value: str | None = None
    #: Vue/Svelte modifiers: ``@submit.prevent`` -> ``["prevent"]``.
    modifiers: list[str] = field(default_factory=list)


@dataclass
class MarkupTag:
    """One opening tag found in a template."""

    name: str
    attributes: list[Attribute]
    line: int
    column: int
    start: int
    end: int
    self_closing: bool = False

    def attr(self, name: str) -> Attribute | None:
        for attribute in self.attributes:
            if attribute.name == name:
                return attribute
        return None

    def static(self, name: str) -> str | None:
        """A plain literal attribute value. Bound values are not literals."""
        attribute = self.attr(name)
        if attribute is None or attribute.kind not in {"static", "directive"}:
            return None
        return attribute.value

    def bound(self, name: str) -> str | None:
        """The expression behind ``:name`` / ``name={expr}``."""
        attribute = self.attr(name)
        if attribute is None or attribute.kind != "bound":
            return None
        return attribute.value

    def value_of(self, name: str) -> str | None:
        """The literal if there is one, else the bound expression."""
        return self.static(name) or self.bound(name)

    def event(self, name: str) -> str | None:
        """The handler expression bound to *name*, e.g. ``click``."""
        attribute = self.attr(name)
        if attribute is None or attribute.kind != "event":
            return None
        return attribute.value

    def events(self) -> list[Attribute]:
        return [a for a in self.attributes if a.kind == "event"]

    def model(self) -> Attribute | None:
        """``v-model`` / ``bind:value``: the variable this control writes to."""
        for attribute in self.attributes:
            if attribute.kind == "model":
                return attribute
        return None

    @property
    def is_conditional(self) -> bool:
        return any(
            a.raw_name in {"v-if", "v-else-if", "v-show"} for a in self.attributes
        )


def iter_tags(source: bytes) -> Iterator[MarkupTag]:
    """Yield every opening tag in *source*, in document order.

    *source* is expected to be the whole file with non-markup regions masked
    to spaces, so ``line`` and ``column`` refer to the real file.
    """
    clean = _blank(source, _COMMENT)
    line_starts = _line_starts(clean)

    for match in _TAG.finditer(clean):
        if match.group(1) == b"/":
            continue  # a closing tag carries nothing we need
        name = match.group(2).decode("utf-8", "replace")
        line, column = _position(line_starts, match.start())
        yield MarkupTag(
            name=name,
            attributes=_parse_attributes(match.group(3)),
            line=line,
            column=column,
            start=match.start(),
            end=match.end(),
            self_closing=match.group(4) == b"/" or name.lower() in VOID_TAGS,
        )


def inner_text(source: bytes, tag: MarkupTag) -> str | None:
    """The literal text inside *tag*, or ``None`` when it is not literal.

    Interpolation is removed rather than included: ``{{ t('signIn') }}`` is a
    lookup, not a label, and reporting it as one would send a browser looking
    for text that never appears on the page. A tag whose whole content is
    interpolated therefore has no label, which is the honest answer.
    """
    if tag.self_closing:
        return None
    end = matching_close(source, tag)
    if end is None:
        return None

    body = source[tag.end : end]
    body = _blank(body, _COMMENT)
    body = _SVELTE_BLOCK.sub(b" ", body)
    had_interpolation = _INTERPOLATION.search(body) is not None
    body = _INTERPOLATION.sub(b" ", body)
    body = _TAG.sub(b" ", body)

    text = " ".join(body.decode("utf-8", "replace").split())
    if not text:
        return None
    if had_interpolation and len(text) < 2:
        return None
    return text


def matching_close(source: bytes, tag: MarkupTag) -> int | None:
    """Byte offset of the ``</tag>`` that closes *tag*, honouring nesting."""
    name = tag.name.encode("utf-8")
    pattern = re.compile(
        rb"<(/?)" + re.escape(name) + rb"(?![\w.:-])((?:[^>\"']|\"[^\"]*\"|'[^']*')*?)(/?)>",
        re.DOTALL,
    )
    depth = 1
    position = tag.end
    while True:
        match = pattern.search(source, position)
        if match is None:
            return None
        if match.group(1) == b"/":
            depth -= 1
            if depth == 0:
                return match.start()
        elif match.group(3) != b"/":
            depth += 1
        position = match.end()


def _parse_attributes(raw: bytes) -> list[Attribute]:
    attributes: list[Attribute] = []
    for match in _ATTR.finditer(raw):
        raw_name = match.group(1).decode("utf-8", "replace")
        value = next(
            (g.decode("utf-8", "replace") for g in match.groups()[1:] if g is not None),
            None,
        )
        if value is not None and value.startswith("{") and value.endswith("}"):
            # Svelte writes bound values as `href={url}`.
            value = value[1:-1].strip() or None
            attributes.append(_decode(raw_name, value, svelte_braced=True))
            continue
        attributes.append(_decode(raw_name, value, svelte_braced=False))
    return attributes


def _decode(raw_name: str, value: str | None, svelte_braced: bool) -> Attribute:
    """Turn one written attribute into its normalised form."""
    name, _, modifier_text = raw_name.partition(".")
    modifiers = [m for m in modifier_text.split(".") if m]
    # Svelte spells modifiers with `|`: on:submit|preventDefault
    name, _, pipe_modifiers = name.partition("|")
    modifiers += [m for m in pipe_modifiers.split("|") if m]

    # Vue events: @click / v-on:click
    if name.startswith("@"):
        return Attribute(raw_name, name[1:], "event", value, modifiers)
    if name.startswith("v-on:"):
        return Attribute(raw_name, name[5:], "event", value, modifiers)
    # Svelte events: on:click
    if name.startswith("on:"):
        return Attribute(raw_name, name[3:], "event", value, modifiers)
    # React-style onClick, which Svelte 5 and some component libraries use.
    if re.fullmatch(r"on[A-Z]\w*", name):
        return Attribute(raw_name, name[2:].lower(), "event", value, modifiers)

    # Two-way binding.
    if name == "v-model":
        return Attribute(raw_name, "value", "model", value, modifiers)
    if name.startswith("v-model:"):
        return Attribute(raw_name, name[8:], "model", value, modifiers)
    if name.startswith("bind:"):
        bound_name = name[5:]
        kind = "model" if bound_name in {"value", "checked", "group", "files"} else "bound"
        return Attribute(raw_name, bound_name, kind, value, modifiers)

    # One-way binding.
    if name.startswith(":"):
        return Attribute(raw_name, name[1:], "bound", value, modifiers)
    if name.startswith("v-bind:"):
        return Attribute(raw_name, name[7:], "bound", value, modifiers)
    if svelte_braced:
        return Attribute(raw_name, name, "bound", value, modifiers)

    # Everything else: a structural directive, or a plain HTML attribute.
    if name.startswith(("v-", "#")):
        return Attribute(raw_name, name, "directive", value, modifiers)
    return Attribute(raw_name, name, "static", value, modifiers)


def _blank(source: bytes, pattern: re.Pattern[bytes]) -> bytes:
    """Replace matches with spaces, keeping newlines so positions hold."""

    def blank(match: re.Match[bytes]) -> bytes:
        return bytes(b if b == 0x0A else 0x20 for b in match.group(0))

    return pattern.sub(blank, source)


def _line_starts(source: bytes) -> list[int]:
    starts = [0]
    for index, byte in enumerate(source):
        if byte == 0x0A:
            starts.append(index + 1)
    return starts


def _position(line_starts: list[int], offset: int) -> tuple[int, int]:
    low, high = 0, len(line_starts) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if line_starts[middle] <= offset:
            low = middle
        else:
            high = middle - 1
    return low + 1, offset - line_starts[low] + 1


__all__ = [
    "Attribute",
    "MarkupTag",
    "VOID_TAGS",
    "inner_text",
    "iter_tags",
    "matching_close",
]
