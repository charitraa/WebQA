"""Failure investigation: signals, rules and the confidence they earn."""

from __future__ import annotations

from pathlib import Path

import pytest

from webqa.analyzer.models import (
    ApiCall,
    ApiEndpoint,
    Component,
    Confidence,
    DependencyEdge,
    DependencyGraph,
    DependencyNode,
    InteractiveElement,
    ProjectAnalysis,
    Route,
    SourceRef,
)
from webqa.browser.network import NetworkRecord
from webqa.browser.observer import Observation
from webqa.debugger.error_analyzer import analyse as analyse_signals
from webqa.debugger.models import SignalKind
from webqa.debugger.root_cause import RootCauseAnalyzer
from webqa.tests.models import TestCategory
from webqa.tests.results import (
    ConsoleSummary,
    ExpectationResult,
    NetworkSummary,
    Outcome,
    StepResult,
    TestResult,
)

# -- fixtures -------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "api").mkdir(parents=True)
    (tmp_path / "src" / "pages" / "Dashboard.tsx").write_text(
        "export function Dashboard() {\n"
        "  const { user } = useAuth();\n"
        "  const theme = user.preferences.theme;\n"
        "  return <main>{theme}</main>;\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "pages" / "Posts.tsx").write_text(
        "export function Posts() {\n"
        "  const handleDelete = async (id) => {\n"
        "    await deletePost(selectedPost.id);\n"
        "  };\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "api" / "client.ts").write_text(
        "export const deletePost = (id) => request(`/api/posts/${id}`, 'DELETE');\n",
        encoding="utf-8",
    )
    (tmp_path / "server.mjs").write_text(
        "\n".join(
            [
                "app.post('/api/auth/forgot-password', async (req, res) => {",
                "  const { email } = req.body;",
                "  const user = users.find((u) => u.email === email.toLowerCase());",
                "  res.json({ ok: true });",
                "});",
                "app.get('/api/admin/users', async (req, res) => {",
                "  res.json({ users });",
                "});",
                "app.get('/api/profile', async (req, res) => {",
                "  const session = requireAuth(req);",
                "  res.json(session);",
                "});",
            ]
        ),
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def analysis() -> ProjectAnalysis:
    graph = DependencyGraph(
        nodes=[
            DependencyNode(
                id="handler:src/pages/Posts.tsx:handleDelete",
                kind="handler",
                label="handleDelete()",
                source=SourceRef(file="src/pages/Posts.tsx", line=2),
            ),
            DependencyNode(
                id="api:api:delete:api-posts-id",
                kind="api_call",
                label="DELETE /api/posts/:id",
                source=SourceRef(file="src/api/client.ts", line=1),
            ),
        ],
        edges=[
            DependencyEdge(
                source_id="handler:src/pages/Posts.tsx:handleDelete",
                target_id="api:api:delete:api-posts-id",
                relation="calls",
            )
        ],
    )
    return ProjectAnalysis(
        components=[
            Component(
                name="Dashboard",
                source=SourceRef(file="src/pages/Dashboard.tsx", line=1, symbol="Dashboard"),
            )
        ],
        routes=[
            Route(path="/admin", component="Admin", source=SourceRef(file="src/App.tsx", line=50)),
            Route(
                path="/settings",
                component="Settings",
                source=SourceRef(file="src/App.tsx", line=60),
                is_protected=True,
                protection_evidence="wrapped in <ProtectedRoute>",
            ),
        ],
        api_calls=[
            ApiCall(
                id="api:delete:api-posts-id",
                method="DELETE",
                url_template="/api/posts/:id",
                source=SourceRef(file="src/api/client.ts", line=1, symbol="deletePost"),
                enclosing_function="deletePost",
            ),
            ApiCall(
                id="api:post:forgot",
                method="POST",
                url_template="/api/auth/forgot-password",
                source=SourceRef(file="src/api/client.ts", line=1, symbol="requestPasswordReset"),
                body_fields=["userEmail"],
            ),
            ApiCall(
                id="api:put:profile",
                method="PUT",
                url_template="/api/profile",
                source=SourceRef(file="src/api/client.ts", line=1, symbol="updateProfile"),
            ),
        ],
        endpoints=[
            ApiEndpoint(
                method="POST",
                path="/api/auth/forgot-password",
                framework="Express",
                source=SourceRef(file="server.mjs", line=1),
            ),
            ApiEndpoint(
                method="GET",
                path="/api/admin/users",
                framework="Express",
                source=SourceRef(file="server.mjs", line=6),
            ),
            ApiEndpoint(
                method="GET",
                path="/api/profile",
                framework="Express",
                source=SourceRef(file="server.mjs", line=9),
                auth_required=True,
                auth_evidence="handler calls requireAuth()",
            ),
            ApiEndpoint(
                method="PATCH",
                path="/api/profile",
                framework="Express",
                source=SourceRef(file="server.mjs", line=9),
            ),
        ],
        elements=[
            InteractiveElement(
                kind="button",
                label="Sign out",
                handler="handleSignOut",
                source=SourceRef(file="src/components/Navbar.tsx", line=24),
            )
        ],
        graph=graph,
    )


def make_result(**overrides) -> TestResult:
    data = {
        "test_id": "TEST-001",
        "name": "Example",
        "category": TestCategory.FUNCTIONAL,
        "outcome": Outcome.FAILED,
    }
    data.update(overrides)
    return TestResult(**data)


def failed(kind: str, description: str, observed: str, target=None, value=None):
    return ExpectationResult(
        kind=kind,
        description=description,
        passed=False,
        observed=observed,
        target=target,
        value=value,
    )


def analyse(project, analysis, result, observation=None):
    return RootCauseAnalyzer(project, analysis).analyse(result, observation)


# -- signals --------------------------------------------------------------


def test_signals_separate_a_missing_request_from_a_rejected_one() -> None:
    result = make_result(
        network=[NetworkSummary(method="POST", path="/api/login", status=500)],
        expectations=[
            failed("network_status_range", "login succeeds", "POST /api/login -> 500",
                   target="POST /api/login", value="2xx"),
            failed("network_request_made", "stats are fetched",
                   "no request matching GET /api/stats was made", target="GET /api/stats"),
        ],
    )

    signals = analyse_signals(result)
    kinds = [s.kind for s in signals]

    assert SignalKind.HTTP_ERROR in kinds
    assert SignalKind.REQUEST_MISSING in kinds
    missing = next(s for s in signals if s.kind is SignalKind.REQUEST_MISSING)
    assert missing.path == "/api/stats"


def test_a_success_that_should_have_been_refused_is_its_own_signal() -> None:
    """An authorization hole looks like a 200, not like an error."""
    result = make_result(
        network=[NetworkSummary(method="GET", path="/api/admin/users", status=200)],
        expectations=[
            failed("network_status_range", "admin API requires auth",
                   "GET /api/admin/users -> 200", target="GET /api/admin/users", value="4xx")
        ],
    )

    signal = analyse_signals(result)[0]

    assert signal.kind is SignalKind.UNEXPECTED_SUCCESS
    assert signal.status == 200


def test_the_reason_for_the_verdict_outranks_what_merely_happened() -> None:
    """A crash logged during a test about something else is not the reason."""
    result = make_result(
        console=[ConsoleSummary(level="pageerror", text="TypeError: boom")],
        expectations=[
            failed("url_matches", "stays on the form", "url is /dashboard", target="/register")
        ],
    )

    signals = analyse_signals(result)

    assert signals[0].kind is SignalKind.WRONG_LOCATION
    assert signals[0].origin == "expectation"
    assert signals[1].kind is SignalKind.UNCAUGHT_EXCEPTION
    assert signals[1].origin == "recorded"


def test_a_step_that_could_not_run_outranks_everything() -> None:
    result = make_result(
        outcome=Outcome.ERROR,
        steps=[
            StepResult(index=2, action="click", ok=False, error="could not find 'Sign out'")
        ],
        expectations=[
            failed("storage_lacks", "session cleared", "'authToken' is present",
                   target="authToken")
        ],
    )

    signals = analyse_signals(result)

    assert signals[0].kind is SignalKind.ELEMENT_NOT_FOUND
    assert signals[0].target == "Sign out"


# -- rules ----------------------------------------------------------------


def test_an_exception_is_confirmed_against_the_line_that_threw(project, analysis) -> None:
    result = make_result(
        console=[
            ConsoleSummary(
                level="pageerror",
                text="TypeError: Cannot read properties of undefined (reading 'theme')",
                location="http://localhost:5173/src/pages/Dashboard.tsx:3:23",
                stack=(
                    "TypeError\n"
                    "    at Dashboard (http://localhost:5173/src/pages/Dashboard.tsx:3:23)"
                ),
            )
        ],
        expectations=[failed("no_console_errors", "no console errors", "1 console error")],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.confidence is Confidence.CONFIRMED
    assert cause.category == "client_exception"
    assert cause.sources[0].file == "src/pages/Dashboard.tsx"
    assert cause.sources[0].line == 3
    # The claim quotes the code it is about.
    assert any("user.preferences.theme" in line for line in cause.explanation)


def test_a_405_names_the_methods_that_are_implemented(project, analysis) -> None:
    result = make_result(
        network=[NetworkSummary(method="PUT", path="/api/profile", status=405)],
        expectations=[
            failed("network_status_range", "profile update succeeds",
                   "PUT /api/profile -> 405", target="PUT /api/profile", value="2xx")
        ],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.confidence is Confidence.CONFIRMED
    assert cause.category == "method_not_implemented"
    assert "GET, PATCH" in cause.summary and "not PUT" in cause.summary


def test_an_unauthenticated_200_is_a_missing_auth_check(project, analysis) -> None:
    result = make_result(
        network=[NetworkSummary(method="GET", path="/api/admin/users", status=200)],
        expectations=[
            failed("network_status_range", "admin API requires auth",
                   "GET /api/admin/users -> 200", target="GET /api/admin/users", value="4xx")
        ],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.confidence is Confidence.CONFIRMED
    assert cause.category == "missing_auth_check"
    assert cause.sources[0].file == "server.mjs"
    # The contrast with a guarded sibling is part of the argument.
    assert any("requireAuth" in line for line in cause.explanation)


def test_a_contract_mismatch_compares_what_was_sent_with_what_is_read(
    project, analysis
) -> None:
    observation = Observation(
        network=[
            NetworkRecord(
                method="POST",
                url="http://app/api/auth/forgot-password",
                path="/api/auth/forgot-password",
                resource_type="fetch",
                status=500,
                request_body='{"userEmail": "someone@example.com"}',
            )
        ]
    )
    result = make_result(
        network=[NetworkSummary(method="POST", path="/api/auth/forgot-password", status=500)],
        expectations=[
            failed("network_status_range", "reset request succeeds",
                   "POST /api/auth/forgot-password -> 500",
                   target="POST /api/auth/forgot-password", value="2xx")
        ],
    )

    cause = analyse(project, analysis, result, observation).primary()

    assert cause.category == "contract_mismatch"
    # Reading the handler is a text scan, so this stops short of confirmed.
    assert cause.confidence is Confidence.LIKELY
    assert "{userEmail}" in cause.summary and "{email}" in cause.summary
    assert {ref.file for ref in cause.sources} == {"src/api/client.ts", "server.mjs"}


def test_a_server_error_without_a_mismatch_stays_possible(project, analysis) -> None:
    """A 500 WebQA cannot explain is a lead, not a diagnosis."""
    observation = Observation(
        network=[
            NetworkRecord(
                method="POST",
                url="http://app/api/auth/forgot-password",
                path="/api/auth/forgot-password",
                resource_type="fetch",
                status=500,
                request_body='{"email": "someone@example.com"}',
            )
        ]
    )
    result = make_result(
        network=[NetworkSummary(method="POST", path="/api/auth/forgot-password", status=500)],
        expectations=[
            failed("network_status_range", "reset request succeeds",
                   "POST /api/auth/forgot-password -> 500",
                   target="POST /api/auth/forgot-password", value="2xx")
        ],
    )

    cause = analyse(project, analysis, result, observation).primary()

    assert cause.category == "server_error"
    assert cause.confidence is Confidence.POSSIBLE


def test_an_unprotected_route_that_rendered_is_confirmed(project, analysis) -> None:
    result = make_result(
        final_url="http://localhost:5173/admin",
        expectations=[
            failed("url_not_matches", "admin is not served anonymously", "url is /admin",
                   target="/admin")
        ],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.category == "unguarded_route"
    assert cause.confidence is Confidence.CONFIRMED
    assert cause.sources[0].file == "src/App.tsx"


def test_a_guarded_route_that_let_someone_in_is_only_likely(project, analysis) -> None:
    """The guard exists, so why it passed is not established by this evidence."""
    result = make_result(
        final_url="http://localhost:5173/settings",
        expectations=[
            failed("url_not_matches", "settings is not served anonymously",
                   "url is /settings", target="/settings")
        ],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.category == "guard_ineffective"
    assert cause.confidence is Confidence.LIKELY


def test_a_request_that_never_left_points_at_the_handler(project, analysis) -> None:
    result = make_result(
        expectations=[
            failed("network_request_made", "the post is deleted",
                   "no request matching DELETE /api/posts/:id was made",
                   target="DELETE /api/posts/:id")
        ],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.category == "missing_request"
    # The graph walks back from the call to what should have triggered it.
    assert cause.sources[0].file == "src/pages/Posts.tsx"
    assert cause.confidence is Confidence.LIKELY


def test_a_handler_that_threw_before_sending_is_confirmed(project, analysis) -> None:
    result = make_result(
        console=[
            ConsoleSummary(
                level="pageerror",
                text="ReferenceError: selectedPost is not defined",
                stack=(
                    "ReferenceError\n"
                    "    at handleDelete (http://localhost:5173/src/pages/Posts.tsx:3:5)"
                ),
            )
        ],
        expectations=[
            failed("network_request_made", "the post is deleted",
                   "no request matching DELETE /api/posts/:id was made",
                   target="DELETE /api/posts/:id")
        ],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.confidence is Confidence.CONFIRMED
    assert cause.sources[0].file == "src/pages/Posts.tsx"
    assert any("threw before the request" in line for line in cause.explanation)


def test_a_missing_control_is_read_as_a_cascade_of_a_crash(project, analysis) -> None:
    result = make_result(
        outcome=Outcome.ERROR,
        steps=[
            StepResult(index=2, action="click", ok=False, error="could not find 'Sign out'")
        ],
        console=[
            ConsoleSummary(
                level="pageerror",
                text="TypeError: Cannot read properties of undefined",
                stack="TypeError\n    at Dashboard (http://localhost:5173/src/pages/Dashboard.tsx:3:23)",
            )
        ],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.category == "render_cascade"
    assert cause.confidence is Confidence.LIKELY
    assert cause.sources[0].file == "src/pages/Dashboard.tsx"


def test_a_control_absent_from_source_is_reported_as_such(project, analysis) -> None:
    result = make_result(
        outcome=Outcome.ERROR,
        steps=[
            StepResult(index=1, action="click", ok=False, error="could not find 'Export CSV'")
        ],
    )

    cause = analyse(project, analysis, result).primary()

    assert cause.category == "element_missing"
    assert "no control labelled 'Export CSV'" in cause.summary


# -- honesty --------------------------------------------------------------


def test_nothing_explainable_is_reported_as_unknown(project, analysis) -> None:
    result = make_result(
        expectations=[failed("response_time_under", "loads quickly", "took 6100ms")]
    )

    analysis_result = analyse(project, analysis, result)
    cause = analysis_result.primary()

    assert cause.confidence is Confidence.UNKNOWN
    assert cause.category == "unknown"
    assert not cause.is_claim
    assert not cause.sources


def test_without_an_analysis_no_source_claim_is_made(project) -> None:
    result = make_result(
        network=[NetworkSummary(method="PUT", path="/api/profile", status=405)],
        expectations=[
            failed("network_status_range", "update succeeds", "PUT /api/profile -> 405",
                   target="PUT /api/profile", value="2xx")
        ],
    )

    outcome = RootCauseAnalyzer(project, None).analyse(result)
    cause = outcome.primary()

    assert not outcome.analysis_available
    assert cause.confidence is Confidence.UNKNOWN
    assert any("webqa scan" in line for line in cause.explanation)


def test_a_passing_result_yields_no_signals_and_no_causes(project, analysis) -> None:
    result = make_result(outcome=Outcome.PASSED)

    outcome = analyse(project, analysis, result)

    assert outcome.signals == []
    assert outcome.causes == []
    assert outcome.primary() is None
