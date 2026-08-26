"""Client-side route discovery.

Four declaration styles, across the frameworks WebQA understands:

* JSX: ``<Route path="/login" element={<Login />} />`` including nesting,
  ``index`` routes and layout routes.
* Object: ``createBrowserRouter([{ path: "/login", element: <Login /> }])``
  and ``useRoutes([...])``.
* Vue Router: ``createRouter({ history, routes: [{ path, component }] })``,
  including ``children`` and ``meta: { requiresAuth: true }``.
* File-based: Next.js ``pages/`` and ``app/``, Nuxt ``pages/``, and
  SvelteKit ``src/routes/`` with its ``+page`` convention.

Protected routes are recognised when the rendered element is wrapped in a
guard component, when the route is nested under such a wrapper, or when route
``meta`` declares that authentication is required.

File-based routing is gated on a framework that actually routes by filename
being present. A React Router SPA also keeps components in ``src/pages/``, and
treating those filenames as URLs would invent routes the app does not serve.
"""

from __future__ import annotations

import re
from pathlib import Path

from tree_sitter import Node

from webqa.analyzer.context import AnalysisContext
from webqa.analyzer.models import Confidence, Route, RouteParam
from webqa.analyzer.tsparse import (
    JSX_ELEMENT_TYPES,
    ParsedFile,
    array_elements,
    iter_calls,
    iter_jsx_tags,
    iter_nodes,
    object_properties,
    read_jsx_tag,
    static_string,
)

ROUTE_TAG_NAMES = {"Route"}
ROUTER_FACTORY_CALLS = {
    "createBrowserRouter",
    "createHashRouter",
    "createMemoryRouter",
    "createRoutesFromElements",
    "useRoutes",
}
#: Vue Router takes an options object whose ``routes`` property holds the array.
ROUTER_OPTIONS_CALLS = {"createRouter"}

#: Route ``meta`` keys that declare the route needs a signed-in user.
META_AUTH_KEYS = {
    "requiresauth",
    "requireauth",
    "requiresAuthentication".lower(),
    "auth",
    "authrequired",
    "protected",
    "requireslogin",
    "requireslogin".lower(),
}

#: Components whose presence around a route element implies authentication.
PROTECTION_RE = re.compile(
    r"(?:^|[A-Z])(?:Protected|Private|Require|Requires|Auth|Authenticated|Guard|Guarded|"
    r"RequireAuth|RequireRole|AdminOnly|WithAuth|Restricted)",
)

_PARAM_RE = re.compile(r":([A-Za-z0-9_]+)\??")
_SPLAT_RE = re.compile(r"\*")


