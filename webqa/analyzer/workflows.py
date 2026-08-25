"""Candidate user workflows inferred from the rest of the analysis.

A workflow is a multi-step journey worth testing. Nothing here invents
behaviour: every workflow is derived from a route, form, API call or endpoint
that was actually found, and carries the evidence that justifies it.
"""

from __future__ import annotations

import re
from collections import defaultdict

from webqa.analyzer.models import (
    ApiCall,
    ApiEndpoint,
    AuthFlow,
    Confidence,
    Form,
    Route,
    Workflow,
)
from webqa.util.paths import safe_slug

AUTH_WORKFLOW_NAMES = {
    "register": ("Create account", "Register a new account and land in the application"),
    "login": ("Login", "Sign in with valid credentials"),
    "logout": ("Logout", "Sign out and confirm the session ends"),
    "forgot_password": ("Forgot password", "Request a password reset link"),
    "reset_password": ("Reset password", "Complete a password reset with a token"),
    "change_password": ("Change password", "Change the password of a signed-in user"),
    "verify_email": ("Verify email", "Complete email verification"),
    "refresh": ("Session refresh", "Refresh an expired access token"),
}

#: Route paths that are navigation targets rather than resource collections.
_NON_RESOURCE_RE = re.compile(
    r"^(?:api|v\d+|auth|admin|me|health|status|config|graphql|static|assets)$", re.IGNORECASE
)

#: Paths already covered by the authentication workflows. Treating
#: `/api/auth/login` as CRUD on a "login" resource produces nonsense like
#: "Create login" alongside the real "Login" workflow.
_AUTH_PATH_RE = re.compile(
    r"(?:^|/)(?:auth|session|oauth|account)(?:/|$)"
    r"|(?:^|/)(?:log[-_]?in|log[-_]?out|sign[-_]?in|sign[-_]?out|sign[-_]?up|register|"
    r"forgot[-_]?password|reset[-_]?password|change[-_]?password|verify[-_]?email|refresh)(?:/|$)",
    re.IGNORECASE,
)

CRUD_METHODS = {
    "POST": ("create", "Create"),
    "GET": ("read", "View"),
    "PUT": ("update", "Update"),
    "PATCH": ("update", "Update"),
    "DELETE": ("delete", "Delete"),
}


