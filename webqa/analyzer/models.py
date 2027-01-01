"""Typed results produced by source-code analysis.

Every field here is populated from real parsing. When the analyzer cannot
determine something it records ``None`` or an explicit ``confidence`` below
1.0 rather than guessing, so downstream consumers (the planner, the debugger,
reports) can tell fact from inference.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class Confidence(StrEnum):
    """Evidence strength, used everywhere WebQA makes a claim."""

    CONFIRMED = "confirmed"
    LIKELY = "likely"
    POSSIBLE = "possible"
    UNKNOWN = "unknown"


class SourceRef(BaseModel):
    """A precise location in the project's source."""

    file: str
    line: int | None = None
    column: int | None = None
    symbol: str | None = None

    def __str__(self) -> str:
        base = self.file
        if self.line is not None:
            base = f"{base}:{self.line}"
            if self.column is not None:
                base = f"{base}:{self.column}"
        if self.symbol:
            base = f"{base} ({self.symbol})"
        return base


class FrameworkInfo(BaseModel):
    """A detected framework, tool or runtime."""

    name: str
    category: str  # frontend | backend | build | language | router | testing | styling
    version: str | None = None
    confidence: Confidence = Confidence.LIKELY
    evidence: list[str] = Field(default_factory=list)


class RouteParam(BaseModel):
    name: str
    #: ``:id`` style dynamic segment, ``*`` splat, or an optional segment.
    kind: str = "dynamic"


class Route(BaseModel):
    """A client-side route discovered in the frontend."""

    path: str
    component: str | None = None
    source: SourceRef
    params: list[RouteParam] = Field(default_factory=list)
    is_index: bool = False
    is_layout: bool = False
    is_protected: bool = False
    protection_evidence: str | None = None
    parent_path: str | None = None
    lazy: bool = False
    #: How the route was declared: ``jsx-route``, ``router-object``, ``file-based``.
    declaration: str = "jsx-route"
    confidence: Confidence = Confidence.CONFIRMED

    @property
    def full_path(self) -> str:
        return self.path


class Hook(BaseModel):
    name: str
    line: int | None = None


class ComponentProp(BaseModel):
    name: str
    optional: bool = False
    type_annotation: str | None = None


class Component(BaseModel):
    """A React component (function or class) found in source."""

    name: str
    source: SourceRef
    kind: str = "component"  # component | page | layout | hoc | context-provider
    is_exported: bool = False
    is_default_export: bool = False
    hooks: list[Hook] = Field(default_factory=list)
    props: list[ComponentProp] = Field(default_factory=list)
    renders_form: bool = False
    #: Names of components this one renders, used for the dependency graph.
    renders: list[str] = Field(default_factory=list)
    event_handlers: list[str] = Field(default_factory=list)
    api_call_ids: list[str] = Field(default_factory=list)


class FormFieldValidation(BaseModel):
    required: bool = False
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    min_value: str | None = None
    max_value: str | None = None
    #: e.g. ``zod``, ``yup``, ``react-hook-form``, ``html``.
    source_of_rules: list[str] = Field(default_factory=list)


class FormField(BaseModel):
    """An input, textarea or select inside a form."""

    name: str | None = None
    input_type: str = "text"
    label: str | None = None
    placeholder: str | None = None
    test_id: str | None = None
    element: str = "input"  # input | textarea | select | custom
    options: list[str] = Field(default_factory=list)
    validation: FormFieldValidation = Field(default_factory=FormFieldValidation)
    source: SourceRef | None = None

    @property
    def accessible_name(self) -> str | None:
        """Best selector hint: label, then placeholder, then name attribute."""
        return self.label or self.placeholder or self.name


class Form(BaseModel):
    id: str
    component: str | None = None
    source: SourceRef
    fields: list[FormField] = Field(default_factory=list)
    submit_handler: str | None = None
    submit_label: str | None = None
    #: Route paths where this form is reachable, filled in by correlation.
    routes: list[str] = Field(default_factory=list)
    api_call_ids: list[str] = Field(default_factory=list)
    has_file_upload: bool = False
    validation_libraries: list[str] = Field(default_factory=list)
    #: ``form-element`` when a real <form> tag, ``input-cluster`` when inferred.
    declaration: str = "form-element"
    confidence: Confidence = Confidence.CONFIRMED


class ApiCall(BaseModel):
    """A client-side HTTP call (fetch / axios / custom client)."""

    id: str
    method: str = "GET"
    url_template: str
    client: str = "fetch"  # fetch | axios | custom | ky | superagent
    source: SourceRef
    component: str | None = None
    enclosing_function: str | None = None
    body_fields: list[str] = Field(default_factory=list)
    sends_auth: bool = False
    auth_evidence: str | None = None
    has_error_handling: bool = False
    #: Set when the URL is built dynamically and could not be resolved fully.
    dynamic_segments: list[str] = Field(default_factory=list)
    method_confidence: Confidence = Confidence.CONFIRMED
    url_confidence: Confidence = Confidence.CONFIRMED


class ApiEndpoint(BaseModel):
    """A server-side endpoint discovered in backend source."""

    method: str
    path: str
    framework: str
    source: SourceRef
    handler: str | None = None
    auth_required: bool | None = None
    auth_evidence: str | None = None
    status_codes: list[int] = Field(default_factory=list)
    request_schema: str | None = None
    confidence: Confidence = Confidence.LIKELY


class AuthFlow(BaseModel):
    """A recognised authentication capability."""

    kind: str  # login | register | logout | forgot_password | reset_password |
    # change_password | refresh | protected_route | session
    route: str | None = None
    form_id: str | None = None
    api_call_ids: list[str] = Field(default_factory=list)
    endpoint_paths: list[str] = Field(default_factory=list)
    source: SourceRef | None = None
    evidence: list[str] = Field(default_factory=list)
    confidence: Confidence = Confidence.LIKELY