class RouteAnalyzer:
    """Extensible route analyzer. Add a ``_collect_*`` method for a new router."""

    scope = "routes"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context
        self.routes: list[Route] = []

    def analyze(self) -> list[Route]:
        for parsed in self.context.index.parsed_js():
            try:
                self._collect_jsx_routes(parsed)
                self._collect_object_routes(parsed)
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the scan
                self.context.warn(
                    self.scope, f"route extraction failed: {exc}", parsed.rel_path
                )
        self._collect_file_based_routes()
        return self._dedupe(self.routes)

    # -- JSX <Route> -------------------------------------------------------

    def _collect_jsx_routes(self, parsed: ParsedFile) -> None:
        route_nodes: dict[int, Node] = {}
        for tag in iter_jsx_tags(parsed.root, parsed):
            base_name = tag.name.rsplit(".", 1)[-1]
            if base_name in ROUTE_TAG_NAMES:
                route_nodes[tag.node.id] = tag.node

        for node in route_nodes.values():
            tag = read_jsx_tag(node, parsed)
            if tag is None:
                continue
            parent_node = _nearest_ancestor(node, route_nodes)
            parent_path = (
                self._resolve_jsx_path(parent_node, parsed, route_nodes)
                if parent_node is not None
                else None
            )
            raw_path = tag.attr_value("path")
            is_index = tag.has_attr("index")

            if raw_path is None and not is_index:
                # A pathless <Route> is a layout wrapper; it contributes only
                # protection context to its children.
                continue

            path = _join_paths(parent_path, raw_path if raw_path is not None else "")
            component, protection = self._read_element_attr(tag, parsed)
            inherited_protection = self._inherited_protection(node, parsed, route_nodes)
            protection = protection or inherited_protection

            has_children = any(
                _nearest_ancestor(child, route_nodes) is node
                for child in route_nodes.values()
                if child is not node
            )

            self.routes.append(
                Route(
                    path=path,
                    component=component,
                    source=parsed.ref(node, symbol=component),
                    params=_extract_params(path),
                    is_index=is_index,
                    is_layout=has_children and raw_path is not None and component is None,
                    is_protected=protection is not None,
                    protection_evidence=protection,
                    parent_path=parent_path,
                    lazy=self._is_lazy(component, parsed),
                    declaration="jsx-route",
                    confidence=Confidence.CONFIRMED,
                )
            )

    def _resolve_jsx_path(
        self, node: Node, parsed: ParsedFile, route_nodes: dict[int, Node]
    ) -> str | None:
        """Compute a route node's full path by walking its Route ancestors."""
        segments: list[str] = []
        current: Node | None = node
        guard = 0
        while current is not None and guard < 32:
            guard += 1
            tag = read_jsx_tag(current, parsed)
            if tag is not None:
                value = tag.attr_value("path")
                if value:
                    segments.append(value)
            current = _nearest_ancestor(current, route_nodes)
        if not segments:
            return None
        path = ""
        for segment in reversed(segments):
            path = _join_paths(path or None, segment)
        return path

    def _inherited_protection(
        self, node: Node, parsed: ParsedFile, route_nodes: dict[int, Node]
    ) -> str | None:
        """Protection declared on an ancestor layout route applies to children."""
        current = _nearest_ancestor(node, route_nodes)
        guard = 0
        while current is not None and guard < 32:
            guard += 1
            tag = read_jsx_tag(current, parsed)
            if tag is not None:
                _, protection = self._read_element_attr(tag, parsed)
                if protection:
                    return protection
            current = _nearest_ancestor(current, route_nodes)
        return None

    def _read_element_attr(self, tag, parsed: ParsedFile) -> tuple[str | None, str | None]:
        """Return ``(component_name, protection_evidence)`` for a Route tag."""
        protection: str | None = None
        component: str | None = None

        for attr_name in ("element", "Component", "component"):
            attribute = tag.attr(attr_name)
            if attribute is None or attribute.value_node is None:
                continue
            value_node = attribute.value_node
            names = _component_names_in(value_node, parsed)
            for name in names:
                if PROTECTION_RE.search(name):
                    protection = f"route element wrapped in <{name}>"
                elif component is None:
                    component = name
            if component is None and names:
                component = names[-1]
            break

        for guard_attr in ("requireAuth", "protected", "private"):
            if tag.has_attr(guard_attr):
                protection = protection or f"<Route {guard_attr}> attribute"

        # `loader` referencing an auth check is a weaker signal; record it.
        loader = tag.attr("loader")
        if loader is not None and loader.raw and "auth" in loader.raw.lower():
            protection = protection or "route loader references auth"

        return component, protection

    def _is_lazy(self, component: str | None, parsed: ParsedFile) -> bool:
        if not component:
            return False
        return bool(
            re.search(
                rf"(?:const|let|var)\s+{re.escape(component)}\s*=\s*(?:React\.)?lazy\s*\(",
                parsed.source.decode("utf-8", errors="replace"),
            )
        )

    # -- createBrowserRouter([...]) ---------------------------------------

    def _collect_object_routes(self, parsed: ParsedFile) -> None:
        for call in iter_calls(parsed.root, parsed):
            if not call.arguments:
                continue
            first = call.arguments[0]

            if call.method_name in ROUTER_FACTORY_CALLS and first.type == "array":
                array = first
            elif call.method_name in ROUTER_OPTIONS_CALLS and first.type == "object":
                # Vue Router: createRouter({ history: ..., routes: [...] })
                array = _routes_array(object_properties(first, parsed).get("routes"), parsed)
                if array is None:
                    continue
            else:
                continue

            for element in array_elements(array):
                self._walk_route_object(element, parsed, parent_path=None, inherited=None)

    def _walk_route_object(
        self,
        node: Node,
        parsed: ParsedFile,
        parent_path: str | None,
        inherited: str | None,
        depth: int = 0,
    ) -> None:
        if depth > 16 or node.type != "object":
            return
        properties = object_properties(node, parsed)

        raw_path = static_string(properties.get("path"), parsed)
        is_index = "index" in properties
        component: str | None = None
        protection: str | None = inherited

        for key in ("element", "Component", "component"):
            value = properties.get(key)
            if value is None:
                continue
            names = _component_names_in(value, parsed)
            for name in names:
                if PROTECTION_RE.search(name):
                    protection = protection or f"route element wrapped in <{name}>"
                elif component is None:
                    component = name
            if component is None and names:
                component = names[-1]
            if component is None:
                component = _lazy_component_name(value, parsed)
            break

        if protection is None:
            protection = _meta_protection(properties.get("meta"), parsed)

        path = _join_paths(parent_path, raw_path or "")
        children = properties.get("children")
        has_children = children is not None and children.type == "array"
        lazy = "lazy" in properties or _is_lazy_import(properties, parsed)

        if raw_path is not None or is_index:
            self.routes.append(
                Route(
                    path=path,
                    component=component,
                    source=parsed.ref(node, symbol=component),
                    params=_extract_params(path),
                    is_index=is_index,
                    is_layout=has_children and component is None,
                    is_protected=protection is not None,
                    protection_evidence=protection,
                    parent_path=parent_path,
                    lazy=lazy,
                    declaration="router-object",
                    confidence=Confidence.CONFIRMED,
                )
            )

        if has_children:
            next_parent = path if (raw_path is not None) else parent_path
            for child in array_elements(children):
                self._walk_route_object(child, parsed, next_parent, protection, depth + 1)

    # -- file-based routing ------------------------------------------------

    def _collect_file_based_routes(self) -> None:
        """Next.js ``pages/`` and ``app/`` conventions.

        Gated on a meta-framework actually being present. A React Router SPA
        also keeps components in ``src/pages/``, and treating those filenames
        as URLs invents routes the application does not serve.
        """
        frameworks = self._file_routing_frameworks()
        if not frameworks:
            return
        root = self.context.root
        bases: list[tuple[Path, str]] = []
        if frameworks & {"SvelteKit"}:
            bases += [(root / "src" / "routes", "sveltekit"), (root / "routes", "sveltekit")]
        if frameworks & {"Nuxt"}:
            bases += [(root / "pages", "nuxt"), (root / "src" / "pages", "nuxt")]
        if frameworks & {"Next.js", "Remix", "Gatsby"}:
            bases += [
                (root / "pages", "pages"),
                (root / "app", "app"),
                (root / "src" / "pages", "pages"),
                (root / "src" / "app", "app"),
            ]

        suffixes = {
            "sveltekit": {".svelte"},
            "nuxt": {".vue"},
            "pages": {".tsx", ".jsx", ".ts", ".js"},
            "app": {".tsx", ".jsx", ".ts", ".js"},
        }
        for base, style in bases:
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file() or path.suffix.lower() not in suffixes[style]:
                    continue
                route_path = _file_route_path(path, base, style)
                if route_path is None:
                    continue
                self.routes.append(
                    Route(
                        path=route_path,
                        component=_file_component_name(path, style),
                        source=_ref_for(path, self.context),
                        params=_extract_params(route_path),
                        is_layout=path.stem.startswith("+layout"),
                        declaration="file-based",
                        confidence=Confidence.LIKELY,
                    )
                )

    def _file_routing_frameworks(self) -> set[str]:
        """Which filename-routing frameworks this project actually uses.

        Returned as a set rather than a boolean because the conventions differ:
        SvelteKit routes ``src/routes/**/+page.svelte``, Nuxt routes
        ``pages/**/*.vue``, and Next.js routes both ``pages/`` and ``app/``.
        Applying the wrong one to the right directory invents routes.
        """
        frameworks = self.context.shared.get("frameworks") or []
        names = {getattr(f, "name", "") for f in frameworks}
        return names & {"Next.js", "Nuxt", "Remix", "Gatsby", "SvelteKit"}

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _route_score(route: Route) -> int:
        """Rank competing declarations of the same path.

        An index route wins over the layout it renders inside, because the
        index route names the component a user actually sees at that URL.
        """
        score = 0
        if route.component is not None:
            score += 2
        if route.is_index:
            score += 3
        if route.is_layout:
            score -= 2
        if route.is_protected:
            score += 1
        return score

    @classmethod
    def _dedupe(cls, routes: list[Route]) -> list[Route]:
        """Collapse duplicate paths, keeping the most informative entry."""
        best: dict[str, Route] = {}
        for route in routes:
            key = route.path or "/"
            existing = best.get(key)
            if existing is None:
                best[key] = route
                continue
            # Protection is a property of the URL, so it survives either way.
            protected = route.is_protected or existing.is_protected
            evidence = route.protection_evidence or existing.protection_evidence
            winner = route if cls._route_score(route) > cls._route_score(existing) else existing
            winner.is_protected = protected
            winner.protection_evidence = evidence
            best[key] = winner
        return sorted(best.values(), key=lambda r: (r.path.count("/"), r.path))