class WorkflowAnalyzer:
    scope = "workflows"

    def analyze(
        self,
        routes: list[Route],
        forms: list[Form],
        api_calls: list[ApiCall],
        endpoints: list[ApiEndpoint],
        auth_flows: list[AuthFlow],
    ) -> list[Workflow]:
        workflows: list[Workflow] = []
        workflows.extend(self._auth_workflows(auth_flows, forms))
        workflows.extend(self._crud_workflows(api_calls, endpoints, routes))
        workflows.extend(self._form_workflows(forms, routes, auth_flows))
        workflows.extend(self._navigation_workflows(routes))
        workflows.extend(self._authorization_workflows(routes, endpoints))
        return _dedupe(workflows)

    # -- authentication ----------------------------------------------------

    def _auth_workflows(self, auth_flows: list[AuthFlow], forms: list[Form]) -> list[Workflow]:
        found: list[Workflow] = []
        for flow in auth_flows:
            naming = AUTH_WORKFLOW_NAMES.get(flow.kind)
            if naming is None:
                continue
            name, description = naming
            found.append(
                Workflow(
                    id=f"wf:auth:{flow.kind}",
                    name=name,
                    category="authentication",
                    description=description,
                    routes=[flow.route] if flow.route else [],
                    form_ids=[flow.form_id] if flow.form_id else [],
                    api_call_ids=list(flow.api_call_ids),
                    endpoint_paths=list(flow.endpoint_paths),
                    requires_auth=flow.kind in {"logout", "change_password"},
                    confidence=flow.confidence,
                    evidence=list(flow.evidence[:6]),
                )
            )
        return found

    # -- CRUD --------------------------------------------------------------

    def _crud_workflows(
        self, api_calls: list[ApiCall], endpoints: list[ApiEndpoint], routes: list[Route]
    ) -> list[Workflow]:
        """Group API activity by resource and emit one workflow per operation."""
        by_resource: dict[str, dict[str, list]] = defaultdict(
            lambda: {"calls": [], "endpoints": []}
        )

        for call in api_calls:
            if call.url_confidence is Confidence.UNKNOWN:
                continue
            if _AUTH_PATH_RE.search(call.url_template):
                continue
            resource = _resource_name(call.url_template)
            if resource:
                by_resource[resource]["calls"].append(call)
        for endpoint in endpoints:
            if _AUTH_PATH_RE.search(endpoint.path):
                continue
            resource = _resource_name(endpoint.path)
            if resource:
                by_resource[resource]["endpoints"].append(endpoint)

        found: list[Workflow] = []
        for resource, group in sorted(by_resource.items()):
            calls: list[ApiCall] = group["calls"]
            endpoint_list: list[ApiEndpoint] = group["endpoints"]
            if not calls and not endpoint_list:
                continue

            resource_routes = [
                route.path for route in routes if _resource_name(route.path) == resource
            ]
            operations: dict[str, dict] = defaultdict(
                lambda: {"calls": [], "endpoints": [], "verb": ""}
            )
            for call in calls:
                mapping = CRUD_METHODS.get(call.method)
                if mapping:
                    operations[mapping[0]]["calls"].append(call)
                    operations[mapping[0]]["verb"] = mapping[1]
            for endpoint in endpoint_list:
                mapping = CRUD_METHODS.get(endpoint.method)
                if mapping:
                    operations[mapping[0]]["endpoints"].append(endpoint)
                    operations[mapping[0]]["verb"] = mapping[1]

            for operation, data in operations.items():
                op_calls: list[ApiCall] = data["calls"]
                op_endpoints: list[ApiEndpoint] = data["endpoints"]
                # Reading a collection is about the plural; everything else
                # acts on a single record.
                targets_collection = operation == "read" and any(
                    ":" not in item
                    for item in [c.url_template for c in op_calls]
                    + [e.path for e in op_endpoints]
                )
                subject = resource if targets_collection else _singular(resource)
                # A workflow needs a client-side path to exercise it; a
                # backend-only endpoint is recorded at lower confidence.
                confidence = Confidence.CONFIRMED if op_calls else Confidence.POSSIBLE
                requires_auth = any(c.sends_auth for c in op_calls) or any(
                    e.auth_required for e in op_endpoints
                )
                evidence = [
                    f"{c.method} {c.url_template} in {c.source}" for c in op_calls[:3]
                ] + [
                    f"backend {e.method} {e.path} ({e.framework})" for e in op_endpoints[:3]
                ]
                found.append(
                    Workflow(
                        id=f"wf:crud:{safe_slug(resource)}:{operation}",
                        name=f"{data['verb']} {subject}",
                        category="functional",
                        description=(
                            f"{data['verb']} {'the' if targets_collection else 'a'} {subject} "
                            f"through the UI and confirm the API call succeeds"
                        ),
                        routes=resource_routes,
                        api_call_ids=[c.id for c in op_calls],
                        endpoint_paths=[e.path for e in op_endpoints],
                        requires_auth=bool(requires_auth),
                        confidence=confidence,
                        evidence=evidence,
                    )
                )
        return found

    # -- forms -------------------------------------------------------------

    def _form_workflows(
        self, forms: list[Form], routes: list[Route], auth_flows: list[AuthFlow]
    ) -> list[Workflow]:
        auth_form_ids = {flow.form_id for flow in auth_flows if flow.form_id}
        found: list[Workflow] = []

        for form in forms:
            if form.id in auth_form_ids:
                continue  # already covered by an authentication workflow
            route = _route_for_component(form.component, routes)
            label = form.submit_label or form.component or "form"
            has_rules = any(
                field.validation.required
                or field.validation.min_length
                or field.validation.pattern
                or field.input_type in {"email", "url", "number", "tel"}
                for field in form.fields
            )

            found.append(
                Workflow(
                    id=f"wf:form:{safe_slug(form.id)}",
                    name=f"Submit {label}",
                    category="functional",
                    description=(
                        f"Fill the {form.component or 'form'} "
                        f"({len(form.fields)} fields) and submit it"
                    ),
                    routes=[route] if route else [],
                    form_ids=[form.id],
                    requires_auth=bool(route and _is_protected(route, routes)),
                    confidence=form.confidence,
                    evidence=[f"form at {form.source}"],
                )
            )

            if has_rules:
                found.append(
                    Workflow(
                        id=f"wf:validation:{safe_slug(form.id)}",
                        name=f"Validate {label}",
                        category="validation",
                        description=(
                            "Submit the form with empty and invalid values and confirm "
                            "validation messages appear"
                        ),
                        routes=[route] if route else [],
                        form_ids=[form.id],
                        requires_auth=bool(route and _is_protected(route, routes)),
                        confidence=form.confidence,
                        evidence=[
                            f"{field.name or field.label}: "
                            + ", ".join(
                                filter(
                                    None,
                                    [
                                        "required" if field.validation.required else "",
                                        f"minLength={field.validation.min_length}"
                                        if field.validation.min_length
                                        else "",
                                        f"type={field.input_type}",
                                    ],
                                )
                            )
                            for field in form.fields[:5]
                        ],
                    )
                )
        return found

    # -- navigation & authorization ---------------------------------------

    def _navigation_workflows(self, routes: list[Route]) -> list[Workflow]:
        public = [r for r in routes if not r.is_protected and not r.params and r.path != "/*"]
        if len(public) < 2:
            return []
        return [
            Workflow(
                id="wf:ui:navigation",
                name="Navigation",
                category="ui",
                description=(
                    "Visit each public route and confirm it renders without console "
                    "errors or a broken layout"
                ),
                routes=[r.path for r in public],
                confidence=Confidence.CONFIRMED,
                evidence=[f"{len(public)} public routes discovered"],
            )
        ]

    def _authorization_workflows(
        self, routes: list[Route], endpoints: list[ApiEndpoint]
    ) -> list[Workflow]:
        found: list[Workflow] = []
        protected = [r for r in routes if r.is_protected]
        if protected:
            found.append(
                Workflow(
                    id="wf:authz:unauthenticated",
                    name="Unauthenticated access to protected routes",
                    category="authorization",
                    description=(
                        "Visit each protected route while signed out and confirm the "
                        "app redirects instead of rendering the page"
                    ),
                    routes=[r.path for r in protected],
                    confidence=Confidence.CONFIRMED,
                    evidence=[
                        f"{r.path}: {r.protection_evidence or 'guarded'}" for r in protected[:6]
                    ],
                )
            )

        admin_routes = [r for r in routes if re.search(r"/admin\b", r.path, re.IGNORECASE)]
        admin_endpoints = [e for e in endpoints if re.search(r"/admin\b", e.path, re.IGNORECASE)]
        if admin_routes or admin_endpoints:
            found.append(
                Workflow(
                    id="wf:authz:admin",
                    name="Non-admin access to admin area",
                    category="authorization",
                    description=(
                        "Sign in as a normal user and confirm admin routes and admin "
                        "APIs are refused"
                    ),
                    routes=[r.path for r in admin_routes],
                    endpoint_paths=[e.path for e in admin_endpoints],
                    requires_auth=True,
                    confidence=Confidence.CONFIRMED if admin_routes else Confidence.LIKELY,
                    evidence=[f"admin route {r.path}" for r in admin_routes[:4]]
                    + [f"admin endpoint {e.method} {e.path}" for e in admin_endpoints[:4]],
                )
            )
        return found


