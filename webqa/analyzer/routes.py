"""Client-side route discovery.

Two declaration styles are supported for React Router, plus file-based routing
for Next.js:

* JSX: ``<Route path="/login" element={<Login />} />`` including nesting,
  ``index`` routes and layout routes.
* Object: ``createBrowserRouter([{ path: "/login", element: <Login /> }])``
  and ``useRoutes([...])``.

Protected routes are recognised when the rendered element is wrapped in a
guard component, or when the route is nested under such a wrapper.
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
            if call.method_name not in ROUTER_FACTORY_CALLS:
                continue
            if not call.arguments:
                continue
            first = call.arguments[0]
            if first.type != "array":
                continue
            for element in array_elements(first):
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
            break

        path = _join_paths(parent_path, raw_path or "")
        children = properties.get("children")
        has_children = children is not None and children.type == "array"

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
                    lazy="lazy" in properties,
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
        if not self._uses_file_based_routing():
            return
        root = self.context.root
        bases = (
            (root / "pages", "pages"),
            (root / "app", "app"),
            (root / "src" / "pages", "pages"),
            (root / "src" / "app", "app"),
        )
        for base, style in bases:
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file() or path.suffix.lower() not in {".tsx", ".jsx", ".ts", ".js"}:
                    continue
                route_path = _file_route_path(path, base, style)
                if route_path is None:
                    continue
                self.routes.append(
                    Route(
                        path=route_path,
                        component=path.stem,
                        source=_ref_for(path, self.context),
                        params=_extract_params(route_path),
                        declaration="file-based",
                        confidence=Confidence.LIKELY,
                    )
                )

    def _uses_file_based_routing(self) -> bool:
        """True only when a framework that routes by filename is in use."""
        frameworks = self.context.shared.get("frameworks") or []
        names = {getattr(f, "name", "") for f in frameworks}
        return bool(names & {"Next.js", "Nuxt", "Remix", "Gatsby", "SvelteKit"})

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


def _extract_params(path: str) -> list[RouteParam]:
    params = [RouteParam(name=m.group(1), kind="dynamic") for m in _PARAM_RE.finditer(path)]
    if _SPLAT_RE.search(path):
        params.append(RouteParam(name="*", kind="splat"))
    return params


def _file_route_path(path: Path, base: Path, style: str) -> str | None:
    """Map a Next.js file path to its URL path."""
    rel = path.relative_to(base)
    parts = list(rel.parts)
    stem = Path(parts[-1]).stem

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