def _ref_for(path: Path, context: AnalysisContext):
    from webqa.analyzer.models import SourceRef

    return SourceRef(file=context.rel(path), line=1)


def _nearest_ancestor(node: Node, candidates: dict[int, Node]) -> Node | None:
    current = node.parent
    while current is not None:
        if current.id in candidates and current is not node:
            return current
        current = current.parent
    return None


def _component_names_in(node: Node, parsed: ParsedFile) -> list[str]:
    """Component tag names inside a route ``element`` value, outermost first."""
    names: list[str] = []
    for candidate in iter_nodes(node, JSX_ELEMENT_TYPES | {"identifier"}):
        if candidate.type in JSX_ELEMENT_TYPES:
            tag = read_jsx_tag(candidate, parsed)
            if tag is not None and tag.is_component:
                names.append(tag.name)
        elif candidate.type == "identifier" and not names:
            text = parsed.text(candidate)
            if text and text[0].isupper():
                names.append(text)
    seen: set[str] = set()
    ordered: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def _join_paths(parent: str | None, child: str) -> str:
    child = child.strip()
    if child.startswith("/"):
        return _normalise(child)
    if not parent:
        return _normalise("/" + child if child else "/")
    return _normalise(parent.rstrip("/") + "/" + child if child else parent)


def _normalise(path: str) -> str:
    if not path:
        return "/"
    path = re.sub(r"/{2,}", "/", path)
    if len(path) > 1:
        path = path.rstrip("/")
    return path or "/"