class InteractiveElement(BaseModel):
    """A button, link or other actionable element found in JSX."""

    kind: str  # button | link | submit | menuitem
    label: str | None = None
    handler: str | None = None
    href: str | None = None
    test_id: str | None = None
    component: str | None = None
    source: SourceRef
    disabled_expression: str | None = None


class Workflow(BaseModel):
    """A candidate multi-step user journey worth testing."""

    id: str
    name: str
    category: str
    description: str
    routes: list[str] = Field(default_factory=list)
    form_ids: list[str] = Field(default_factory=list)
    api_call_ids: list[str] = Field(default_factory=list)
    endpoint_paths: list[str] = Field(default_factory=list)
    requires_auth: bool = False
    confidence: Confidence = Confidence.LIKELY
    evidence: list[str] = Field(default_factory=list)


class DependencyEdge(BaseModel):
    """One edge of the element -> handler -> api -> endpoint graph."""

    source_id: str
    target_id: str
    relation: str  # renders | handles | calls | routes_to | serves | submits
    confidence: Confidence = Confidence.LIKELY
    evidence: str | None = None


class DependencyNode(BaseModel):
    id: str
    kind: str  # route | component | element | handler | api_call | endpoint | form
    label: str
    source: SourceRef | None = None


class DependencyGraph(BaseModel):
    nodes: list[DependencyNode] = Field(default_factory=list)
    edges: list[DependencyEdge] = Field(default_factory=list)

    def neighbours(self, node_id: str, relation: str | None = None) -> list[str]:
        return [
            edge.target_id
            for edge in self.edges
            if edge.source_id == node_id and (relation is None or edge.relation == relation)
        ]

    def incoming(self, node_id: str, relation: str | None = None) -> list[str]:
        return [
            edge.source_id
            for edge in self.edges
            if edge.target_id == node_id and (relation is None or edge.relation == relation)
        ]

    def node(self, node_id: str) -> DependencyNode | None:
        for node in self.nodes:
            if node.id == node_id:
                return node
        return None


class AnalysisWarning(BaseModel):
    """Something the analyzer could not do, surfaced instead of hidden."""

    scope: str
    message: str
    file: str | None = None


class ScanStats(BaseModel):
    files_scanned: int = 0
    files_skipped: int = 0
    parse_errors: int = 0
    duration_seconds: float = 0.0
    bytes_scanned: int = 0


class GitInfo(BaseModel):
    is_repo: bool = False
    branch: str | None = None
    commit: str | None = None
    dirty: bool = False
    changed_files: list[str] = Field(default_factory=list)
    recent_commits: list[str] = Field(default_factory=list)


class ProjectAnalysis(BaseModel):
    """The complete structured understanding of a project.

    This object -- not the raw repository -- is what the rest of WebQA works from.
    """

    schema_version: int = 1
    project_name: str = "unknown"
    root: str = "."
    analyzed_at: str | None = None
    frameworks: list[FrameworkInfo] = Field(default_factory=list)
    routes: list[Route] = Field(default_factory=list)
    #: Routes live after a ``#``: ``/login`` is opened as ``/#/login``.
    hash_routing: bool = False
    components: list[Component] = Field(default_factory=list)
    forms: list[Form] = Field(default_factory=list)
    api_calls: list[ApiCall] = Field(default_factory=list)
    endpoints: list[ApiEndpoint] = Field(default_factory=list)
    auth_flows: list[AuthFlow] = Field(default_factory=list)
    elements: list[InteractiveElement] = Field(default_factory=list)
    workflows: list[Workflow] = Field(default_factory=list)
    graph: DependencyGraph = Field(default_factory=DependencyGraph)
    git: GitInfo = Field(default_factory=GitInfo)
    stats: ScanStats = Field(default_factory=ScanStats)
    warnings: list[AnalysisWarning] = Field(default_factory=list)

    # -- convenience accessors --------------------------------------------

    def framework_names(self, category: str | None = None) -> list[str]:
        return [f.name for f in self.frameworks if category is None or f.category == category]

    def primary_frontend(self) -> str | None:
        for framework in self.frameworks:
            if framework.category == "frontend":
                return framework.name
        return None

    def primary_backend(self) -> str | None:
        for framework in self.frameworks:
            if framework.category == "backend":
                return framework.name
        return None

    def describe(self) -> str:
        """A short human label such as ``React + Vite`` or ``React + Django``."""
        parts = [
            self.primary_frontend(),
            *[f.name for f in self.frameworks if f.category == "build"][:1],
        ]
        backend = self.primary_backend()
        if backend:
            parts.append(backend)
        return " + ".join(p for p in parts if p) or "unknown project"

    def route_by_path(self, path: str) -> Route | None:
        for route in self.routes:
            if route.path == path:
                return route
        return None

    def form_by_id(self, form_id: str) -> Form | None:
        for form in self.forms:
            if form.id == form_id:
                return form
        return None

    def api_call_by_id(self, call_id: str) -> ApiCall | None:
        for call in self.api_calls:
            if call.id == call_id:
                return call
        return None

    def counts(self) -> dict[str, int]:
        return {
            "routes": len(self.routes),
            "components": len(self.components),
            "forms": len(self.forms),
            "api_calls": len(self.api_calls),
            "endpoints": len(self.endpoints),
            "auth_flows": len(self.auth_flows),
            "elements": len(self.elements),
            "workflows": len(self.workflows),
        }

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
