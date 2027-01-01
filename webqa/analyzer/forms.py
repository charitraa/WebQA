"""Form discovery.

Forms are found in two ways:

* a real ``<form>`` element (high confidence), and
* an *input cluster* -- a component that renders inputs plus a submit-looking
  button without a ``<form>`` tag, which is common in React (confidence
  ``LIKELY``, and recorded as such).

For each field we resolve the accessible name the way a browser would, because
that is exactly what the Playwright layer will use as a selector later.
"""

from __future__ import annotations

import re

from tree_sitter import Node

from webqa.analyzer.context import AnalysisContext
from webqa.analyzer.models import (
    Confidence,
    Form,
    FormField,
    FormFieldValidation,
)
from webqa.analyzer.tsparse import (
    JSX_ELEMENT_TYPES,
    JsxTag,
    ParsedFile,
    iter_nodes,
    jsx_label,
    read_jsx_tag,
)
from webqa.util.paths import safe_slug

NATIVE_INPUT_TAGS = {"input", "textarea", "select"}

#: Component tags from popular UI kits that render a single form control.
COMPONENT_INPUT_RE = re.compile(
    r"^(?:Text)?(?:Input|Field|TextField|TextArea|Textarea|Select|Checkbox|Radio|Switch|"
    r"NumberInput|EmailInput|PasswordInput|DatePicker|FileInput|Combobox|Autocomplete)$"
)

VALIDATION_LIBRARIES = {
    "zod": "zod",
    "yup": "yup",
    "joi": "joi",
    "react-hook-form": "react-hook-form",
    "@hookform/resolvers": "react-hook-form",
    "formik": "formik",
    "class-validator": "class-validator",
    "valibot": "valibot",
}

SUBMIT_LABEL_RE = re.compile(
    r"\b(submit|save|send|create|register|sign\s?up|sign\s?in|log\s?in|login|continue|"
    r"reset|update|confirm|apply|search|next|post|add)\b",
    re.IGNORECASE,
)


class FormAnalyzer:
    scope = "forms"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context

    def analyze(self) -> list[Form]:
        forms: list[Form] = []
        for parsed in self.context.index.parsed_js():
            try:
                forms.extend(self._analyze_file(parsed))
            except Exception as exc:  # noqa: BLE001
                self.context.warn(self.scope, f"form extraction failed: {exc}", parsed.rel_path)
        return forms

    # -- per file ----------------------------------------------------------

    def _analyze_file(self, parsed: ParsedFile) -> list[Form]:
        libraries = _validation_libraries(parsed)
        labels = _label_map(parsed)
        forms: list[Form] = []
        consumed: set[int] = set()

        for element in iter_nodes(parsed.root, JSX_ELEMENT_TYPES):
            tag = read_jsx_tag(element, parsed)
            if tag is None or tag.name != "form":
                continue
            form = self._build_form(
                tag, parsed, labels, libraries, declaration="form-element"
            )
            if form is not None:
                forms.append(form)
                for descendant in iter_nodes(element, JSX_ELEMENT_TYPES):
                    consumed.add(descendant.id)

        forms.extend(self._input_clusters(parsed, labels, libraries, consumed))
        return forms

    def _build_form(
        self,
        tag: JsxTag,
        parsed: ParsedFile,
        labels: dict[str, str],
        libraries: list[str],
        declaration: str,
        component: str | None = None,
        root_node: Node | None = None,
    ) -> Form | None:
        node = root_node if root_node is not None else tag.node
        fields = _collect_fields(node, parsed, labels, libraries)
        if not fields:
            return None

        submit_handler = _handler_name(tag.attr("onSubmit"), parsed) if tag else None
        submit_label = _submit_label(node, parsed)
        enclosing = _enclosing_component(node, parsed) if component is None else component

        form_id = _form_id(parsed.rel_path, enclosing, parsed.line_of(node))
        return Form(
            id=form_id,
            component=enclosing,
            source=parsed.ref(node, symbol=enclosing),
            fields=fields,
            submit_handler=submit_handler,
            submit_label=submit_label,
            has_file_upload=any(f.input_type == "file" for f in fields),
            validation_libraries=libraries,
            declaration=declaration,
            confidence=(
                Confidence.CONFIRMED if declaration == "form-element" else Confidence.LIKELY
            ),
        )

    def _input_clusters(
        self,
        parsed: ParsedFile,
        labels: dict[str, str],
        libraries: list[str],
        consumed: set[int],
    ) -> list[Form]:
        """Components with inputs and a submit button but no <form> tag."""
        from webqa.analyzer.components import _component_candidate, _is_component_name

        clusters: list[Form] = []
        for node in iter_nodes(parsed.root):
            candidate = _component_candidate(node, parsed)
            if candidate is None:
                continue
            name, body, declaration_node = candidate
            if not _is_component_name(name):
                continue

            input_nodes = [
                element
                for element in iter_nodes(body, JSX_ELEMENT_TYPES)
                if element.id not in consumed and _is_input_tag(element, parsed)
            ]
            if not input_nodes:
                continue
            if not _submit_label(body, parsed):
                continue

            handler = _cluster_handler(body, parsed)
            fields = _collect_fields(body, parsed, labels, libraries, skip=consumed)
            if not fields:
                continue

            clusters.append(
                Form(
                    id=_form_id(parsed.rel_path, name, parsed.line_of(declaration_node)),
                    component=name,
                    source=parsed.ref(declaration_node, symbol=name),
                    fields=fields,
                    submit_handler=handler,
                    submit_label=_submit_label(body, parsed),
                    has_file_upload=any(f.input_type == "file" for f in fields),
                    validation_libraries=libraries,
                    declaration="input-cluster",
                    confidence=Confidence.LIKELY,
                )
            )
            for element in iter_nodes(body, JSX_ELEMENT_TYPES):
                consumed.add(element.id)
        return clusters


