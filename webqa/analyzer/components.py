"""React component discovery.

A component is a function (declaration, expression or arrow), or a class
extending ``React.Component``, whose body produces JSX. For each one we record
the hooks it calls, the event handlers it defines, the components it renders
and whether it is exported -- everything the dependency graph and the planner
need later.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from webqa.analyzer.context import AnalysisContext
from webqa.analyzer.models import Component, ComponentProp, Hook
from webqa.analyzer.tsparse import (
    JSX_ELEMENT_TYPES,
    ParsedFile,
    iter_nodes,
    read_jsx_tag,
)

HOOK_RE = re.compile(r"^use[A-Z][A-Za-z0-9_]*$")
HANDLER_RE = re.compile(r"^(?:handle|on)[A-Z][A-Za-z0-9_]*$")
PAGE_DIR_RE = re.compile(r"(?:^|/)(?:pages|views|screens|routes)(?:/|$)", re.IGNORECASE)
LAYOUT_RE = re.compile(r"Layout$|^Layout")
PROVIDER_RE = re.compile(r"Provider$|Context$")
HOC_RE = re.compile(r"^with[A-Z]")

#: JSX tags that are DOM form controls rather than components.
FORM_TAGS = {"form", "input", "textarea", "select"}


class ComponentAnalyzer:
    scope = "components"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context

    def analyze(self) -> list[Component]:
        components: list[Component] = []
        for parsed in self.context.index.parsed_js():
            try:
                components.extend(self._analyze_file(parsed))
            except Exception as exc:  # noqa: BLE001
                self.context.warn(
                    self.scope, f"component extraction failed: {exc}", parsed.rel_path
                )
        return components

    # -- per file ----------------------------------------------------------

    def _analyze_file(self, parsed: ParsedFile) -> list[Component]:
        exported_names, default_export = _export_names(parsed)
        found: list[Component] = []
        seen_nodes: set[int] = set()

        for node in iter_nodes(parsed.root):
            candidate = _component_candidate(node, parsed)
            if candidate is None:
                continue
            name, body_node, kind_node = candidate
            if kind_node.id in seen_nodes:
                continue
            if not _is_component_name(name):
                continue
            if not _contains_jsx(body_node):
                continue
            seen_nodes.add(kind_node.id)

            component = Component(
                name=name,
                source=parsed.ref(kind_node, symbol=name),
                kind=self._classify(name, parsed, is_default=name == default_export),
                is_exported=name in exported_names or name == default_export,
                is_default_export=name == default_export,
                hooks=_collect_hooks(body_node, parsed),
                props=_collect_props(kind_node, parsed),
                renders=_collect_rendered(body_node, parsed, name),
                event_handlers=_collect_handlers(body_node, parsed),
                renders_form=_renders_form(body_node, parsed),
            )
            found.append(component)
        return found

    def _classify(self, name: str, parsed: ParsedFile, is_default: bool) -> str:
        """Label a component.

        Living in ``pages/`` is not on its own enough to be a page -- helper
        components share that directory. The component must also be the file's
        main export or share its filename.
        """
        if PROVIDER_RE.search(name):
            return "context-provider"
        if HOC_RE.match(name):
            return "hoc"
        if LAYOUT_RE.search(name):
            return "layout"
        if re.search(r"(?:Page|Screen|View)$", name):
            return "page"
        if PAGE_DIR_RE.search(parsed.rel_path):
            stem = Path(parsed.rel_path).stem
            if is_default or stem.lower() in {name.lower(), f"{name.lower()}page"}:
                return "page"
        return "component"


# -- helpers --------------------------------------------------------------


def _component_candidate(node: Node, parsed: ParsedFile) -> tuple[str, Node, Node] | None:
    """Return ``(name, body_node, declaration_node)`` for component-shaped nodes."""
    if node.type == "function_declaration":
        name_node = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        if name_node is not None and body is not None:
            return parsed.text(name_node), body, node

    if node.type == "class_declaration":
        name_node = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        heritage = parsed.text(node)
        if name_node is not None and body is not None and "extends" in heritage:
            if re.search(r"extends\s+(?:React\.)?(?:Pure)?Component", heritage):
                return parsed.text(name_node), body, node

    if node.type == "variable_declarator":
        name_node = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if name_node is None or value is None or name_node.type != "identifier":
            return None
        target = _unwrap_component_expression(value)
        if target is None:
            return None
        body = target.child_by_field_name("body") or target
        return parsed.text(name_node), body, node

    return None


def _unwrap_component_expression(value: Node) -> Node | None:
    """See through ``memo(...)``, ``forwardRef(...)`` and parentheses."""
    current = value
    for _ in range(6):
        if current.type in {"arrow_function", "function_expression"}:
            return current
        if current.type == "parenthesized_expression":
            children = [c for c in current.named_children if c.type != "comment"]
            if not children:
                return None
            current = children[0]
            continue
        if current.type == "call_expression":
            arguments = current.child_by_field_name("arguments")
            if arguments is None:
                return None
            named = [c for c in arguments.named_children if c.type != "comment"]
            if not named:
                return None
            current = named[0]
            continue
        return None
    return None


def _is_component_name(name: str) -> bool:
    """Component names are capitalised.

    Higher-order components (``withAuth``) are the documented exception and
    are kept, because they frequently wrap the guards on protected routes.
    """
    if not name:
        return False
    if HOC_RE.match(name):
        return True
    return name[0].isupper() and not name.isupper()


def _contains_jsx(node: Node) -> bool:
    for _ in iter_nodes(node, JSX_ELEMENT_TYPES | {"jsx_fragment"}):
        return True
    return False


def _collect_hooks(body: Node, parsed: ParsedFile) -> list[Hook]:
    hooks: list[Hook] = []
    seen: set[str] = set()
    for call in iter_nodes(body, {"call_expression"}):
        function_node = call.child_by_field_name("function")
        if function_node is None:
            continue
        name = parsed.text(function_node)
        if function_node.type == "member_expression":
            name = parsed.text(function_node.child_by_field_name("property"))
        if HOOK_RE.match(name) and name not in seen:
            seen.add(name)
            hooks.append(Hook(name=name, line=parsed.line_of(call)))
    return hooks


def _collect_handlers(body: Node, parsed: ParsedFile) -> list[str]:
    """Names of handler-shaped functions defined inside the component."""
    handlers: list[str] = []
    seen: set[str] = set()
    for node in iter_nodes(body, {"variable_declarator", "function_declaration"}):
        name_node = node.child_by_field_name("name")
        if name_node is None or name_node.type != "identifier":
            continue
        name = parsed.text(name_node)
        if not HANDLER_RE.match(name) or name in seen:
            continue
        if node.type == "variable_declarator":
            value = node.child_by_field_name("value")
            if value is None or value.type not in {
                "arrow_function",
                "function_expression",
                "call_expression",
            }:
                continue
        seen.add(name)
        handlers.append(name)
    return handlers


def _collect_rendered(body: Node, parsed: ParsedFile, self_name: str) -> list[str]:
    rendered: list[str] = []
    seen: set[str] = set()
    for element in iter_nodes(body, JSX_ELEMENT_TYPES):
        tag = read_jsx_tag(element, parsed)
        if tag is None or not tag.is_component:
            continue
        base = tag.name.split(".")[0]
        if base == self_name or base in seen:
            continue
        seen.add(base)
        rendered.append(base)
    return rendered


def _renders_form(body: Node, parsed: ParsedFile) -> bool:
    for element in iter_nodes(body, JSX_ELEMENT_TYPES):
        tag = read_jsx_tag(element, parsed)
        if tag is not None and tag.name in FORM_TAGS:
            return True
    return False


def _collect_props(declaration: Node, parsed: ParsedFile) -> list[ComponentProp]:
    """Read props from a destructured parameter or a TS type annotation."""
    function_node = declaration
    if declaration.type == "variable_declarator":
        value = declaration.child_by_field_name("value")
        unwrapped = _unwrap_component_expression(value) if value is not None else None
        if unwrapped is not None:
            function_node = unwrapped

    parameters = function_node.child_by_field_name("parameters")
    if parameters is None:
        return []

    props: list[ComponentProp] = []
    for parameter in parameters.named_children:
        target = parameter
        type_annotation = None
        if parameter.type in {"required_parameter", "optional_parameter"}:
            target = parameter.child_by_field_name("pattern") or parameter
            type_node = parameter.child_by_field_name("type")
            type_annotation = parsed.text(type_node).lstrip(": ") if type_node else None

        if target.type == "object_pattern":
            for item in target.named_children:
                if item.type == "shorthand_property_identifier_pattern":
                    props.append(ComponentProp(name=parsed.text(item)))
                elif item.type == "pair_pattern":
                    key = item.child_by_field_name("key")
                    if key is not None:
                        props.append(ComponentProp(name=parsed.text(key)))
                elif item.type == "object_assignment_pattern":
                    left = item.child_by_field_name("left")
                    if left is not None:
                        name = parsed.text(left).split(":")[0].strip()
                        props.append(ComponentProp(name=name, optional=True))
                elif item.type == "rest_pattern":
                    props.append(ComponentProp(name="...rest"))
        elif target.type == "identifier" and type_annotation:
            props.append(ComponentProp(name=parsed.text(target), type_annotation=type_annotation))
        break  # only the first parameter carries props
    return props


def _export_names(parsed: ParsedFile) -> tuple[set[str], str | None]:
    """Names exported from a module, plus the default-exported name if any."""
    exported: set[str] = set()
    default_export: str | None = None

    for node in iter_nodes(parsed.root, {"export_statement"}):
        text = parsed.text(node)
        is_default = any(child.type == "default" for child in node.children)

        declaration = node.child_by_field_name("declaration")
        if declaration is not None:
            if declaration.type in {"function_declaration", "class_declaration"}:
                name_node = declaration.child_by_field_name("name")
                if name_node is not None:
                    name = parsed.text(name_node)
                    exported.add(name)
                    if is_default:
                        default_export = name
            elif declaration.type == "lexical_declaration":
                for declarator in declaration.named_children:
                    name_node = declarator.child_by_field_name("name")
                    if name_node is not None and name_node.type == "identifier":
                        exported.add(parsed.text(name_node))
            continue

        if is_default:
            value = node.child_by_field_name("value")
            candidates = [
                c for c in node.named_children if c.type in {"identifier", "call_expression"}
            ]
            target = value if value is not None else (candidates[0] if candidates else None)
            if target is not None:
                if target.type == "identifier":
                    default_export = parsed.text(target)
                    exported.add(default_export)
                else:
                    inner = _unwrap_call_identifier(target, parsed)
                    if inner:
                        default_export = inner
                        exported.add(inner)
            continue

        for clause in node.named_children:
            if clause.type == "export_clause":
                for specifier in clause.named_children:
                    name_node = specifier.child_by_field_name("name")
                    alias_node = specifier.child_by_field_name("alias")
                    if name_node is not None:
                        exported.add(parsed.text(name_node))
                    if alias_node is not None and parsed.text(alias_node) == "default":
                        default_export = parsed.text(name_node)
        if "export default" in text and default_export is None:
            match = re.search(r"export\s+default\s+([A-Za-z_$][\w$]*)", text)
            if match:
                default_export = match.group(1)
                exported.add(default_export)

    return exported, default_export


def _unwrap_call_identifier(node: Node, parsed: ParsedFile) -> str | None:
    """``export default memo(Login)`` -> ``Login``."""
    arguments = node.child_by_field_name("arguments")
    if arguments is None:
        return None
    for child in arguments.named_children:
        if child.type == "identifier":
            return parsed.text(child)
        if child.type == "call_expression":
            return _unwrap_call_identifier(child, parsed)
    return None