# -- helpers --------------------------------------------------------------


def _resource_name(path: str) -> str | None:
    """The collection segment of a path: ``/api/v1/posts/:id`` -> ``posts``."""
    parts = [p for p in path.strip("/").split("/") if p and not p.startswith(":")]
    for part in reversed(parts):
        if _NON_RESOURCE_RE.match(part):
            continue
        if part.startswith("*") or "." in part:
            continue
        return part.lower()
    return None


#: Words ending in `s` that are already singular, so stripping it is wrong.
_ALREADY_SINGULAR = ("us", "ss", "is", "sis", "ics", "news")


def _singular(resource: str) -> str:
    """A best-effort singular form, used only for display in workflow names."""
    if resource.endswith("ies") and len(resource) > 3:
        return resource[:-3] + "y"
    if resource.endswith(_ALREADY_SINGULAR):
        return resource
    if resource.endswith("ses") and len(resource) > 4:
        return resource[:-2]
    if resource.endswith("s") and len(resource) > 2:
        return resource[:-1]
    return resource


def _route_for_component(component: str | None, routes: list[Route]) -> str | None:
    if not component:
        return None
    for route in routes:
        if route.component == component:
            return route.path
    return None


def _is_protected(path: str, routes: list[Route]) -> bool:
    for route in routes:
        if route.path == path:
            return route.is_protected
    return False


def _dedupe(workflows: list[Workflow]) -> list[Workflow]:
    seen: set[str] = set()
    out: list[Workflow] = []
    for workflow in workflows:
        if workflow.id in seen:
            continue
        seen.add(workflow.id)
        out.append(workflow)
    return out