# -- field extraction -----------------------------------------------------


def _collect_fields(
    root: Node,
    parsed: ParsedFile,
    labels: dict[str, str],
    libraries: list[str],
    skip: set[int] | None = None,
) -> list[FormField]:
    fields: list[FormField] = []
    seen_keys: set[str] = set()

    for element in iter_nodes(root, JSX_ELEMENT_TYPES):
        if skip is not None and element.id in skip and element is not root:
            continue
        if not _is_input_tag(element, parsed):
            continue
        tag = read_jsx_tag(element, parsed)
        if tag is None:
            continue
        field = _build_field(tag, parsed, labels, libraries)
        if field is None:
            continue
        key = f"{field.name or ''}|{field.label or ''}|{field.placeholder or ''}|{field.input_type}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        fields.append(field)
    return fields


def _is_input_tag(element: Node, parsed: ParsedFile) -> bool:
    tag = read_jsx_tag(element, parsed)
    if tag is None:
        return False
    base = tag.name.rsplit(".", 1)[-1]
    if tag.name in NATIVE_INPUT_TAGS:
        return True
    if COMPONENT_INPUT_RE.match(base):
        # A component tag only counts when it carries form-control attributes.
        return any(
            tag.has_attr(attribute)
            for attribute in ("name", "label", "placeholder", "type", "value", "id")
        )
    return False


def _build_field(
    tag: JsxTag, parsed: ParsedFile, labels: dict[str, str], libraries: list[str]
) -> FormField | None:
    base = tag.name.rsplit(".", 1)[-1]
    element_kind = tag.name if tag.name in NATIVE_INPUT_TAGS else "custom"

    input_type = tag.attr_value("type") or _toggled_type(tag, parsed)
    if input_type is None:
        if tag.name == "textarea" or base in {"TextArea", "Textarea"}:
            input_type = "textarea"
        elif tag.name == "select" or base in {"Select", "Combobox", "Autocomplete"}:
            input_type = "select"
        elif base in {"Checkbox", "Switch"}:
            input_type = "checkbox"
        elif base == "Radio":
            input_type = "radio"
        else:
            input_type = "text"

    if input_type in {"hidden", "submit", "button", "reset", "image"}:
        return None

    name = tag.attr_value("name")
    element_id = tag.attr_value("id")
    label = tag.attr_value("label") or tag.attr_value("aria-label")
    if label is None and element_id:
        label = labels.get(element_id)
    if label is None:
        label = _wrapping_label_text(tag.node, parsed)

    validation = FormFieldValidation(
        required=tag.has_attr("required"),
        min_length=_int_attr(tag, "minLength") or _int_attr(tag, "minlength"),
        max_length=_int_attr(tag, "maxLength") or _int_attr(tag, "maxlength"),
        pattern=tag.attr_value("pattern"),
        min_value=tag.attr_value("min"),
        max_value=tag.attr_value("max"),
        source_of_rules=(["html"] if tag.has_attr("required") else []) + list(libraries),
    )

    options: list[str] = []
    if input_type == "select":
        options = _select_options(tag.node, parsed)

    return FormField(
        name=name or element_id,
        input_type=input_type,
        label=label,
        placeholder=tag.attr_value("placeholder"),
        test_id=tag.attr_value("data-testid") or tag.attr_value("data-test-id"),
        element=element_kind,
        options=options,
        validation=validation,
        source=parsed.ref(tag.node, symbol=name or element_id),
    )


def _toggled_type(tag: JsxTag, parsed: ParsedFile) -> str | None:
    """``type={show ? "text" : "password"}`` is a password field with a reveal button."""
    attribute = tag.attr("type")
    if attribute is None or attribute.value_node is None:
        return None
    for node in iter_nodes(attribute.value_node, {"string"}):
        if parsed.text(node).strip("\"'`") == "password":
            return "password"
    return None


