"""The dependency graph that connects UI to source to network.

This is what lets WebQA answer "which code produced this failed request?".
It realises the chain from the spec::

    <button onClick={handleDelete}>
        -> DeletePostButton.tsx
        -> handleDelete()
        -> deletePost()
        -> DELETE /api/posts/:id

To follow the ``handleDelete -> deletePost`` hop the graph needs a real
intra-project call graph, including imports across files. That is built here
from the already-parsed trees, so no file is read twice.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from functools import cache
from pathlib import Path

from tree_sitter import Node

from webqa.analyzer.context import AnalysisContext
from webqa.analyzer.models import (
    ApiCall,
    ApiEndpoint,
    Component,
    Confidence,
    DependencyEdge,
    DependencyGraph,
    DependencyNode,
    Form,
    InteractiveElement,
    Route,
)
from webqa.analyzer.tsparse import (
    JSX_ELEMENT_TYPES,
    ParsedFile,
    iter_nodes,
    read_jsx_tag,
)

JS_EXTENSIONS = (".tsx", ".ts", ".jsx", ".js", ".mjs", ".cjs")
INDEX_NAMES = tuple(f"index{extension}" for extension in JS_EXTENSIONS)

MAX_CALL_DEPTH = 6


class DependencyAnalyzer:
    scope = "dependencies"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context
        #: (file, function) -> set of callee identifiers
        self.calls_from: dict[tuple[str, str], set[str]] = defaultdict(set)
        #: file -> {local name -> (target file, original name)}
        self.imports: dict[str, dict[str, tuple[str, str]]] = {}
        #: file -> set of function names defined there
        self.definitions: dict[str, set[str]] = defaultdict(set)
        #: (child component, prop name) -> [(parent file, parent function)]
        self.prop_bindings: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        #: (file, local name) -> (defining file, name), for values pulled out
        #: of a project hook such as `const { signIn } = useAuth()`.
        self.hook_bindings: dict[tuple[str, str], tuple[str, str]] = {}
        self._pending_hooks: dict[str, dict[str, str]] = {}

    # -- public -----------------------------------------------------------

    def build(
        self,
        routes: list[Route],
        components: list[Component],
        forms: list[Form],
        elements: list[InteractiveElement],
        api_calls: list[ApiCall],
        endpoints: list[ApiEndpoint],
    ) -> DependencyGraph:
        try:
            self._build_call_graph()
        except Exception as exc:  # noqa: BLE001
            self.context.warn(self.scope, f"call graph construction failed: {exc}")

        graph = DependencyGraph()
        seen: set[str] = set()

        def add_node(node: DependencyNode) -> str:
            if node.id not in seen:
                seen.add(node.id)
                graph.nodes.append(node)
            return node.id

        def add_edge(
            source: str,
            target: str,
            relation: str,
            confidence: Confidence,
            evidence: str | None = None,
        ) -> None:
            if source not in seen or target not in seen:
                return
            graph.edges.append(
                DependencyEdge(
                    source_id=source,
                    target_id=target,
                    relation=relation,
                    confidence=confidence,
                    evidence=evidence,
                )
            )

        component_ids: dict[str, str] = {}
        for component in components:
            node_id = f"component:{component.name}"
            add_node(
                DependencyNode(
                    id=node_id, kind="component", label=component.name, source=component.source
                )
            )
            component_ids.setdefault(component.name, node_id)

        for route in routes:
            route_id = f"route:{route.path}"
            add_node(
                DependencyNode(id=route_id, kind="route", label=route.path, source=route.source)
            )
            if route.component and route.component in component_ids:
                add_edge(
                    route_id,
                    component_ids[route.component],
                    "routes_to",
                    Confidence.CONFIRMED,
                    f"route element renders <{route.component}>",
                )

        for component in components:
            source_id = component_ids[component.name]
            for rendered in component.renders:
                target = component_ids.get(rendered)
                if target:
                    add_edge(source_id, target, "renders", Confidence.CONFIRMED)

        form_ids: dict[str, str] = {}
        for form in forms:
            form_id = f"form:{form.id}"
            add_node(
                DependencyNode(
                    id=form_id,
                    kind="form",
                    label=form.component or Path(form.source.file).name,
                    source=form.source,
                )
            )
            form_ids[form.id] = form_id
            if form.component and form.component in component_ids:
                add_edge(
                    component_ids[form.component],
                    form_id,
                    "renders",
                    Confidence.CONFIRMED,
                )

        # Handlers get one node per (file, name) so identically-named handlers
        # in different components stay distinct.
        handler_ids: dict[tuple[str, str], str] = {}

        def handler_node(file: str, name: str, source) -> str:
            key = (file, name)
            if key not in handler_ids:
                node_id = f"handler:{file}:{name}"
                add_node(
                    DependencyNode(id=node_id, kind="handler", label=f"{name}()", source=source)
                )
                handler_ids[key] = node_id
            return handler_ids[key]

        for component in components:
            for handler in component.event_handlers:
                handler_node(component.source.file, handler, component.source)

        # A child's callback prop is really the parent's handler. Without this
        # hop, `<PostCard onDelete={handleDelete} />` breaks the chain from the
        # button in PostCard to the API call in Posts.
        by_name = {c.name: c for c in components}
        for component in components:
            prop_names = {prop.name for prop in component.props}
            for prop_name in prop_names:
                bindings = self.prop_bindings.get((component.name, prop_name), [])
                if not bindings:
                    continue
                child_id = handler_node(component.source.file, prop_name, component.source)
                for parent_file, parent_handler in bindings:
                    parent_component = by_name.get(_component_of(parent_file, components))
                    source = parent_component.source if parent_component else None
                    parent_id = handler_node(parent_file, parent_handler, source)
                    add_edge(
                        child_id,
                        parent_id,
                        "calls",
                        Confidence.CONFIRMED,
                        f"prop {prop_name}={{{parent_handler}}}",
                    )

        for element in elements:
            element_id = f"element:{element.source.file}:{element.source.line}:{element.kind}"
            add_node(
                DependencyNode(
                    id=element_id,
                    kind="element",
                    label=f'{element.kind} "{element.label or element.href or "?"}"',
                    source=element.source,
                )
            )
            if element.component and element.component in component_ids:
                add_edge(
                    component_ids[element.component],
                    element_id,
                    "renders",
                    Confidence.CONFIRMED,
                )
            if element.handler:
                target = handler_node(element.source.file, element.handler, element.source)
                add_edge(
                    element_id,
                    target,
                    "handles",
                    Confidence.CONFIRMED,
                    f"{element.kind} onClick={{{element.handler}}}",
                )
            if element.href and element.href.startswith("/"):
                route_id = f"route:{element.href}"
                if route_id in seen:
                    add_edge(element_id, route_id, "routes_to", Confidence.CONFIRMED)

        for form in forms:
            if not form.submit_handler:
                continue
            target = handler_node(form.source.file, form.submit_handler, form.source)
            add_edge(
                form_ids[form.id],
                target,
                "submits",
                Confidence.CONFIRMED,
                f"onSubmit={{{form.submit_handler}}}",
            )

        api_ids: dict[str, str] = {}
        for call in api_calls:
            node_id = f"api:{call.id}"
            add_node(
                DependencyNode(
                    id=node_id,
                    kind="api_call",
                    label=f"{call.method} {call.url_template}",
                    source=call.source,
                )
            )
            api_ids[call.id] = node_id
            # A call sitting directly inside a known handler is a direct edge.
            if call.enclosing_function:
                key = (call.source.file, call.enclosing_function)
                if key in handler_ids:
                    add_edge(
                        handler_ids[key],
                        node_id,
                        "calls",
                        Confidence.CONFIRMED,
                        "API call in handler body",
                    )

        endpoint_ids: dict[tuple[str, str], str] = {}
        for endpoint in endpoints:
            node_id = f"endpoint:{endpoint.method}:{endpoint.path}"
            add_node(
                DependencyNode(
                    id=node_id,
                    kind="endpoint",
                    label=f"{endpoint.method} {endpoint.path}",
                    source=endpoint.source,
                )
            )
            endpoint_ids[(endpoint.method, endpoint.path)] = node_id

        # component -> ... -> api call. A component that fetches inside an
        # effect calls an imported client function, so the link only exists
        # once the call graph is followed across files.
        for component in components:
            source_id = component_ids[component.name]
            for call, depth, path in self._reachable_api_calls(
                component.source.file, component.name, api_calls
            ):
                target = api_ids.get(call.id)
                if target is None or depth == 0:
                    continue
                add_edge(
                    source_id,
                    target,
                    "calls",
                    Confidence.CONFIRMED if depth <= 2 else Confidence.LIKELY,
                    " -> ".join(path),
                )

        # handler -> ... -> api call, following the call graph across files.
        for (file, name), handler_id in list(handler_ids.items()):
            for call, depth, path in self._reachable_api_calls(file, name, api_calls):
                target = api_ids.get(call.id)
                if target is None or depth == 0:
                    continue
                add_edge(
                    handler_id,
                    target,
                    "calls",
                    Confidence.CONFIRMED if depth <= 2 else Confidence.LIKELY,
                    " -> ".join(path),
                )

        # api call -> backend endpoint
        for call in api_calls:
            match = _match_endpoint(call, endpoints)
            if match is None:
                continue
            endpoint, confidence = match
            add_edge(
                api_ids[call.id],
                endpoint_ids[(endpoint.method, endpoint.path)],
                "serves",
                confidence,
                f"{call.method} {call.url_template} matches {endpoint.framework} route",
            )

        return graph

    # -- call graph -------------------------------------------------------

    def _build_call_graph(self) -> None:
        for parsed in self.context.index.parsed_js():
            self.imports[parsed.rel_path] = _read_imports(parsed, self.context.root)
            for name, body in _named_functions(parsed):
                self.definitions[parsed.rel_path].add(name)
                self.calls_from[(parsed.rel_path, name)] = _called_identifiers(body, parsed)
            for (child, prop), target in _read_prop_bindings(parsed).items():
                self.prop_bindings[(child, prop)].append(target)
            self._pending_hooks[parsed.rel_path] = _read_hook_destructuring(parsed)

        # Hook bindings need every file's imports and definitions resolved
        # first, so they are linked in a second pass.
        for file, bindings in self._pending_hooks.items():
            for local_name, hook_name in bindings.items():
                imported = self.imports.get(file, {}).get(hook_name)
                if imported is not None:
                    hook_file = imported[0]
                elif hook_name in self.definitions.get(file, ()):
                    hook_file = file
                else:
                    continue
                if local_name in self.definitions.get(hook_file, ()):
                    self.hook_bindings[(file, local_name)] = (hook_file, local_name)

    def _resolve(self, file: str, name: str) -> tuple[str, str] | None:
        """Resolve *name* used in *file* to the (file, name) that defines it."""
        if name in self.definitions.get(file, ()):
            return file, name
        hook_binding = self.hook_bindings.get((file, name))
        if hook_binding is not None:
            return hook_binding
        imported = self.imports.get(file, {}).get(name)
        if imported is not None:
            target_file, original = imported
            return target_file, original

        # `import * as api from "./client"` then `api.login()`: the callee is
        # recorded as the bare name `login`, which only the namespace's target
        # module defines.
        for target_file, original in self.imports.get(file, {}).values():
            if original == "*" and name in self.definitions.get(target_file, ()):
                return target_file, name
        return None

    def _reachable_api_calls(
        self, file: str, name: str, api_calls: list[ApiCall]
    ) -> list[tuple[ApiCall, int, list[str]]]:
        """Walk the call graph from a handler to every API call it reaches."""
        by_function: dict[tuple[str, str], list[ApiCall]] = defaultdict(list)
        for call in api_calls:
            if call.enclosing_function:
                by_function[(call.source.file, call.enclosing_function)].append(call)

        results: list[tuple[ApiCall, int, list[str]]] = []
        visited: set[tuple[str, str]] = set()
        queue: list[tuple[tuple[str, str], int, list[str]]] = [((file, name), 0, [f"{name}()"])]

        while queue:
            (current_file, current_name), depth, path = queue.pop(0)
            if (current_file, current_name) in visited or depth > MAX_CALL_DEPTH:
                continue
            visited.add((current_file, current_name))

            for call in by_function.get((current_file, current_name), []):
                results.append((call, depth + 1, path + [f"{call.method} {call.url_template}"]))

            for callee in self.calls_from.get((current_file, current_name), ()):  # noqa: SIM118
                resolved = self._resolve(current_file, callee)
                if resolved is None or resolved in visited:
                    continue
                queue.append((resolved, depth + 1, path + [f"{callee}()"]))
        return results


# -- helpers --------------------------------------------------------------


def _component_of(file: str, components) -> str:
    """The main component defined in a file, used to source a handler node."""
    for component in components:
        if component.source.file == file and component.is_default_export:
            return component.name
    for component in components:
        if component.source.file == file:
            return component.name
    return ""


_CALLBACK_PROP_RE = re.compile(r"^on[A-Z]")


def _read_prop_bindings(parsed: ParsedFile) -> dict[tuple[str, str], tuple[str, str]]:
    """Find ``<Child onThing={handler} />`` callback props.

    Only bare identifiers are followed: an inline arrow is handled by the
    ordinary call graph, and anything else cannot be resolved with confidence.
    """
    bindings: dict[tuple[str, str], tuple[str, str]] = {}
    for element in iter_nodes(parsed.root, JSX_ELEMENT_TYPES):
        tag = read_jsx_tag(element, parsed)
        if tag is None or not tag.is_component:
            continue
        child = tag.name.split(".")[0]
        for prop_name, attribute in tag.attributes.items():
            if not _CALLBACK_PROP_RE.match(prop_name) or attribute.value_node is None:
                continue
            if attribute.value_node.type != "jsx_expression":
                continue
            inner = [c for c in attribute.value_node.named_children if c.type != "comment"]
            if len(inner) != 1 or inner[0].type != "identifier":
                continue
            handler = parsed.text(inner[0])
            bindings[(child, prop_name)] = (parsed.rel_path, handler)
    return bindings


#: Wrappers whose first function argument is the real implementation.
_FUNCTION_WRAPPERS = {"useCallback", "useMemo", "memo", "forwardRef", "withRouter", "observer"}


def _unwrap_function(node: Node | None, depth: int = 0) -> Node | None:
    """Get the function inside `useCallback(fn, deps)` and friends."""
    if node is None or depth > 4:
        return None
    if node.type in {"arrow_function", "function_expression"}:
        return node
    if node.type == "call_expression":
        function_node = node.child_by_field_name("function")
        if function_node is None:
            return None
        callee = function_node.text.decode("utf-8", errors="replace")
        if callee.split(".")[-1] not in _FUNCTION_WRAPPERS:
            return None
        arguments = node.child_by_field_name("arguments")
        if arguments is None:
            return None
        for argument in arguments.named_children:
            found = _unwrap_function(argument, depth + 1)
            if found is not None:
                return found
    return None


_HOOK_CALL_RE = re.compile(r"^use[A-Z]")


def _read_hook_destructuring(parsed: ParsedFile) -> dict[str, str]:
    """Find `const { signIn, signOut } = useAuth()` bindings.

    React funnels shared behaviour through context hooks, so without this the
    call graph stops at the component consuming one. Returns a map of each
    destructured local name to the hook it came from.
    """
    bindings: dict[str, str] = {}
    for declarator in iter_nodes(parsed.root, {"variable_declarator"}):
        pattern = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if pattern is None or value is None or pattern.type != "object_pattern":
            continue

        call = value
        if call.type == "await_expression":
            call = _first_named(call) or call
        if call.type != "call_expression":
            continue
        function_node = call.child_by_field_name("function")
        if function_node is None or function_node.type != "identifier":
            continue
        hook_name = parsed.text(function_node)
        if not _HOOK_CALL_RE.match(hook_name):
            continue

        for item in pattern.named_children:
            if item.type == "shorthand_property_identifier_pattern":
                bindings[parsed.text(item)] = hook_name
            elif item.type == "pair_pattern":
                target = item.child_by_field_name("value")
                if target is not None and target.type == "identifier":
                    bindings[parsed.text(target)] = hook_name
    return bindings


def _first_named(node: Node) -> Node | None:
    for child in node.named_children:
        if child.type != "comment":
            return child
    return None


def _named_functions(parsed: ParsedFile) -> list[tuple[str, Node]]:
    """Every named function in a file, as ``(name, body_node)``."""
    found: list[tuple[str, Node]] = []
    wanted = {"function_declaration", "variable_declarator", "method_definition"}
    for node in iter_nodes(parsed.root, wanted):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            continue
        name = parsed.text(name_node)
        if not name or not name.isidentifier():
            continue
        if node.type == "variable_declarator":
            function_node = _unwrap_function(node.child_by_field_name("value"))
            if function_node is None:
                continue
            body = function_node.child_by_field_name("body") or function_node
        else:
            body = node.child_by_field_name("body")
        if body is not None:
            found.append((name, body))
    return found


def _called_identifiers(body: Node, parsed: ParsedFile) -> set[str]:
    """Names of functions invoked inside a body."""
    names: set[str] = set()
    for call in iter_nodes(body, {"call_expression"}):
        function_node = call.child_by_field_name("function")
        if function_node is None:
            continue
        if function_node.type == "identifier":
            names.add(parsed.text(function_node))
        elif function_node.type == "member_expression":
            obj = function_node.child_by_field_name("object")
            prop = function_node.child_by_field_name("property")
            if obj is not None and obj.type == "identifier":
                names.add(parsed.text(obj))
            if prop is not None:
                names.add(parsed.text(prop))
    return names


_IMPORT_NAME_RE = re.compile(r"^[A-Za-z_$][\w$]*$")


def _read_imports(parsed: ParsedFile, root: Path) -> dict[str, tuple[str, str]]:
    """Map locally-bound import names to ``(resolved file, original name)``."""
    result: dict[str, tuple[str, str]] = {}
    for node in iter_nodes(parsed.root, {"import_statement"}):
        source_node = node.child_by_field_name("source")
        if source_node is None:
            continue
        module = parsed.text(source_node).strip("\"'`")
        target = _resolve_module(module, parsed.rel_path, root)
        if target is None:
            continue
        for clause in node.named_children:
            if clause.type != "import_clause":
                continue
            for child in clause.named_children:
                if child.type == "identifier":
                    result[parsed.text(child)] = (target, "default")
                elif child.type == "named_imports":
                    for specifier in child.named_children:
                        if specifier.type != "import_specifier":
                            continue
                        name_node = specifier.child_by_field_name("name")
                        alias_node = specifier.child_by_field_name("alias")
                        if name_node is None:
                            continue
                        original = parsed.text(name_node)
                        local = parsed.text(alias_node) if alias_node is not None else original
                        if _IMPORT_NAME_RE.match(local):
                            result[local] = (target, original)
                elif child.type == "namespace_import":
                    for sub in child.named_children:
                        if sub.type == "identifier":
                            result[parsed.text(sub)] = (target, "*")
    return result


def _resolve_module(module: str, importer_rel: str, root: Path) -> str | None:
    """Resolve an import specifier to a project-relative file path.

    Relative specifiers are resolved against the importing file. Aliased ones
    are resolved through the project's own configuration -- ``tsconfig.json``
    or ``jsconfig.json`` ``compilerOptions.paths``, plus SvelteKit's built-in
    ``$lib`` -- because ``import { login } from '$lib/api'`` is the ordinary
    way to write that import, and a graph that stops at it loses the chain
    from the button to the endpoint.

    Bare package specifiers (``react``) and aliases the project does not
    declare still return ``None``: the graph only follows edges it can prove.
    """
    if not module.startswith("."):
        aliased = _resolve_alias(module, root)
        return None if aliased is None else _first_existing(aliased, root)

    importer_dir = (root / importer_rel).parent
    return _first_existing((importer_dir / module).resolve(), root)


def _first_existing(base: Path, root: Path) -> str | None:
    """The first real file *base* could name, trying extensions and index files."""
    candidates: list[Path] = [base]
    candidates += [base.with_suffix(extension) for extension in JS_EXTENSIONS]
    candidates += [base / name for name in INDEX_NAMES]
    if base.suffix:
        # `./api.js` in a TS project often resolves to `./api.ts`.
        stem = base.with_suffix("")
        candidates += [stem.with_suffix(extension) for extension in JS_EXTENSIONS]

    for candidate in candidates:
        if candidate.is_file():
            try:
                return candidate.relative_to(root).as_posix()
            except ValueError:
                return candidate.as_posix()
    return None


def _resolve_alias(module: str, root: Path) -> Path | None:
    """Map an aliased specifier onto a filesystem path, or ``None``."""
    for prefix, target in _alias_map(root).items():
        if module == prefix:
            return target
        if prefix.endswith("/") and module.startswith(prefix):
            return target / module[len(prefix) :]
    return None


@cache
def _alias_map(root: Path) -> dict[str, Path]:
    """Path aliases this project declares, plus the ones its framework builds in.

    Read from configuration rather than assumed: ``@/`` means ``src/`` in most
    Vite starters and something else in others, so inventing a mapping would
    attach a call to a file that never imported it.
    """
    aliases: dict[str, Path] = {}

    # SvelteKit defines $lib itself, so it is a fact about the framework
    # rather than a choice recorded in the project's configuration.
    if (root / "src" / "lib").is_dir():
        aliases["$lib/"] = root / "src" / "lib"
        aliases["$lib"] = root / "src" / "lib"

    for name in ("tsconfig.json", "jsconfig.json"):
        config = _read_jsonc(root / name)
        if not config:
            continue
        options = config.get("compilerOptions") or {}
        base_url = root / str(options.get("baseUrl") or ".")
        paths = options.get("paths") or {}
        if not isinstance(paths, dict):
            continue
        for pattern, targets in paths.items():
            if not isinstance(targets, list) or not targets:
                continue
            target = str(targets[0])
            key = pattern[:-1] if pattern.endswith("*") else pattern
            value = target[:-1] if target.endswith("*") else target
            aliases.setdefault(key, (base_url / value).resolve())
    return aliases


def _read_jsonc(path: Path) -> dict | None:
    """Read a tsconfig, tolerating the comments and trailing commas it allows."""
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    text = re.sub(r"(?m)^\s*//.*$", "", text)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _match_endpoint(
    call: ApiCall, endpoints: list[ApiEndpoint]
) -> tuple[ApiEndpoint, Confidence] | None:
    """Pair a client call with the backend endpoint that serves it."""
    if call.url_confidence is Confidence.UNKNOWN:
        return None
    call_path = _path_only(call.url_template)
    if not call_path:
        return None

    exact: list[ApiEndpoint] = []
    loose: list[ApiEndpoint] = []
    for endpoint in endpoints:
        if not _paths_match(call_path, endpoint.path):
            continue
        if endpoint.method == call.method or endpoint.method == "ANY":
            exact.append(endpoint)
        else:
            loose.append(endpoint)

    if exact:
        best = exact[0]
        confidence = (
            Confidence.CONFIRMED if best.method == call.method else Confidence.LIKELY
        )
        return best, confidence
    if loose:
        # Path matches but no method does: a real contract mismatch worth
        # surfacing, recorded as POSSIBLE rather than dropped.
        return loose[0], Confidence.POSSIBLE
    return None


def _path_only(url: str) -> str:
    if url.startswith(("http://", "https://")):
        from urllib.parse import urlsplit

        return urlsplit(url).path or "/"
    return url.split("?", 1)[0].split("#", 1)[0]


def _paths_match(client_path: str, server_path: str) -> bool:
    """Compare paths treating any ``:param`` segment as a wildcard."""
    client_parts = [p for p in client_path.strip("/").split("/") if p]
    server_parts = [p for p in server_path.strip("/").split("/") if p]

    if client_parts == server_parts:
        return True
    if len(client_parts) != len(server_parts):
        # The backend may be mounted under a prefix the client also sends.
        if len(client_parts) > len(server_parts):
            client_parts = client_parts[len(client_parts) - len(server_parts) :]
        else:
            return False
    for client_part, server_part in zip(client_parts, server_parts, strict=False):
        if client_part.startswith(":") or server_part.startswith(":"):
            continue
        if client_part != server_part:
            return False
    return True
