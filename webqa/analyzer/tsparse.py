"""Tree-sitter facade for JavaScript / TypeScript / JSX source.

All grammar-version quirks are contained in this module so the individual
analyzers work with a small, stable vocabulary: parsed files, JSX tags,
attributes, call expressions and enclosing functions.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from tree_sitter import Language, Node, Parser, Tree

from webqa.analyzer.models import SourceRef

JS_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs"}
TS_SUFFIXES = {".ts", ".tsx", ".mts", ".cts"}
SUPPORTED_SUFFIXES = JS_SUFFIXES | TS_SUFFIXES


class ParseUnavailable(RuntimeError):
    """Raised when a tree-sitter grammar could not be loaded."""


@cache
def _language_for(kind: str) -> Language:
    """Load and cache a tree-sitter language.

    ``tsx`` is used for every JS/JSX file because the TSX grammar is a strict
    superset for our purposes and keeps JSX handling uniform.
    """
    try:
        if kind == "ts":
            import tree_sitter_typescript as tst

            return Language(tst.language_typescript())
        if kind == "tsx":
            import tree_sitter_typescript as tst

            return Language(tst.language_tsx())
        import tree_sitter_javascript as tsj

        return Language(tsj.language())
    except ImportError as exc:  # pragma: no cover - depends on install
        raise ParseUnavailable(f"tree-sitter grammar for {kind!r} is not installed: {exc}") from exc


def language_kind(path: Path) -> str:
    """Pick the grammar for a file. Plain ``.ts`` avoids the TSX grammar
    because ``<T>`` type assertions are otherwise parsed as JSX."""
    suffix = path.suffix.lower()
    if suffix in {".ts", ".mts", ".cts"}:
        return "ts"
    return "tsx"


@dataclass
class ParsedFile:
    """A parsed source file plus the byte buffer needed to read node text."""

    path: Path
    rel_path: str
    source: bytes
    tree: Tree
    kind: str
    has_errors: bool = False

    @property
    def root(self) -> Node:
        return self.tree.root_node

    def text(self, node: Node | None) -> str:
        if node is None:
            return ""
        return self.source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    def line_of(self, node: Node) -> int:
        return node.start_point[0] + 1

    def column_of(self, node: Node) -> int:
        return node.start_point[1] + 1

    def ref(self, node: Node | None, symbol: str | None = None) -> SourceRef:
        if node is None:
            return SourceRef(file=self.rel_path, symbol=symbol)
        return SourceRef(
            file=self.rel_path,
            line=self.line_of(node),
            column=self.column_of(node),
            symbol=symbol,
        )


def parse_file(
    path: Path, rel_path: str, source: bytes | None = None, kind: str | None = None
) -> ParsedFile:
    """Parse *path*. ``source`` may be supplied to avoid a second read.

    *kind* overrides grammar selection, which a single-file component needs:
    its script is TypeScript or JavaScript regardless of the ``.vue`` suffix,
    and the TSX grammar would misread a ``<T>`` type assertion as a tag.
    """
    if source is None:
        source = path.read_bytes()
    kind = kind or language_kind(path)
    parser = Parser(_language_for(kind))
    tree = parser.parse(source)
    parsed = ParsedFile(
        path=path,
        rel_path=rel_path,
        source=source,
        tree=tree,
        kind=kind,
        has_errors=tree.root_node.has_error,
    )
    if parsed.has_errors and kind == "ts":
        # A `.ts` file containing JSX-like generics can fail; retry with TSX.
        retry_parser = Parser(_language_for("tsx"))
        retry_tree = retry_parser.parse(source)
        if not retry_tree.root_node.has_error:
            parsed.tree = retry_tree
            parsed.kind = "tsx"
            parsed.has_errors = False
    return parsed


def parse_text(text: str, filename: str = "inline.tsx") -> ParsedFile:
    """Parse a source string. Used heavily by the unit tests."""
    return parse_file(Path(filename), filename, text.encode("utf-8"))


# -- traversal ------------------------------------------------------------


def iter_nodes(node: Node, types: set[str] | None = None) -> Iterator[Node]:
    """Depth-first walk yielding nodes, optionally filtered by type."""
    stack = [node]
    while stack:
        current = stack.pop()
        if types is None or current.type in types:
            yield current
        stack.extend(reversed(current.children))


def find_first(node: Node, types: set[str]) -> Node | None:
    for candidate in iter_nodes(node, types):
        if candidate is not node:
            return candidate
    return None


def child_by_field(node: Node, field_name: str) -> Node | None:
    return node.child_by_field_name(field_name)


FUNCTION_TYPES = {
    "function_declaration",
    "function_expression",
    "generator_function_declaration",
    "arrow_function",
    "method_definition",
    "class_declaration",
}


def enclosing_function(node: Node, parsed: ParsedFile) -> tuple[str | None, Node | None]:
    """Walk up to the nearest named function/method/component.

    Handles ``const handleSubmit = () => {}`` by reading the variable name of
    the declarator wrapping an anonymous arrow function.
    """
    current: Node | None = node.parent
    while current is not None:
        if current.type in FUNCTION_TYPES:
            name_node = current.child_by_field_name("name")
            if name_node is not None:
                return parsed.text(name_node), current
            holder = current.parent
            if holder is not None and holder.type in {
                "variable_declarator",
                "public_field_definition",
                "pair",
            }:
                key = holder.child_by_field_name("name") or holder.child_by_field_name("key")
                if key is not None:
                    return parsed.text(key), current
            return None, current
        current = current.parent
    return None, None


# -- literal resolution ---------------------------------------------------

_TEMPLATE_SUB_RE = re.compile(r"\$\{([^}]*)\}")


def static_string(node: Node | None, parsed: ParsedFile) -> str | None:
    """Return the literal value of *node*, or ``None`` when it is dynamic.

    Understands string literals, JSX expression wrappers and template strings
    that contain no substitutions.
    """
    if node is None:
        return None
    if node.type == "jsx_expression":
        inner = _first_significant_child(node)
        return static_string(inner, parsed)
    if node.type == "string":
        fragments = [parsed.text(c) for c in node.children if c.type == "string_fragment"]
        if fragments:
            return "".join(fragments)
        return parsed.text(node).strip("\"'")
    if node.type == "template_string":
        if any(c.type == "template_substitution" for c in node.children):
            return None
        return "".join(parsed.text(c) for c in node.children if c.type == "string_fragment")
    if node.type in {"number", "true", "false"}:
        return parsed.text(node)
    if node.type == "parenthesized_expression":
        return static_string(_first_significant_child(node), parsed)
    return None


def template_pattern(
    node: Node | None,
    parsed: ParsedFile,
    constants: dict[str, str] | None = None,
) -> tuple[str | None, list[str]]:
    """Convert an expression into a URL pattern plus its dynamic segments.

    ``` `/api/posts/${id}` ``` becomes ``("/api/posts/:id", ["id"])``. String
    concatenation (``"/api/posts/" + id``) is handled the same way. Names in
    *constants* are substituted with their literal value, so a module-level
    ``const BASE_URL = "/api"`` resolves instead of becoming a fake ``:BASE_URL``
    segment. Returns ``(None, [])`` when nothing resolvable is present.
    """
    if node is None:
        return None, []

    if node.type == "jsx_expression" or node.type == "parenthesized_expression":
        return template_pattern(_first_significant_child(node), parsed, constants)

    literal = static_string(node, parsed)
    if literal is not None:
        return literal, []

    if node.type == "identifier" and constants:
        value = constants.get(parsed.text(node))
        if value is not None:
            return value, []

    if node.type == "template_string":
        parts: list[str] = []
        dynamic: list[str] = []
        for child in node.children:
            if child.type == "string_fragment":
                parts.append(parsed.text(child))
            elif child.type == "template_substitution":
                expr = _first_significant_child(child)
                if expr is not None and constants:
                    resolved = constants.get(parsed.text(expr))
                    if resolved is not None:
                        parts.append(resolved)
                        continue
                name = _expression_label(expr, parsed)
                dynamic.append(name)
                parts.append(f":{name}")
        return "".join(parts), dynamic

    operator = parsed.text(node.child_by_field_name("operator"))
    if node.type == "binary_expression" and operator == "+":
        left, left_dyn = template_pattern(node.child_by_field_name("left"), parsed, constants)
        right, right_dyn = template_pattern(node.child_by_field_name("right"), parsed, constants)
        if left is None and right is None:
            return None, []
        merged_dyn = left_dyn + right_dyn
        left_label = _expression_label(node.child_by_field_name("left"), parsed)
        right_label = _expression_label(node.child_by_field_name("right"), parsed)
        left_text = left if left is not None else f":{left_label}"
        right_text = right if right is not None else f":{right_label}"
        if left is None:
            merged_dyn.append(left_text.lstrip(":"))
        if right is None:
            merged_dyn.append(right_text.lstrip(":"))
        return left_text + right_text, merged_dyn

    return None, []


def _expression_label(node: Node | None, parsed: ParsedFile) -> str:
    """A short identifier-ish label for a dynamic expression."""
    if node is None:
        return "param"
    text = parsed.text(node).strip()
    if not text:
        return "param"
    # `post.id` -> `id`, `getId()` -> `getId`
    text = text.split("?")[0]
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    text = re.sub(r"\(.*\)", "", text)
    text = re.sub(r"[^A-Za-z0-9_]", "", text)
    return text or "param"


def _first_significant_child(node: Node | None) -> Node | None:
    if node is None:
        return None
    for child in node.named_children:
        if child.type != "comment":
            return child
    return None


# -- JSX ------------------------------------------------------------------

JSX_ELEMENT_TYPES = {"jsx_element", "jsx_self_closing_element"}


@dataclass
class JsxAttribute:
    name: str
    value_node: Node | None
    static_value: str | None
    raw: str
    node: Node

    @property
    def is_boolean_shorthand(self) -> bool:
        """``required`` with no ``=`` means the attribute is present and true."""
        return self.value_node is None


@dataclass
class JsxTag:
    """A JSX element with its attributes resolved."""

    name: str
    node: Node
    opening: Node
    attributes: dict[str, JsxAttribute] = field(default_factory=dict)
    parsed: ParsedFile | None = None

    def attr(self, name: str) -> JsxAttribute | None:
        return self.attributes.get(name)

    def attr_value(self, name: str) -> str | None:
        attribute = self.attributes.get(name)
        return attribute.static_value if attribute else None

    def has_attr(self, name: str) -> bool:
        return name in self.attributes

    @property
    def is_component(self) -> bool:
        """Capitalised or dotted tag names are components, not DOM elements."""
        return bool(self.name) and (self.name[0].isupper() or "." in self.name)

    def text_content(self) -> str:
        """Concatenated ``jsx_text`` of the element, whitespace-collapsed.

        When both sides of a conditional hold text, only one is ever on screen,
        so only the idle one is read: the else branch, or the first branch when
        the condition is negated.
        """
        if self.parsed is None:
            return ""
        chunks: list[str] = []
        stack = [self.node]
        while stack:
            current = stack.pop()
            if current.type == "jsx_text":
                chunks.append(self.parsed.text(current))
                continue
            children = list(current.children)
            if current.type == "ternary_expression":
                busy = _busy_branch(current, self.parsed)
                children = [child for child in children if child != busy]
            stack.extend(reversed(children))
        return re.sub(r"\s+", " ", " ".join(chunks)).strip()


def _busy_branch(ternary: Node, parsed: ParsedFile) -> Node | None:
    """The branch of a conditional that does not show while nothing is happening."""
    shown = ternary.child_by_field_name("consequence")
    otherwise = ternary.child_by_field_name("alternative")
    if shown is None or otherwise is None:
        return None
    for branch in (shown, otherwise):
        texts = (parsed.text(node).strip() for node in iter_nodes(branch, {"jsx_text"}))
        if not any(texts):
            return None
    condition = parsed.text(ternary.child_by_field_name("condition")).strip()
    return otherwise if condition.startswith("!") else shown


def jsx_tag_name(element: Node, parsed: ParsedFile) -> str:
    opening = (
        element
        if element.type == "jsx_self_closing_element"
        else element.child_by_field_name("open_tag")
    )
    if opening is None:
        return ""
    name_node = opening.child_by_field_name("name")
    return parsed.text(name_node)


def read_jsx_tag(element: Node, parsed: ParsedFile) -> JsxTag | None:
    """Build a :class:`JsxTag` from a ``jsx_element``/``jsx_self_closing_element``."""
    if element.type not in JSX_ELEMENT_TYPES:
        return None
    opening = (
        element
        if element.type == "jsx_self_closing_element"
        else element.child_by_field_name("open_tag")
    )
    if opening is None:
        return None
    name_node = opening.child_by_field_name("name")
    tag = JsxTag(
        name=parsed.text(name_node),
        node=element,
        opening=opening,
        parsed=parsed,
    )
    for child in opening.children:
        if child.type != "jsx_attribute":
            continue
        key_node = child.child(0)
        key = parsed.text(key_node)
        value_node = None
        for candidate in child.children[1:]:
            if candidate.type in {"string", "jsx_expression"}:
                value_node = candidate
                break
        tag.attributes[key] = JsxAttribute(
            name=key,
            value_node=value_node,
            static_value=static_string(value_node, parsed) if value_node else None,
            raw=parsed.text(child),
            node=child,
        )
    return tag


def jsx_label(tag: JsxTag, parsed: ParsedFile) -> str | None:
    """The visible label of an element, including conditional children.

    `<button>{busy ? "Saving..." : "Save"}</button>` reads as "Save": the
    alternative branch is the idle state, which is what a selector must match.
    """
    text = tag.text_content()
    if text:
        return text

    for child in tag.node.named_children:
        if child.type != "jsx_expression":
            continue
        inner = _first_significant_child(child)
        if inner is None:
            continue
        if inner.type == "ternary_expression":
            alternative = inner.child_by_field_name("alternative")
            label = static_string(alternative, parsed)
            if label:
                return label.strip()
        literal = static_string(inner, parsed)
        if literal:
            return literal.strip()
        # Fall back to any string literal inside the expression.
        for candidate in iter_nodes(inner, {"string", "template_string"}):
            label = static_string(candidate, parsed)
            if label and label.strip():
                return label.strip()
    return None


def iter_jsx_tags(node: Node, parsed: ParsedFile) -> Iterator[JsxTag]:
    for element in iter_nodes(node, JSX_ELEMENT_TYPES):
        tag = read_jsx_tag(element, parsed)
        if tag is not None:
            yield tag


# -- calls ----------------------------------------------------------------


@dataclass
class CallInfo:
    """A resolved ``call_expression``."""

    node: Node
    callee_text: str
    #: ``fetch`` -> ("", "fetch"); ``axios.post`` -> ("axios", "post").
    object_name: str
    method_name: str
    arguments: list[Node]

    @property
    def is_member_call(self) -> bool:
        return bool(self.object_name)


def read_call(node: Node, parsed: ParsedFile) -> CallInfo | None:
    if node.type != "call_expression":
        return None
    function_node = node.child_by_field_name("function")
    if function_node is None:
        return None
    # `await axios.get<T>(url)`: with type arguments present, the grammar puts
    # the `await` inside the callee, which would hide what is being called.
    if function_node.type == "await_expression" and function_node.named_children:
        function_node = function_node.named_children[0]
    callee_text = parsed.text(function_node)
    object_name = ""
    method_name = callee_text
    if function_node.type == "member_expression":
        obj = function_node.child_by_field_name("object")
        prop = function_node.child_by_field_name("property")
        object_name = parsed.text(obj)
        method_name = parsed.text(prop)
    arguments_node = node.child_by_field_name("arguments")
    arguments = (
        [c for c in arguments_node.named_children if c.type != "comment"]
        if arguments_node is not None
        else []
    )
    return CallInfo(
        node=node,
        callee_text=callee_text,
        object_name=object_name,
        method_name=method_name,
        arguments=arguments,
    )


def iter_calls(node: Node, parsed: ParsedFile) -> Iterator[CallInfo]:
    for candidate in iter_nodes(node, {"call_expression"}):
        call = read_call(candidate, parsed)
        if call is not None:
            yield call


# -- objects --------------------------------------------------------------


def object_properties(node: Node | None, parsed: ParsedFile) -> dict[str, Node]:
    """Map an ``object`` literal's keys to their value nodes.

    Shorthand properties (``{ email }``) map the name to the identifier node.
    """
    if node is None:
        return {}
    if node.type == "parenthesized_expression":
        node = _first_significant_child(node)
    if node is None or node.type != "object":
        return {}
    out: dict[str, Node] = {}
    for child in node.named_children:
        if child.type == "pair":
            key_node = child.child_by_field_name("key")
            value_node = child.child_by_field_name("value")
            key = static_string(key_node, parsed) or parsed.text(key_node)
            if key and value_node is not None:
                out[key.strip("\"'")] = value_node
        elif child.type == "shorthand_property_identifier":
            out[parsed.text(child)] = child
    return out


def object_keys(node: Node | None, parsed: ParsedFile) -> list[str]:
    """Key names of an object literal, including shorthand and spreads."""
    if node is None:
        return []
    if node.type == "parenthesized_expression":
        node = _first_significant_child(node)
    if node is None or node.type != "object":
        return []
    keys: list[str] = []
    for child in node.named_children:
        if child.type == "pair":
            key_node = child.child_by_field_name("key")
            key = static_string(key_node, parsed) or parsed.text(key_node)
            if key:
                keys.append(key.strip("\"'"))
        elif child.type == "shorthand_property_identifier":
            keys.append(parsed.text(child))
        elif child.type == "spread_element":
            inner = _first_significant_child(child)
            keys.append(f"...{parsed.text(inner)}" if inner is not None else "...")
    return keys


def array_elements(node: Node | None) -> list[Node]:
    if node is None or node.type != "array":
        return []
    return [c for c in node.named_children if c.type != "comment"]


def module_string_constants(parsed: ParsedFile) -> dict[str, str]:
    """Module-level ``const NAME = "literal"`` bindings.

    Used to resolve URL prefixes such as ``const BASE_URL = "/api"`` that would
    otherwise look like a dynamic segment.
    """
    constants: dict[str, str] = {}
    for declarator in iter_nodes(parsed.root, {"variable_declarator"}):
        name_node = declarator.child_by_field_name("name")
        value_node = declarator.child_by_field_name("value")
        if name_node is None or name_node.type != "identifier" or value_node is None:
            continue
        literal = static_string(value_node, parsed)
        if literal is not None and not literal.isdigit():
            constants.setdefault(parsed.text(name_node), literal)
    return constants


def parameter_names(function_node: Node | None, parsed: ParsedFile) -> list[str]:
    """Positional parameter names of a function, ignoring destructuring."""
    if function_node is None:
        return []
    parameters = function_node.child_by_field_name("parameters")
    if parameters is None:
        single = function_node.child_by_field_name("parameter")
        return [parsed.text(single)] if single is not None else []

    names: list[str] = []
    for parameter in parameters.named_children:
        target = parameter
        if parameter.type in {"required_parameter", "optional_parameter"}:
            target = parameter.child_by_field_name("pattern") or parameter
        if target.type == "identifier":
            names.append(parsed.text(target))
        else:
            names.append("")
    return names
