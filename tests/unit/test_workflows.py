"""Workflow inference."""

from __future__ import annotations

from webqa.analyzer.models import (
    ApiCall,
    ApiEndpoint,
    AuthFlow,
    Confidence,
    Form,
    FormField,
    FormFieldValidation,
    Route,
    SourceRef,
)
from webqa.analyzer.workflows import WorkflowAnalyzer, _resource_name, _singular

REF = SourceRef(file="src/App.tsx", line=1)


def call(method: str, url: str) -> ApiCall:
    return ApiCall(id=f"{method}:{url}", method=method, url_template=url, source=REF)


def test_auth_workflows_come_from_auth_flows() -> None:
    workflows = WorkflowAnalyzer().analyze(
        routes=[],
        forms=[],
        api_calls=[],
        endpoints=[],
        auth_flows=[AuthFlow(kind="login", route="/login", confidence=Confidence.CONFIRMED)],
    )
    login = next(w for w in workflows if w.id == "wf:auth:login")
    assert login.name == "Login"
    assert login.category == "authentication"
    assert login.routes == ["/login"]


def test_crud_workflows_group_by_resource() -> None:
    workflows = {
        w.id: w
        for w in WorkflowAnalyzer().analyze(
            routes=[Route(path="/posts", source=REF)],
            forms=[],
            api_calls=[
                call("GET", "/api/posts"),
                call("POST", "/api/posts"),
                call("DELETE", "/api/posts/:id"),
            ],
            endpoints=[],
            auth_flows=[],
        )
    }
    assert workflows["wf:crud:posts:read"].name == "View posts"
    assert workflows["wf:crud:posts:create"].name == "Create post"
    assert workflows["wf:crud:posts:delete"].name == "Delete post"


def test_auth_endpoints_do_not_become_crud_workflows() -> None:
    """`/api/auth/login` must not produce a bogus "Create login" workflow."""
    workflows = WorkflowAnalyzer().analyze(
        routes=[],
        forms=[],
        api_calls=[call("POST", "/api/auth/login"), call("POST", "/api/auth/forgot-password")],
        endpoints=[],
        auth_flows=[],
    )
    assert [w for w in workflows if w.category == "functional"] == []


def test_backend_only_resource_is_lower_confidence() -> None:
    workflows = WorkflowAnalyzer().analyze(
        routes=[],
        forms=[],
        api_calls=[],
        endpoints=[
            ApiEndpoint(method="GET", path="/api/reports", framework="Express", source=REF)
        ],
        auth_flows=[],
    )
    reports = next(w for w in workflows if w.id == "wf:crud:reports:read")
    assert reports.confidence is Confidence.POSSIBLE


def test_form_with_rules_yields_a_validation_workflow() -> None:
    form = Form(
        id="form:login",
        component="Login",
        source=REF,
        submit_label="Sign in",
        fields=[
            FormField(name="email", input_type="email", validation=FormFieldValidation(required=True))
        ],
    )
    workflows = WorkflowAnalyzer().analyze(
        routes=[Route(path="/login", component="Login", source=REF)],
        forms=[form],
        api_calls=[],
        endpoints=[],
        auth_flows=[],
    )
    categories = {w.category for w in workflows}
    assert "validation" in categories
    validation = next(w for w in workflows if w.category == "validation")
    assert validation.form_ids == ["form:login"]


def test_authorization_workflows_for_protected_and_admin_routes() -> None:
    workflows = {
        w.id
        for w in WorkflowAnalyzer().analyze(
            routes=[
                Route(path="/dashboard", source=REF, is_protected=True),
                Route(path="/admin", source=REF),
            ],
            forms=[],
            api_calls=[],
            endpoints=[],
            auth_flows=[],
        )
    }
    assert "wf:authz:unauthenticated" in workflows
    assert "wf:authz:admin" in workflows


def test_navigation_workflow_needs_multiple_public_routes() -> None:
    single = WorkflowAnalyzer().analyze([Route(path="/", source=REF)], [], [], [], [])
    assert not any(w.id == "wf:ui:navigation" for w in single)

    several = WorkflowAnalyzer().analyze(
        [Route(path="/", source=REF), Route(path="/about", source=REF)], [], [], [], []
    )
    assert any(w.id == "wf:ui:navigation" for w in several)


def test_resource_and_singular_helpers() -> None:
    assert _resource_name("/api/v1/posts/:id") == "posts"
    assert _resource_name("/api/admin/users") == "users"
    assert _resource_name("/api") is None
    assert _singular("categories") == "category"
    assert _singular("posts") == "post"
    assert _singular("status") == "status"
