"""Interactive element discovery: buttons, links and clickable controls.

These are the things a browser test can act on, so each one records the
accessible label a Playwright role selector would match, plus the handler it
invokes -- the first hop of the dependency graph.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from webqa.analyzer.context import AnalysisContext
from webqa.analyzer.models import InteractiveElement
from webqa.analyzer.tsparse import (
    JSX_ELEMENT_TYPES,
    JsxTag,
    ParsedFile,
    iter_nodes,
    jsx_label,
    read_jsx_tag,
)

BUTTON_TAGS = {"button", "Button", "IconButton", "SubmitButton", "MenuItem", "Tab"}
LINK_TAGS = {"a", "Link", "NavLink", "RouterLink"}

_HANDLER_RE = re.compile(r"^([A-Za-z_$][\w$.]*)")
_INLINE_CALL_RE = re.compile(r"=>\s*([A-Za-z_$][\w$.]*)\s*\(")


class ElementAnalyzer:
    scope = "elements"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context

    def analyze(self) -> list[InteractiveElement]:
        elements: list[InteractiveElement] = []
        for parsed in self.context.index.parsed_js():
            try:
                elements.extend(self._analyze_file(parsed))
            except Exception as exc:  # noqa: BLE001
                self.context.warn(
                    self.scope, f"element extraction failed: {exc}", parsed.rel_path
                )
        return elements

    def _analyze_file(self, parsed: ParsedFile) -> list[InteractiveElement]:
        found: list[InteractiveElement] = []
        for node in iter_nodes(parsed.root, JSX_ELEMENT_TYPES):
            tag = read_jsx_tag(node, parsed)
            if tag is None:
                continue
            base = tag.name.rsplit(".", 1)[-1]

            if base in BUTTON_TAGS:
                kind = "submit" if tag.attr_value("type") == "submit" else "button"
            elif base in LINK_TAGS:
                kind = "link"
            elif tag.has_attr("onClick") and tag.has_attr("role"):
                kind = tag.attr_value("role") or "button"
            else:
                continue

            label = _element_label(tag, parsed)
            handler = _handler_name(tag, parsed)
            href = tag.attr_value("to") or tag.attr_value("href")

            if kind == "link" and not href and not handler:
                continue
            if kind != "link" and not label and not handler:
                continue

            found.append(
                InteractiveElement(
                    kind=kind,
                    label=label,
                    handler=handler,
                    href=href,
                    test_id=tag.attr_value("data-testid") or tag.attr_value("data-test-id"),
                    component=_enclosing_component(node, parsed),
                    source=parsed.ref(node, symbol=handler),
                    disabled_expression=_disabled_expression(tag, parsed),
                )
            )
        return found


def _element_label(tag: JsxTag, parsed: ParsedFile) -> str | None:
    """The accessible name a browser would compute for this element."""
    text = jsx_label(tag, parsed)
    if text:
        return text
    for attribute in ("aria-label", "title", "alt", "label", "children"):
        value = tag.attr_value(attribute)
        if value:
            return value
    return None


def _handler_name(tag: JsxTag, parsed: ParsedFile) -> str | None:
    for attribute_name in ("onClick", "onPress", "onSubmit"):
        attribute = tag.attr(attribute_name)
        if attribute is None or attribute.value_node is None:
            continue
        text = parsed.text(attribute.value_node).strip("{} \n\t")
        inline = _INLINE_CALL_RE.search(text)
        if inline:
            return inline.group(1)
        match = _HANDLER_RE.match(text)
        if match:
            return match.group(1)
    return None


def _disabled_expression(tag: JsxTag, parsed: ParsedFile) -> str | None:
    attribute = tag.attr("disabled")
    if attribute is None:
        return None
    if attribute.value_node is None:
        return "true"
    return parsed.text(attribute.value_node).strip("{} \n\t") or None


def _enclosing_component(node: Node, parsed: ParsedFile) -> str | None:
    from webqa.analyzer.components import _component_candidate, _is_component_name

    current = node.parent
    while current is not None:
        candidate = _component_candidate(current, parsed)
        if candidate is not None and _is_component_name(candidate[0]):
            return candidate[0]
        current = current.parent
    return None
