"""Authentication flow detection.

Signals are correlated across three independent sources -- routes, client API
calls and backend endpoints -- so a flow is reported only when something in the
code actually implements it. Each flow carries the evidence that produced it,
and confidence rises with the number of agreeing signals.
"""

from __future__ import annotations

import re

from webqa.analyzer.context import AnalysisContext
from webqa.analyzer.models import (
    ApiCall,
    ApiEndpoint,
    AuthFlow,
    Component,
    Confidence,
    Form,
    Route,
    SourceRef,
)


#: flow kind -> pattern matched against route paths and API URLs.
def _flow_pattern(*alternatives: str) -> re.Pattern[str]:
    """Match a path segment against any of *alternatives*."""
    return re.compile(r"(?:^|/)(?:" + "|".join(alternatives) + r")(?:/|$)", re.IGNORECASE)


FLOW_PATTERNS: dict[str, re.Pattern[str]] = {
    "login": _flow_pattern(
        r"log[-_]?in", r"sign[-_]?in", r"auth/login", r"session/new", r"token"
    ),
    "register": _flow_pattern(
        r"register", r"sign[-_]?up", r"create[-_]?account", r"users/new", r"onboarding"
    ),
    "logout": _flow_pattern(r"log[-_]?out", r"sign[-_]?out", r"session/destroy"),
    "forgot_password": _flow_pattern(
        r"forgot[-_]?password",
        r"password/forgot",
        r"password[-_]?reset[-_]?request",
        r"recover",
    ),
    "reset_password": _flow_pattern(
        r"reset[-_]?password", r"password/reset", r"password[-_]?reset"
    ),
    "change_password": _flow_pattern(
        r"change[-_]?password", r"password/change", r"update[-_]?password"
    ),
    "verify_email": _flow_pattern(
        r"verify[-_]?email", r"email/verify", r"confirm[-_]?email", r"activate"
    ),
    "refresh": _flow_pattern(r"refresh", r"token/refresh", r"refresh[-_]?token"),
}

#: The order flows are reported in.
FLOW_ORDER = [
    "register",
    "login",
    "logout",
    "forgot_password",
    "reset_password",
    "change_password",
    "verify_email",
    "refresh",
    "session",
    "protected_route",
]

TOKEN_STORAGE_RE = re.compile(
    r"(?:localStorage|sessionStorage)\s*\.\s*setItem\s*\(\s*[\"'`]([^\"'`]*"
    r"(?:token|jwt|auth|session)[^\"'`]*)[\"'`]",
    re.IGNORECASE,
)
AUTH_CONTEXT_RE = re.compile(
    r"\b(?:AuthContext|AuthProvider|useAuth|useSession|useCurrentUser|SessionProvider|"
    r"authSlice|useAuthStore)\b"
)
COOKIE_SESSION_RE = re.compile(
    r"credentials\s*:\s*[\"'](?:include|same-origin)[\"']|withCredentials"
)


class AuthAnalyzer:
    scope = "auth"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context

    def analyze(
        self,
        routes: list[Route],
        forms: list[Form],
        api_calls: list[ApiCall],
        endpoints: list[ApiEndpoint],
        components: list[Component],
    ) -> list[AuthFlow]:
        flows: dict[str, AuthFlow] = {}

        for kind, pattern in FLOW_PATTERNS.items():
            matched_routes = [r for r in routes if pattern.search(r.path)]
            matched_calls = [c for c in api_calls if pattern.search(c.url_template)]
            matched_endpoints = [e for e in endpoints if pattern.search(e.path)]

            if not (matched_routes or matched_calls or matched_endpoints):
                continue

            evidence: list[str] = []
            for route in matched_routes:
                evidence.append(f"route {route.path} ({route.source})")
            for call in matched_calls:
                evidence.append(f"{call.method} {call.url_template} in {call.source}")
            for endpoint in matched_endpoints:
                evidence.append(
                    f"backend {endpoint.method} {endpoint.path} ({endpoint.framework})"
                )

            route_path = matched_routes[0].path if matched_routes else None
            form = _form_for_route(route_path, matched_routes, forms) if matched_routes else None

            flows[kind] = AuthFlow(
                kind=kind,
                route=route_path,
                form_id=form.id if form else None,
                api_call_ids=[c.id for c in matched_calls],
                endpoint_paths=[e.path for e in matched_endpoints],
                source=(
                    matched_routes[0].source
                    if matched_routes
                    else (matched_calls[0].source if matched_calls else matched_endpoints[0].source)
                ),
                evidence=evidence[:12],
                confidence=_confidence_from_signals(
                    bool(matched_routes), bool(matched_calls), bool(matched_endpoints)
                ),
            )

        session_flow = self._session_flow()
        if session_flow is not None:
            flows["session"] = session_flow

        protected = [r for r in routes if r.is_protected]
        if protected:
            flows["protected_route"] = AuthFlow(
                kind="protected_route",
                route=protected[0].path,
                source=protected[0].source,
                evidence=[
                    f"{r.path}: {r.protection_evidence or 'guarded route'}" for r in protected[:12]
                ],
                confidence=Confidence.CONFIRMED,
            )

        return [flows[kind] for kind in FLOW_ORDER if kind in flows]

    def _session_flow(self) -> AuthFlow | None:
        """How the app persists a session: token storage, context, or cookies."""
        evidence: list[str] = []
        first_ref: SourceRef | None = None

        for parsed in self.context.index.parsed_js():
            text = parsed.source.decode("utf-8", errors="replace")

            for match in TOKEN_STORAGE_RE.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                evidence.append(
                    f"stores '{match.group(1)}' in web storage ({parsed.rel_path}:{line})"
                )
                first_ref = first_ref or SourceRef(file=parsed.rel_path, line=line)

            context_match = AUTH_CONTEXT_RE.search(text)
            if context_match:
                line = text.count("\n", 0, context_match.start()) + 1
                evidence.append(f"uses {context_match.group(0)} ({parsed.rel_path}:{line})")
                first_ref = first_ref or SourceRef(file=parsed.rel_path, line=line)

            cookie_match = COOKIE_SESSION_RE.search(text)
            if cookie_match:
                line = text.count("\n", 0, cookie_match.start()) + 1
                evidence.append(f"sends credentials with requests ({parsed.rel_path}:{line})")
                first_ref = first_ref or SourceRef(file=parsed.rel_path, line=line)

            if len(evidence) >= 12:
                break

        if not evidence:
            return None
        return AuthFlow(
            kind="session",
            source=first_ref,
            evidence=evidence[:12],
            confidence=Confidence.CONFIRMED,
        )


def _form_for_route(
    route_path: str | None, routes: list[Route], forms: list[Form]
) -> Form | None:
    """Find the form rendered by a route's component."""
    if not routes:
        return None
    component = routes[0].component
    if component:
        for form in forms:
            if form.component == component:
                return form
    if route_path:
        for form in forms:
            if route_path in form.routes:
                return form
    return None


def _confidence_from_signals(has_route: bool, has_call: bool, has_endpoint: bool) -> Confidence:
    """More independent agreeing signals means higher confidence."""
    score = sum((has_route, has_call, has_endpoint))
    if score >= 2:
        return Confidence.CONFIRMED
    if has_call or has_endpoint:
        return Confidence.LIKELY
    return Confidence.POSSIBLE