def _int_attr(tag: JsxTag, name: str) -> int | None:
    raw = tag.attr_value(name)
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def _select_options(node: Node, parsed: ParsedFile) -> list[str]:
    options: list[str] = []
    for element in iter_nodes(node, JSX_ELEMENT_TYPES):
        tag = read_jsx_tag(element, parsed)
        if tag is None or tag.name not in {"option", "Option"}:
            continue
        text = tag.text_content() or tag.attr_value("value")
        if text:
            options.append(text)
    return options


def _label_map(parsed: ParsedFile) -> dict[str, str]:
    """``htmlFor`` -> label text, for the whole file."""
    mapping: dict[str, str] = {}
    for element in iter_nodes(parsed.root, JSX_ELEMENT_TYPES):
        tag = read_jsx_tag(element, parsed)
        if tag is None or tag.name != "label":
            continue
        target = tag.attr_value("htmlFor") or tag.attr_value("for")
        text = tag.text_content()
        if target and text:
            mapping[target] = text
    return mapping


def _wrapping_label_text(node: Node, parsed: ParsedFile) -> str | None:
    """``<label>Email <input /></label>`` -- the label wraps the control."""
    current = node.parent
    depth = 0
    while current is not None and depth < 4:
        depth += 1
        if current.type in JSX_ELEMENT_TYPES:
            tag = read_jsx_tag(current, parsed)
            if tag is not None and tag.name == "label":
                text = tag.text_content()
                return text or None
        current = current.parent
    return None


# -- form-level details ---------------------------------------------------


def _handler_name(attribute, parsed: ParsedFile) -> str | None:
    if attribute is None or attribute.value_node is None:
        return None
    text = parsed.text(attribute.value_node).strip("{} \n\t")
    match = re.match(r"^([A-Za-z_$][\w$.]*)", text)
    if match:
        return match.group(1)
    # Inline arrow calling a named function: `{() => doLogin()}`
    inner = re.search(r"=>\s*([A-Za-z_$][\w$.]*)\s*\(", text)
    return inner.group(1) if inner else None


def _cluster_handler(body: Node, parsed: ParsedFile) -> str | None:
    """For a form-less cluster, use the submit button's onClick handler."""
    for element in iter_nodes(body, JSX_ELEMENT_TYPES):
        tag = read_jsx_tag(element, parsed)
        if tag is None:
            continue
        base = tag.name.rsplit(".", 1)[-1]
        if base not in {"button", "Button"}:
            continue
        label = jsx_label(tag, parsed) or tag.attr_value("children") or ""
        if tag.attr_value("type") == "submit" or SUBMIT_LABEL_RE.search(label):
            return _handler_name(tag.attr("onClick"), parsed)
    return None


def _submit_label(root: Node, parsed: ParsedFile) -> str | None:
    """The visible text of the control that submits the form."""
    fallback: str | None = None
    for element in iter_nodes(root, JSX_ELEMENT_TYPES):
        tag = read_jsx_tag(element, parsed)
        if tag is None:
            continue
        base = tag.name.rsplit(".", 1)[-1]
        if base not in {"button", "Button", "input", "SubmitButton"}:
            continue
        if base == "input":
            if tag.attr_value("type") != "submit":
                continue
            value = tag.attr_value("value")
            if value:
                return value
            continue
        label = jsx_label(tag, parsed) or tag.attr_value("aria-label") or ""
        if tag.attr_value("type") == "submit":
            return label or "Submit"
        if label and SUBMIT_LABEL_RE.search(label) and fallback is None:
            fallback = label
    return fallback


def _enclosing_component(node: Node, parsed: ParsedFile) -> str | None:
    from webqa.analyzer.components import _component_candidate, _is_component_name

    current = node.parent
    while current is not None:
        candidate = _component_candidate(current, parsed)
        if candidate is not None:
            name = candidate[0]
            if _is_component_name(name):
                return name
        current = current.parent
    return None


def _form_id(rel_path: str, component: str | None, line: int) -> str:
    stem = safe_slug(rel_path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
    part = safe_slug(component) if component else stem
    return f"form:{stem}:{part}:{line}"


def _validation_libraries(parsed: ParsedFile) -> list[str]:
    """Validation libraries imported by this file."""
    found: list[str] = []
    for node in iter_nodes(parsed.root, {"import_statement"}):
        source_node = node.child_by_field_name("source")
        if source_node is None:
            continue
        module = parsed.text(source_node).strip("\"'")
        for prefix, label in VALIDATION_LIBRARIES.items():
            if module == prefix or module.startswith(prefix + "/"):
                if label not in found:
                    found.append(label)
    return found