_DYNAMIC_IMPORT_RE = re.compile(r"""import\s*\(\s*['"]([^'"]+)['"]""")


def _lazy_component_name(value: Node | None, parsed: ParsedFile) -> str | None:
    """The component behind ``() => import('../views/Dashboard.vue')``.

    Vue and Nuxt route almost everything through a dynamic import, so without
    this the majority of a Vue app's routes would name no component at all.
    The module's file stem is the component's name in both frameworks, so this
    reads a fact off the path rather than inferring one.
    """
    if value is None:
        return None
    match = _DYNAMIC_IMPORT_RE.search(parsed.text(value))
    if match is None:
        return None
    stem = match.group(1).rsplit("/", 1)[-1]
    for suffix in (".vue", ".svelte", ".tsx", ".jsx", ".ts", ".js"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem or None


def _is_lazy_import(properties: dict[str, Node], parsed: ParsedFile) -> bool:
    for key in ("component", "Component", "element"):
        value = properties.get(key)
        if value is not None and _DYNAMIC_IMPORT_RE.search(parsed.text(value)):
            return True
    return False


def _routes_array(node: Node | None, parsed: ParsedFile) -> Node | None:
    """The array behind a router's ``routes`` option.

    Almost every Vue application writes ``const routes = [...]`` and then
    ``createRouter({ history, routes })``, so the property is usually a
    reference rather than the array itself and has to be followed back to its
    declaration in the same file.
    """
    if node is None:
        return None
    if node.type == "array":
        return node
    if node.type not in {"identifier", "shorthand_property_identifier"}:
        return None

    name = parsed.text(node)
    for declarator in iter_nodes(parsed.root, {"variable_declarator"}):
        name_node = declarator.child_by_field_name("name")
        value_node = declarator.child_by_field_name("value")
        if name_node is None or value_node is None:
            continue
        if parsed.text(name_node) != name:
            continue
        if value_node.type == "array":
            return value_node
        # `const routes: RouteRecordRaw[] = [...]` wraps the array in a
        # type annotation node in some grammar versions.
        for child in value_node.named_children:
            if child.type == "array":
                return child
    return None


def _meta_protection(meta: Node | None, parsed: ParsedFile) -> str | None:
    """Read ``meta: { requiresAuth: true }`` as a protection declaration.

    Only a literal ``true`` counts. ``requiresAuth: someFlag`` is a value this
    analyzer cannot evaluate, and guessing it either way would put a wrong
    claim into the plan.
    """
    if meta is None or meta.type != "object":
        return None
    for key, value in object_properties(meta, parsed).items():
        if key.lower().replace("_", "") not in META_AUTH_KEYS:
            continue
        if value is not None and parsed.text(value).strip() == "true":
            return f"route meta declares {key}: true"
    return None


def _extract_params(path: str) -> list[RouteParam]:
    params = [RouteParam(name=m.group(1), kind="dynamic") for m in _PARAM_RE.finditer(path)]
    if _SPLAT_RE.search(path):
        params.append(RouteParam(name="*", kind="splat"))
    return params


def _file_component_name(path: Path, style: str) -> str:
    """SvelteKit names every route file ``+page``; the directory identifies it."""
    if style == "sveltekit":
        from webqa.analyzer.templates import component_name

        return component_name(str(path))
    return path.stem


def _file_route_path(path: Path, base: Path, style: str) -> str | None:
    """Map a file path to the URL it serves, per that framework's convention."""
    rel = path.relative_to(base)
    parts = list(rel.parts)
    stem = Path(parts[-1]).stem

    if style == "sveltekit":
        # Only `+page.svelte` and `+layout.svelte` are addressable; `+server`,
        # `+page.ts` loaders and plain components in the tree are not.
        if not (stem.startswith("+page") or stem.startswith("+layout")):
            return None
        parts = parts[:-1]
        segments: list[str] = []
        for part in parts:
            if part.startswith("(") and part.endswith(")"):
                continue  # SvelteKit group, contributes no URL segment
            if part.startswith("[...") and part.endswith("]"):
                segments.append("*")
            elif part.startswith("[[") and part.endswith("]]"):
                segments.append(":" + part[2:-2].split("=")[0] + "?")
            elif part.startswith("[") and part.endswith("]"):
                # `[id=integer]` is a param with a matcher; the matcher is not
                # part of the URL.
                segments.append(":" + part[1:-1].split("=")[0])
            else:
                segments.append(part)
        return _normalise("/" + "/".join(segments))

    if style == "nuxt":
        if stem.startswith("_"):
            return None
        parts = parts[:-1] + ([] if stem == "index" else [stem])
        segments = []
        for part in parts:
            if part.startswith("[...") and part.endswith("]"):
                segments.append("*")
            elif part.startswith("[") and part.endswith("]"):
                segments.append(":" + part[1:-1])
            elif part.startswith("_"):
                segments.append(":" + part[1:])  # Nuxt 2 dynamic segment
            else:
                segments.append(part)
        return _normalise("/" + "/".join(segments))

    if style == "app":
        if stem not in {"page", "route"}:
            return None
        parts = parts[:-1]
    else:
        if stem.startswith("_") or parts[0] in {"api"} and style == "pages":
            if parts[0] == "api":
                return None
            return None
        parts = parts[:-1] + ([] if stem == "index" else [stem])

    segments: list[str] = []
    for part in parts:
        if part.startswith("(") and part.endswith(")"):
            continue  # route group, contributes no URL segment
        if part.startswith("[[...") and part.endswith("]]"):
            segments.append("*")
        elif part.startswith("[...") and part.endswith("]"):
            segments.append("*")
        elif part.startswith("[") and part.endswith("]"):
            segments.append(":" + part[1:-1])
        else:
            segments.append(part)
    return _normalise("/" + "/".join(segments))
