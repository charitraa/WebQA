"""Components, forms and interactive elements inside ``.vue`` and ``.svelte`` files.

The JSX analyzers cannot be reused here, because a template is not JSX. What
*is* shared is the vocabulary they produce: this module emits the same
:class:`Component`, :class:`Form` and :class:`InteractiveElement` records, so
the planner, the dependency graph and the reports treat a Vue button exactly as
they treat a React one.

Two things are deliberately not claimed:

**A component name is the file name.** Vue and Svelte identify a component by
its file, so ``LoginForm.vue`` is ``LoginForm``. That is a fact about the
frameworks, not a guess.

**An interpolated label is not a label.** ``<button>{{ t('signIn') }}</button>``
renders text this scanner cannot know, so the element is recorded with no
label rather than one no browser would match. A test then selects it by role,
test id or handler instead of by text that does not exist.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from webqa.analyzer.context import AnalysisContext, SourceFile
from webqa.analyzer.markup import MarkupTag, inner_text, iter_tags, matching_close
from webqa.analyzer.models import (
    Component,
    Confidence,
    Form,
    FormField,
    FormFieldValidation,
    InteractiveElement,
    SourceRef,
)
from webqa.analyzer.sfc import SVELTE_SUFFIX, split_sfc
from webqa.util.paths import safe_slug

#: Native controls that hold a value.
INPUT_TAGS = {"input", "textarea", "select"}
#: Input types that are not fields a test fills in.
NON_FIELD_TYPES = {"hidden", "submit", "button", "reset", "image"}

BUTTON_TAGS = {"button", "Button", "VBtn", "BButton"}
LINK_TAGS = {"a", "router-link", "RouterLink", "nuxt-link", "NuxtLink", "NavLink"}
#: Tags whose click handler makes them actionable even without a button role.
ROLE_ATTRIBUTE = "role"

#: Page directories, matching the convention both ecosystems use.
PAGE_DIRS = {"pages", "views", "routes", "screens"}
LAYOUT_DIRS = {"layouts"}


@dataclass
class SFCResult:
    """What one scan of the single-file components found."""

    components: list[Component] = field(default_factory=list)
    forms: list[Form] = field(default_factory=list)
    elements: list[InteractiveElement] = field(default_factory=list)


class SFCAnalyzer:
    """Reads the markup half of every ``.vue`` / ``.svelte`` file."""

    scope = "sfc"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context

    def analyze(self) -> SFCResult:
        result = SFCResult()
        for source in self.context.index.sfc_files():
            try:
                self._analyze_file(source, result)
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the scan
                self.context.warn(
                    self.scope, f"single-file component analysis failed: {exc}",
                    source.rel_path,
                )
        return result

    def _analyze_file(self, source: SourceFile, result: SFCResult) -> None:
        markup = self.context.index.get_markup(source)
        if markup is None:
            return
        tags = list(iter_tags(markup))
        if not tags:
            return

        name = component_name(source.rel_path)
        labels = _label_map(markup, tags)
        handlers = _script_handlers(source)

        forms = self._collect_forms(source, markup, tags, name, labels)
        elements = self._collect_elements(source, markup, tags, name)
        result.forms.extend(forms)
        result.elements.extend(elements)
        result.components.append(
            Component(
                name=name,
                source=SourceRef(file=source.rel_path, line=1, symbol=name),
                kind=_component_kind(source.rel_path),
                is_exported=True,
                is_default_export=True,
                renders_form=bool(forms),
                renders=_child_components(tags),
                event_handlers=_event_handlers(tags, handlers),
            )
        )

    # -- forms -------------------------------------------------------------

    def _collect_forms(
        self,
        source: SourceFile,
        markup: bytes,
        tags: list[MarkupTag],
        component: str,
        labels: dict[str, str],
    ) -> list[Form]:
        forms: list[Form] = []
        for tag in tags:
            if tag.name.lower() != "form":
                continue
            end = matching_close(markup, tag)
            inside = [t for t in tags if t.start > tag.start and (end is None or t.start < end)]

            fields = [
                built
                for child in inside
                if (built := _build_field(child, markup, source.rel_path, labels)) is not None
            ]
            submit = _submit_control(inside)
            forms.append(
                Form(
                    id=_form_id(source.rel_path, component, tag.line),
                    component=component,
                    source=_ref(source.rel_path, tag),
                    fields=fields,
                    submit_handler=tag.event("submit"),
                    submit_label=inner_text(markup, submit) if submit is not None else None,
                    has_file_upload=any(f.input_type == "file" for f in fields),
                    declaration="form-element",
                    confidence=Confidence.CONFIRMED,
                )
            )
        return forms

    # -- interactive elements ----------------------------------------------

    def _collect_elements(
        self, source: SourceFile, markup: bytes, tags: list[MarkupTag], component: str
    ) -> list[InteractiveElement]:
        found: list[InteractiveElement] = []
        for tag in tags:
            base = tag.name.rsplit(".", 1)[-1]
            click = tag.event("click")

            if base in BUTTON_TAGS or base.endswith("Button"):
                kind = "submit" if tag.static("type") == "submit" else "button"
            elif base in LINK_TAGS:
                kind = "link"
            elif click and tag.static(ROLE_ATTRIBUTE):
                kind = tag.static(ROLE_ATTRIBUTE) or "button"
            else:
                continue

            label = _element_label(tag, markup)
            href = tag.value_of("to") or tag.value_of("href")

            # A link with neither destination nor handler is decoration.
            if kind == "link" and not href and not click:
                continue
            if kind != "link" and not label and not click:
                continue

            found.append(
                InteractiveElement(
                    kind=kind,
                    label=label,
                    handler=_handler_name(tag),
                    href=href,
                    test_id=tag.static("data-testid") or tag.static("data-test-id"),
                    component=component,
                    source=_ref(source.rel_path, tag, symbol=_handler_name(tag)),
                    disabled_expression=_disabled_expression(tag),
                )
            )
        return found


# -- helpers --------------------------------------------------------------


def component_name(rel_path: str) -> str:
    """A single-file component is named by its file. ``+page.svelte`` is not.

    Every addressable file in a SvelteKit app is called ``+page`` or
    ``+layout``, so the route directories are what distinguish them:

    ``src/routes/posts/[id]/+page.svelte`` -> ``PostsIdPage``
    ``src/routes/(app)/profile/+layout.svelte`` -> ``ProfileLayout``
    ``src/routes/+page.svelte`` -> ``RootPage``

    Layout groups contribute no name because they contribute no URL segment.
    """
    path = Path(rel_path)
    stem = path.stem
    if not stem.startswith("+"):
        return stem

    parts = list(path.parent.parts)
    if "routes" in parts:
        parts = parts[len(parts) - 1 - parts[::-1].index("routes") + 1 :]

    words: list[str] = []
    for part in parts:
        if part.startswith("(") and part.endswith(")"):
            continue  # a group is organisational, not addressable
        cleaned = part.strip("[]").lstrip(".").split("=")[0]
        words += [w for w in safe_slug(cleaned).split("-") if w]

    name = "".join(word.capitalize() for word in words) or "Root"
    # `+page.server` and `+layout.ts` share the stem prefix; only the kind matters.
    kind = stem[1:].split(".")[0]
    return name + kind.capitalize()


def _component_kind(rel_path: str) -> str:
    parts = {part.lower() for part in Path(rel_path).parts[:-1]}
    if parts & LAYOUT_DIRS or Path(rel_path).stem.startswith("+layout"):
        return "layout"
    if parts & PAGE_DIRS or Path(rel_path).stem.startswith("+page"):
        return "page"
    return "component"


def _ref(rel_path: str, tag: MarkupTag, symbol: str | None = None) -> SourceRef:
    return SourceRef(file=rel_path, line=tag.line, column=tag.column, symbol=symbol)


def _form_id(rel_path: str, component: str | None, line: int) -> str:
    """Matches the id scheme in :mod:`webqa.analyzer.forms`, so ids are uniform."""
    stem = safe_slug(rel_path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
    part = safe_slug(component) if component else stem
    return f"form:{stem}:{part}:{line}"


def _build_field(
    tag: MarkupTag, markup: bytes, rel_path: str, labels: dict[str, str]
) -> FormField | None:
    name_lower = tag.name.lower()
    if name_lower not in INPUT_TAGS:
        return None

    input_type = tag.static("type")
    if input_type is None:
        input_type = "textarea" if name_lower == "textarea" else (
            "select" if name_lower == "select" else "text"
        )
    if input_type in NON_FIELD_TYPES:
        return None

    element_id = tag.static("id")
    bound = tag.model()
    # `name` is what a form submits under; fall back to the id, then to the
    # variable the control is bound to, which is what the template calls it.
    name = tag.static("name") or element_id or (bound.value if bound else None)

    label = tag.static("aria-label") or tag.static("label")
    if label is None and element_id:
        label = labels.get(element_id)

    required = tag.attr("required") is not None
    validation = FormFieldValidation(
        required=required,
        min_length=_int_attr(tag, "minlength"),
        max_length=_int_attr(tag, "maxlength"),
        pattern=tag.static("pattern"),
        min_value=tag.static("min"),
        max_value=tag.static("max"),
        source_of_rules=["html"] if required else [],
    )

    return FormField(
        name=name,
        input_type=input_type,
        label=label,
        placeholder=tag.static("placeholder"),
        test_id=tag.static("data-testid") or tag.static("data-test-id"),
        element=name_lower,
        options=_select_options(markup, tag) if input_type == "select" else [],
        validation=validation,
        source=_ref(rel_path, tag, symbol=name),
    )


def _int_attr(tag: MarkupTag, name: str) -> int | None:
    raw = tag.static(name)
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _select_options(markup: bytes, select: MarkupTag) -> list[str]:
    """Literal ``<option>`` labels. A ``v-for`` list is not literal."""
    end = matching_close(markup, select)
    if end is None:
        return []
    options: list[str] = []
    for tag in iter_tags(markup[select.end : end]):
        if tag.name.lower() != "option":
            continue
        text = inner_text(markup[select.end : end], tag)
        value = tag.static("value")
        if text:
            options.append(text)
        elif value:
            options.append(value)
    return options


def _submit_control(inside: list[MarkupTag]) -> MarkupTag | None:
    for tag in inside:
        if tag.name.lower() == "button" and tag.static("type") != "button":
            return tag
        if tag.name.lower() == "input" and tag.static("type") == "submit":
            return tag
    return None


def _element_label(tag: MarkupTag, markup: bytes) -> str | None:
    text = inner_text(markup, tag)
    if text:
        return text
    for attribute in ("aria-label", "title", "alt", "label"):
        value = tag.static(attribute)
        if value:
            return value
    return None


def _handler_name(tag: MarkupTag) -> str | None:
    """The function a control invokes, as written in the template."""
    for event in ("click", "submit", "press"):
        expression = tag.event(event)
        if not expression:
            continue
        # `save()` and `() => save()` both name `save`; `count++` names nothing.
        cleaned = expression.strip()
        if "=>" in cleaned:
            cleaned = cleaned.split("=>", 1)[1].strip()
        identifier = cleaned.split("(", 1)[0].strip()
        if identifier and identifier.replace(".", "").replace("$", "").replace("_", "").isalnum():
            return identifier
    return None


def _disabled_expression(tag: MarkupTag) -> str | None:
    attribute = tag.attr("disabled")
    if attribute is None:
        return None
    return attribute.value or "true"


def _label_map(markup: bytes, tags: list[MarkupTag]) -> dict[str, str]:
    """``<label for="email">`` -> its text, for associating labels with fields."""
    labels: dict[str, str] = {}
    for tag in tags:
        if tag.name.lower() != "label":
            continue
        target = tag.static("for")
        text = inner_text(markup, tag)
        if target and text:
            labels[target] = text
    return labels


def _child_components(tags: list[MarkupTag]) -> list[str]:
    """Component tags rendered by this template, for the dependency graph."""
    found: list[str] = []
    for tag in tags:
        name = tag.name
        if name[0].isupper() or "-" in name:
            if name.lower() in LINK_TAGS or name in LINK_TAGS:
                continue
            if name not in found:
                found.append(name)
    return found


def _event_handlers(tags: list[MarkupTag], declared: set[str]) -> list[str]:
    """Handlers the template invokes, preferring those the script declares.

    An expression such as ``@click="count++"`` names no function, and a handler
    that only the script knows about is not wired to anything yet. When the
    script could not be read, the template's own names stand: reporting fewer
    handlers than exist would be as wrong as inventing them.
    """
    named = _template_handlers(tags)
    if not declared:
        return sorted(named)
    confirmed = [name for name in named if name.split(".")[0] in declared]
    return sorted(confirmed or named)


def _template_handlers(tags: list[MarkupTag]) -> list[str]:
    found: list[str] = []
    for tag in tags:
        handler = _handler_name(tag)
        if handler and handler not in found:
            found.append(handler)
    return found


def _script_handlers(source: SourceFile) -> set[str]:
    """Function names declared in the component's script.

    Used only to prefer handlers that genuinely exist; when the script cannot
    be read the template's own names are kept rather than dropped.
    """
    try:
        raw = source.path.read_bytes()
    except OSError:
        return set()
    document = split_sfc(raw, source.suffix)
    if not document.has_script():
        return set()
    text = document.script_source().decode("utf-8", "replace")
    names = set(re.findall(r"\bfunction\s+([A-Za-z_$][\w$]*)", text))
    names |= set(re.findall(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=", text))
    return names


def is_svelte(rel_path: str) -> bool:
    return rel_path.lower().endswith(SVELTE_SUFFIX)


__all__ = ["SFCAnalyzer", "SFCResult", "component_name"]
