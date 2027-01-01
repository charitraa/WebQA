"""Scan orchestration.

``ProjectScanner`` walks the project once, runs each analyzer over the shared
parse results, correlates them, and returns a :class:`ProjectAnalysis`. Every
number it reports comes from the analyzers -- nothing here is hard-coded.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from webqa.analyzer.api import ApiAnalyzer
from webqa.analyzer.auth import AuthAnalyzer
from webqa.analyzer.backend import BackendAnalyzer
from webqa.analyzer.components import ComponentAnalyzer
from webqa.analyzer.context import AnalysisContext, walk_source_files
from webqa.analyzer.dependencies import DependencyAnalyzer
from webqa.analyzer.elements import ElementAnalyzer
from webqa.analyzer.forms import FormAnalyzer
from webqa.analyzer.framework import detect_frameworks
from webqa.analyzer.models import ProjectAnalysis
from webqa.analyzer.routes import RouteAnalyzer
from webqa.analyzer.templates import SFCAnalyzer
from webqa.analyzer.workflows import WorkflowAnalyzer
from webqa.config.models import WebQAConfig
from webqa.util import git
from webqa.util.logging import get_logger

log = get_logger("scanner")

ProgressCallback = Callable[[str], None]


_HASH_ROUTER = re.compile(
    r"\b(createWebHashHistory|createHashRouter|createHashHistory)\s*\(|<HashRouter\b"
    r"|\buseHash\s*:\s*true|\bmode\s*:\s*['\"]hash['\"]|\bwithHashLocation\s*\("
)


class ProjectScanner:
    """Runs the full source analysis for a project."""

    def __init__(self, config: WebQAConfig, on_progress: ProgressCallback | None = None) -> None:
        self.config = config
        self.root = config.project_root
        self.on_progress = on_progress or (lambda _message: None)

    def scan(self) -> ProjectAnalysis:
        started = time.monotonic()

        self.on_progress("Walking project files")
        index = walk_source_files(self.root, self.config.scan)
        context = AnalysisContext(
            root=self.root, index=index, scan_config=self.config.scan
        )

        self.on_progress("Detecting frameworks")
        frameworks, framework_warnings = detect_frameworks(self.root)
        context.warnings.extend(framework_warnings)
        # Analyzers consult this to decide framework-specific behaviour, such
        # as whether filenames under `pages/` are routes.
        context.shared["frameworks"] = frameworks

        self.on_progress("Parsing source files")
        # Force the parse pass up front so parse errors are counted before the
        # analyzers run and progress reporting reflects real work.
        parsed_count = sum(1 for _ in index.parsed_js())
        log.debug("parsed %d JS/TS files", parsed_count)

        self.on_progress("Discovering routes")
        routes = RouteAnalyzer(context).analyze()

        self.on_progress("Discovering components")
        components = ComponentAnalyzer(context).analyze()

        self.on_progress("Discovering forms")
        forms = FormAnalyzer(context).analyze()

        self.on_progress("Discovering interactive elements")
        elements = ElementAnalyzer(context).analyze()

        # Single-file components carry their markup outside JavaScript, so the
        # JSX analyzers above see nothing in them. Their scripts were already
        # covered -- they are parsed as JS -- but buttons, forms and the
        # component itself have to be read from the template.
        sfc = SFCAnalyzer(context).analyze()
        components += sfc.components
        forms += sfc.forms
        elements += sfc.elements

        self.on_progress("Discovering API calls")
        api_calls = ApiAnalyzer(context).analyze()

        self.on_progress("Discovering backend endpoints")
        endpoints = BackendAnalyzer(context).analyze()

        self.on_progress("Building dependency graph")
        graph = DependencyAnalyzer(context).build(
            routes, components, forms, elements, api_calls, endpoints
        )

        self.on_progress("Correlating forms with routes")
        _link_forms_to_routes(forms, routes, components)
        # The graph is the authority on which API a form or component reaches,
        # because that answer depends on following imports across files.
        _link_forms_to_api_calls(forms, api_calls, graph)
        _link_components_to_api_calls(components, api_calls, graph)

        self.on_progress("Detecting authentication flows")
        auth_flows = AuthAnalyzer(context).analyze(
            routes, forms, api_calls, endpoints, components
        )

        self.on_progress("Inferring workflows")
        workflows = WorkflowAnalyzer().analyze(routes, forms, api_calls, endpoints, auth_flows)

        self.on_progress("Reading git state")
        git_info = git.collect(self.root)

        index.stats.duration_seconds = round(time.monotonic() - started, 3)

        return ProjectAnalysis(
            project_name=self.config.project.name,
            root=str(self.root),
            analyzed_at=datetime.now(UTC).isoformat(),
            frameworks=frameworks,
            routes=routes,
            hash_routing=any(_HASH_ROUTER.search(f.text()) for f in index.js_files()),
            components=components,
            forms=forms,
            api_calls=api_calls,
            endpoints=endpoints,
            auth_flows=auth_flows,
            elements=elements,
            workflows=workflows,
            graph=graph,
            git=git_info,
            stats=index.stats,
            warnings=context.warnings,
        )


# -- correlation ----------------------------------------------------------


def _link_forms_to_routes(forms, routes, components) -> None:
    """Record which routes can reach each form.

    A form is reachable from a route if the route's component renders it, or
    renders a component that renders it (bounded traversal).
    """
    renders: dict[str, list[str]] = {c.name: c.renders for c in components}
    form_owners: dict[str, list] = {}
    for form in forms:
        if form.component:
            form_owners.setdefault(form.component, []).append(form)

    for route in routes:
        if not route.component:
            continue
        reachable = _reachable_components(route.component, renders, max_depth=4)
        for component_name in reachable:
            for form in form_owners.get(component_name, []):
                if route.path not in form.routes:
                    form.routes.append(route.path)


def _reachable_components(start: str, renders: dict[str, list[str]], max_depth: int) -> set[str]:
    seen = {start}
    frontier = [(start, 0)]
    while frontier:
        name, depth = frontier.pop()
        if depth >= max_depth:
            continue
        for child in renders.get(name, []):
            if child not in seen:
                seen.add(child)
                frontier.append((child, depth + 1))
    return seen


def _reachable_api_ids(graph, start_node_id: str, max_depth: int = 6) -> list[str]:
    """API call ids reachable from a graph node, following calls and submits."""
    found: list[str] = []
    seen = {start_node_id}
    frontier = [(start_node_id, 0)]
    while frontier:
        node_id, depth = frontier.pop()
        if depth >= max_depth:
            continue
        for edge in graph.edges:
            if edge.source_id != node_id or edge.relation not in {"calls", "submits", "handles"}:
                continue
            target = edge.target_id
            if target in seen:
                continue
            seen.add(target)
            if target.startswith("api:"):
                call_id = target[len("api:") :]
                if call_id not in found:
                    found.append(call_id)
            else:
                frontier.append((target, depth + 1))
    return found


def _link_forms_to_api_calls(forms, api_calls, graph) -> None:
    """Attach the API calls a form's submission actually reaches."""
    known = {call.id for call in api_calls}
    for form in forms:
        for call_id in _reachable_api_ids(graph, f"form:{form.id}"):
            if call_id in known and call_id not in form.api_call_ids:
                form.api_call_ids.append(call_id)


def _link_components_to_api_calls(components, api_calls, graph) -> None:
    """Attach the API calls a component reaches, including through imports."""
    known = {call.id for call in api_calls}
    for component in components:
        for call_id in _reachable_api_ids(graph, f"component:{component.name}"):
            if call_id in known and call_id not in component.api_call_ids:
                component.api_call_ids.append(call_id)


# -- persistence ----------------------------------------------------------


def save_analysis(analysis: ProjectAnalysis, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(analysis.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return path


def load_analysis(path: Path) -> ProjectAnalysis | None:
    """Load a saved analysis, or ``None`` when absent or unreadable."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("could not read saved analysis at %s: %s", path, exc)
        return None
    try:
        return ProjectAnalysis.model_validate(data)
    except Exception as exc:  # noqa: BLE001 - schema drift must not crash the CLI
        log.warning("saved analysis at %s is not compatible: %s", path, exc)
        return None
