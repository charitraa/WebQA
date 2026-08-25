"""Authentication flow detection."""

from __future__ import annotations

from webqa.analyzer.auth import AuthAnalyzer
from webqa.analyzer.models import ApiCall, ApiEndpoint, Confidence, Route, SourceRef


def route(path: str, protected: bool = False, component: str | None = None) -> Route:
    return Route(
        path=path,
        component=component,
        source=SourceRef(file="src/App.tsx", line=1),
        is_protected=protected,
        protection_evidence="wrapped in <ProtectedRoute>" if protected else None,
    )


def call(method: str, url: str) -> ApiCall:
    return ApiCall(
        id=f"api:{method}:{url}",
        method=method,
        url_template=url,
        source=SourceRef(file="src/api/client.ts", line=1),
    )


def endpoint(method: str, path: str) -> ApiEndpoint:
    return ApiEndpoint(
        method=method, path=path, framework="Express", source=SourceRef(file="server.js", line=1)
    )


def test_flows_are_correlated_across_signals(empty_context) -> None:
    flows = {
        f.kind: f
        for f in AuthAnalyzer(empty_context).analyze(
            routes=[route("/login"), route("/forgot-password"), route("/dashboard", True)],
            forms=[],
            api_calls=[call("POST", "/api/auth/login")],
            endpoints=[endpoint("POST", "/api/auth/login")],
            components=[],
        )
    }
    assert flows["login"].confidence is Confidence.CONFIRMED
    assert flows["login"].route == "/login"
    assert flows["login"].evidence
    # Only a route matched, so this stays lower confidence.
    assert flows["forgot_password"].confidence is Confidence.POSSIBLE
    assert flows["protected_route"].route == "/dashboard"


def test_no_signals_means_no_flow(empty_context) -> None:
    flows = AuthAnalyzer(empty_context).analyze([route("/about")], [], [], [], [])
    assert flows == []


def test_flow_kinds_are_distinguished(empty_context) -> None:
    kinds = {
        f.kind
        for f in AuthAnalyzer(empty_context).analyze(
            routes=[
                route("/login"),
                route("/register"),
                route("/forgot-password"),
                route("/reset-password"),
                route("/change-password"),
            ],
            forms=[],
            api_calls=[call("POST", "/api/auth/logout")],
            endpoints=[],
            components=[],
        )
    }
    assert {
        "login",
        "register",
        "forgot_password",
        "reset_password",
        "change_password",
        "logout",
    } <= kinds


def test_session_flow_from_token_storage(project_context, write_project) -> None:
    context = project_context(
        write_project(
            {
                "src/auth.ts": """
export function persist(token) {
  localStorage.setItem("authToken", token);
}
export const useAuth = () => useContext(AuthContext);
"""
            }
        )
    )
    flows = {f.kind: f for f in AuthAnalyzer(context).analyze([], [], [], [], [])}
    assert "session" in flows
    evidence = " ".join(flows["session"].evidence)
    assert "authToken" in evidence
    assert "useAuth" in evidence
