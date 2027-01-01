"""Deterministic test generation from a project analysis.

Every test here is derived from something the analyzer actually found. If the
application has no register form, no register test is produced. Each test
carries `source_refs` and a `rationale` so a developer can check the reasoning
rather than trust it.

The optional planning layer in ``webqa.agent.planner``
adds to what this produces; it never replaces it.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime

from webqa.analyzer.models import (
    ApiCall,
    ApiEndpoint,
    Component,
    Confidence,
    Form,
    FormField,
    InteractiveElement,
    ProjectAnalysis,
    Route,
    SourceRef,
)
from webqa.tests.data import value_for_field
from webqa.tests.models import (
    ActionType,
    Expectation,
    ExpectationKind,
    Precondition,
    Priority,
    SelectorHint,
    TestCase,
    TestCategory,
    TestPlan,
    TestStep,
)

#: Text that commonly marks a visible error state in a UI.
ERROR_TEXT_HINTS = (
    r"error|invalid|required|failed|incorrect|must be|cannot|can't|unable|"
    r"try again|do(?:es)? not match|don't match|mismatch|too short|too long|"
    r"already (?:exists|taken|registered)|not allowed|denied|wrong"
)

#: How long a loading state may persist before it counts as a defect.
LOADING_BUDGET_MS = 3000

#: Flows whose happy path needs a token delivered outside the browser.
OUT_OF_BAND_FLOWS = frozenset({"reset_password", "verify_email"})

CONFIRM_FIELD_RE = re.compile(r"confirm|repeat|verify|again", re.IGNORECASE)
ADMIN_RE = re.compile(r"/admin\b", re.IGNORECASE)


class TestGenerator:
    """Builds a :class:`TestPlan` from a :class:`ProjectAnalysis`."""

    def __init__(self, analysis: ProjectAnalysis, project_name: str | None = None) -> None:
        self.analysis = analysis
        self.project_name = project_name or analysis.project_name
        self._notes: list[str] = []
        self._counter = 0
        #: API calls already asserted on, so error-handling tests do not repeat them.
        self._covered_calls: set[str] = set()

    # -- public -----------------------------------------------------------

    def generate(self) -> TestPlan:
        tests: list[TestCase] = []
        tests += self._authentication_tests()
        tests += self._authorization_tests()
        tests += self._functional_tests()
        tests += self._validation_tests()
        tests += self._error_handling_tests()
        tests += self._ui_tests()

        plan = TestPlan(
            project_name=self.project_name,
            generated_at=datetime.now(UTC).isoformat(),
            analysis_fingerprint=fingerprint(self.analysis),
            generator="deterministic",
            tests=tests,
            notes=self._notes,
        )
        plan.sort()
        plan.renumber()
        return plan

    # -- helpers -----------------------------------------------------------

    def _next_id(self) -> str:
        self._counter += 1
        return f"TEST-{self._counter:03d}"

    def _note(self, message: str) -> None:
        if message not in self._notes:
            self._notes.append(message)

    def _form_for_route(self, path: str) -> Form | None:
        """The form reachable at a route, preferring a real <form> element."""
        candidates = [f for f in self.analysis.forms if path in f.routes]
        if not candidates:
            route = self.analysis.route_by_path(path)
            if route and route.component:
                candidates = [f for f in self.analysis.forms if f.component == route.component]
        if not candidates:
            return None
        candidates.sort(key=lambda f: (f.declaration != "form-element", -len(f.fields)))
        return candidates[0]

    def _route_for_flow(self, kind: str) -> str | None:
        for flow in self.analysis.auth_flows:
            if flow.kind == kind and flow.route:
                return flow.route
        return None

    def _calls_for_form(self, form: Form) -> list[ApiCall]:
        return [
            call
            for call in self.analysis.api_calls
            if call.id in form.api_call_ids and call.url_confidence is not Confidence.UNKNOWN
        ]

    def _submit_expectations(
        self, calls: list[ApiCall], methods: set[str] | None = None
    ) -> list[Expectation]:
        """Expect each write request the form performs to succeed."""
        expectations: list[Expectation] = []
        for call in calls:
            if methods and call.method not in methods:
                continue
            self._covered_calls.add(call.id)
            expectations.append(
                Expectation(
                    kind=ExpectationKind.NETWORK_STATUS_RANGE,
                    target=f"{call.method} {call.url_template}",
                    value="2xx",
                    description=f"{call.method} {call.url_template} succeeds",
                )
            )
        return expectations

    def _fill_steps(
        self, form: Form, overrides: dict[str, str] | None = None, skip: set[str] | None = None
    ) -> list[TestStep]:
        """One fill/select/check step per field, using safe generated data."""
        steps: list[TestStep] = []
        overrides = overrides or {}
        skip = skip or set()

        for field in form.fields:
            key = field.name or field.accessible_name
            if not key or key in skip:
                continue
            action, value = _action_for_field(field)
            if key in overrides:
                value = overrides[key]
            if action is ActionType.CHECK and key in overrides:
                action = ActionType.FILL
            steps.append(
                TestStep(
                    action=action,
                    target=field.accessible_name or key,
                    value=value,
                    selector=selector_for_field(field),
                    description=f"Enter {field.accessible_name or key}",
                )
            )
        return steps

    def _submit_step(self, form: Form) -> TestStep:
        label = form.submit_label or "Submit"
        return TestStep(
            action=ActionType.CLICK,
            target=label,
            selector=SelectorHint(role="button", name=label),
            description=f"Click {label}",
        )

    def _auth_form_ids(self) -> set[str]:
        """Forms already covered by an authentication test.

        Matched by component rather than by route, because a login page is
        often mounted at more than one path (`/` and `/login`).
        """
        components: set[str] = set()
        for kind in (
            "login",
            "register",
            "forgot_password",
            "reset_password",
            "change_password",
        ):
            route_path = self._route_for_flow(kind)
            if not route_path:
                continue
            route = self.analysis.route_by_path(route_path)
            if route and route.component:
                components.add(route.component)

        return {
            form.id
            for form in self.analysis.forms
            if form.component and form.component in components
        }

    def _sources(self, *items) -> list[SourceRef]:
        refs: list[SourceRef] = []
        for item in items:
            if item is None:
                continue
            ref = getattr(item, "source", None)
            if isinstance(ref, SourceRef):
                refs.append(ref)
        return refs

    # -- authentication ----------------------------------------------------

    def _authentication_tests(self) -> list[TestCase]:
        tests: list[TestCase] = []
        login_route = self._route_for_flow("login")

        if login_route:
            form = self._form_for_route(login_route)
            if form:
                tests.append(self._login_test(login_route, form))
                tests.append(self._invalid_credentials_test(login_route, form))
            else:
                self._note(
                    f"A login route ({login_route}) was found but no form on it, "
                    "so no login test was generated."
                )

        register_route = self._route_for_flow("register")
        if register_route:
            form = self._form_for_route(register_route)
            if form:
                tests.append(self._register_test(register_route, form))

        for kind, name, priority in (
            ("forgot_password", "Forgot password", Priority.HIGH),
            ("reset_password", "Reset password", Priority.MEDIUM),
            ("change_password", "Change password", Priority.MEDIUM),
        ):
            route = self._route_for_flow(kind)
            if not route:
                continue
            form = self._form_for_route(route)
            if not form:
                self._note(f"{name}: route {route} has no detectable form.")
                continue
            tests.append(self._simple_form_flow_test(kind, name, priority, route, form))

        logout = self._logout_test()
        if logout:
            tests.append(logout)

        return tests

    def _login_test(self, route: str, form: Form) -> TestCase:
        calls = self._calls_for_form(form)
        expectations = self._submit_expectations(calls, {"POST", "PUT"})
        expectations.append(
            Expectation(
                kind=ExpectationKind.URL_NOT_MATCHES,
                target=route,
                description="The browser leaves the login page after signing in",
            )
        )
        expectations.append(
            Expectation(
                kind=ExpectationKind.NO_CONSOLE_ERRORS,
                description="Signing in logs no console errors",
                soft=True,
            )
        )
        if self._session_storage_key():
            expectations.append(
                Expectation(
                    kind=ExpectationKind.STORAGE_HAS,
                    target=self._session_storage_key(),
                    description="A session is stored after signing in",
                )
            )

        steps = [
            TestStep(action=ActionType.CLEAR_SESSION, description="Start signed out"),
            TestStep(action=ActionType.NAVIGATE, target=route, description=f"Open {route}"),
        ]
        steps += self._fill_steps(
            form,
            overrides=_credential_overrides(form, "{{test_email}}", "{{test_password}}"),
        )
        steps.append(self._submit_step(form))

        return TestCase(
            id=self._next_id(),
            name="Login",
            category=TestCategory.AUTHENTICATION,
            priority=Priority.CRITICAL,
            description="Sign in with the configured test credentials.",
            preconditions=[Precondition(kind="signed_out")],
            steps=steps,
            expected=expectations,
            source_refs=self._sources(form, *calls),
            rationale=(
                f"A login route ({route}) renders a form with "
                f"{len(form.fields)} field(s) submitting to "
                f"{_describe_calls(calls)}."
            ),
            confidence=Confidence.CONFIRMED,
            requires_credentials=True,
            workflow_id="wf:auth:login",
            tags=["auth", "smoke"],
        )

    def _invalid_credentials_test(self, route: str, form: Form) -> TestCase:
        calls = self._calls_for_form(form)
        expectations: list[Expectation] = [
            Expectation(
                kind=ExpectationKind.URL_MATCHES,
                target=route,
                description="The browser stays on the login page",
            ),
            Expectation(
                kind=ExpectationKind.TEXT_VISIBLE,
                target=ERROR_TEXT_HINTS,
                description="An error message is shown",
            ),
        ]
        for call in calls:
            if call.method in {"POST", "PUT"}:
                expectations.append(
                    Expectation(
                        kind=ExpectationKind.NETWORK_STATUS,
                        target=f"{call.method} {call.url_template}",
                        value="401",
                        description=f"{call.method} {call.url_template} is rejected with 401",
                        soft=True,
                    )
                )
        if self._session_storage_key():
            expectations.append(
                Expectation(
                    kind=ExpectationKind.STORAGE_LACKS,
                    target=self._session_storage_key(),
                    description="No session is created",
                )
            )

        steps = [
            TestStep(action=ActionType.CLEAR_SESSION, description="Start signed out"),
            TestStep(action=ActionType.NAVIGATE, target=route, description=f"Open {route}"),
        ]
        steps += self._fill_steps(
            form,
            overrides=_credential_overrides(
                form, "{{random_email}}", "{{random_password}}"
            ),
        )
        steps.append(self._submit_step(form))

        return TestCase(
            id=self._next_id(),
            name="Invalid credentials",
            category=TestCategory.AUTHENTICATION,
            priority=Priority.HIGH,
            description="Signing in with credentials that do not exist is refused.",
            preconditions=[Precondition(kind="signed_out")],
            steps=steps,
            expected=expectations,
            source_refs=self._sources(form, *calls),
            rationale="A login form exists, so its rejection path is worth verifying.",
            confidence=Confidence.CONFIRMED,
            workflow_id="wf:auth:login",
            tags=["auth", "negative"],
        )

    def _register_test(self, route: str, form: Form) -> TestCase:
        calls = self._calls_for_form(form)
        steps = [
            TestStep(action=ActionType.CLEAR_SESSION, description="Start signed out"),
            TestStep(action=ActionType.NAVIGATE, target=route, description=f"Open {route}"),
        ]
        steps += self._fill_steps(form, overrides=_matching_password_overrides(form))
        steps.append(self._submit_step(form))

        expectations = self._submit_expectations(calls, {"POST", "PUT"})
        expectations.append(
            Expectation(
                kind=ExpectationKind.URL_NOT_MATCHES,
                target=route,
                description="The browser leaves the register page after signing up",
            )
        )
        expectations.append(
            Expectation(
                kind=ExpectationKind.NO_CONSOLE_ERRORS,
                description="Registering logs no console errors",
                soft=True,
            )
        )

        return TestCase(
            id=self._next_id(),
            name="Create account",
            category=TestCategory.AUTHENTICATION,
            priority=Priority.HIGH,
            description="Register a new account with generated, safe test data.",
            preconditions=[Precondition(kind="signed_out")],
            steps=steps,
            expected=expectations,
            source_refs=self._sources(form, *calls),
            rationale=(
                f"A register route ({route}) renders a form with {len(form.fields)} field(s)."
            ),
            confidence=Confidence.CONFIRMED,
            destructive=True,
            workflow_id="wf:auth:register",
            tags=["auth"],
        )

    def _simple_form_flow_test(
        self, kind: str, name: str, priority: Priority, route: str, form: Form
    ) -> TestCase:
        calls = self._calls_for_form(form)
        needs_auth = kind == "change_password"

        steps: list[TestStep] = []
        preconditions: list[Precondition] = []
        if needs_auth:
            preconditions.append(Precondition(kind="authenticated", account="test_user"))
            steps.append(
                TestStep(
                    action=ActionType.LOGIN_AS, target="test_user", description="Sign in first"
                )
            )
        else:
            preconditions.append(Precondition(kind="signed_out"))
            steps.append(TestStep(action=ActionType.CLEAR_SESSION, description="Start signed out"))

        steps.append(
            TestStep(action=ActionType.NAVIGATE, target=route, description=f"Open {route}")
        )
        if kind in OUT_OF_BAND_FLOWS:
            # The happy path needs a token delivered by email. WebQA cannot
            # obtain one, so this records a precondition it cannot meet and is
            # skipped at run time, rather than failing and being mistaken for
            # an application defect.
            preconditions.append(
                Precondition(
                    kind="out_of_band",
                    detail=f"a {kind.replace('_', ' ')} token delivered outside the browser",
                )
            )

        overrides = _matching_password_overrides(form)
        if kind in {"forgot_password"}:
            overrides.update(_credential_overrides(form, "{{test_email}}", None))
        steps += self._fill_steps(form, overrides=overrides)
        steps.append(self._submit_step(form))

        expectations = self._submit_expectations(calls, {"POST", "PUT", "PATCH"})
        expectations.append(
            Expectation(
                kind=ExpectationKind.TEXT_NOT_VISIBLE,
                target=ERROR_TEXT_HINTS,
                description="No error message is shown",
            )
        )
        expectations.append(
            Expectation(
                kind=ExpectationKind.NO_CONSOLE_ERRORS,
                description="The flow logs no console errors",
                soft=True,
            )
        )

        return TestCase(
            id=self._next_id(),
            name=name,
            category=TestCategory.AUTHENTICATION,
            priority=priority,
            description=f"Complete the {name.lower()} flow and confirm the request succeeds.",
            preconditions=preconditions,
            steps=steps,
            expected=expectations,
            source_refs=self._sources(form, *calls),
            rationale=(
                f"A {kind.replace('_', ' ')} route ({route}) renders a form submitting to "
                f"{_describe_calls(calls)}."
            ),
            confidence=Confidence.CONFIRMED,
            destructive=kind in {"reset_password", "change_password"},
            requires_credentials=needs_auth,
            workflow_id=f"wf:auth:{kind}",
            tags=["auth"],
        )

    def _logout_test(self) -> TestCase | None:
        element = next(
            (
                e
                for e in self.analysis.elements
                if e.label and re.search(r"log\s?out|sign\s?out", e.label, re.IGNORECASE)
            ),
            None,
        )
        calls = [
            c
            for c in self.analysis.api_calls
            if re.search(r"log[-_]?out|sign[-_]?out", c.url_template, re.IGNORECASE)
        ]
        if element is None and not calls:
            return None
        if element is None:
            self._note(
                "A logout endpoint exists but no control labelled 'log out' was found, "
                "so the logout test was not generated."
            )
            return None

        storage_key = self._session_storage_key()
        expectations: list[Expectation] = [
            Expectation(
                kind=ExpectationKind.NO_CONSOLE_ERRORS,
                description="Signing out logs no console errors",
                soft=True,
            )
        ]
        if storage_key:
            expectations.append(
                Expectation(
                    kind=ExpectationKind.STORAGE_LACKS,
                    target=storage_key,
                    description="The stored session is cleared",
                )
            )
        expectations += self._submit_expectations(calls, {"POST", "DELETE", "GET"})

        return TestCase(
            id=self._next_id(),
            name="Logout",
            category=TestCategory.AUTHENTICATION,
            priority=Priority.HIGH,
            description="Sign out and confirm the session is discarded.",
            preconditions=[Precondition(kind="authenticated", account="test_user")],
            steps=[
                TestStep(action=ActionType.LOGIN_AS, target="test_user", description="Sign in"),
                TestStep(
                    action=ActionType.CLICK,
                    target=element.label,
                    selector=SelectorHint(role="button", name=element.label),
                    description=f"Click {element.label}",
                ),
            ],
            expected=expectations,
            source_refs=self._sources(element, *calls),
            rationale=f"A control labelled '{element.label}' was found at {element.source}.",
            confidence=Confidence.CONFIRMED,
            requires_credentials=True,
            workflow_id="wf:auth:logout",
            tags=["auth"],
        )

    def _component_for_flow(self, kind: str) -> str | None:
        route_path = self._route_for_flow(kind)
        if not route_path:
            return None
        route = self.analysis.route_by_path(route_path)
        return route.component if route else None

    def _session_storage_key(self) -> str | None:
        """The web-storage key the app uses for its session, if it uses one."""
        for flow in self.analysis.auth_flows:
            if flow.kind != "session":
                continue
            for evidence in flow.evidence:
                match = re.search(r"stores '([^']+)' in web storage", evidence)
                if match:
                    return match.group(1)
        return None

    # -- authorization -----------------------------------------------------

    def _authorization_tests(self) -> list[TestCase]:
        tests: list[TestCase] = []
        protected = [r for r in self.analysis.routes if r.is_protected]
        login_route = self._route_for_flow("login") or "/login"

        for route in protected:
            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"Unauthenticated access to {route.path}",
                    category=TestCategory.AUTHORIZATION,
                    priority=Priority.CRITICAL,
                    description=(
                        f"Visiting {route.path} while signed out must not render the page."
                    ),
                    preconditions=[Precondition(kind="signed_out")],
                    steps=[
                        TestStep(action=ActionType.CLEAR_SESSION, description="Start signed out"),
                        TestStep(
                            action=ActionType.NAVIGATE,
                            target=route.path,
                            description=f"Open {route.path}",
                        ),
                        TestStep(action=ActionType.WAIT, timeout_ms=1500, description="Settle"),
                    ],
                    expected=[
                        Expectation(
                            kind=ExpectationKind.URL_NOT_MATCHES,
                            target=route.path,
                            description=f"The browser does not stay on {route.path}",
                        ),
                        Expectation(
                            kind=ExpectationKind.URL_MATCHES,
                            target=login_route,
                            description=f"The visitor is sent to {login_route}",
                            soft=True,
                        ),
                    ],
                    source_refs=[route.source],
                    rationale=f"{route.path}: {route.protection_evidence or 'guarded route'}.",
                    confidence=Confidence.CONFIRMED,
                    workflow_id="wf:authz:unauthenticated",
                    tags=["authz"],
                )
            )

        # Admin routes that carry no guard are exactly the interesting case.
        for route in self.analysis.routes:
            if not ADMIN_RE.search(route.path):
                continue
            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"Anonymous access to admin route {route.path}",
                    category=TestCategory.AUTHORIZATION,
                    priority=Priority.CRITICAL,
                    description=(
                        f"An admin area must refuse a visitor with no session. "
                        f"Static analysis found {route.path} "
                        f"{'guarded' if route.is_protected else 'with no route guard'}."
                    ),
                    preconditions=[Precondition(kind="signed_out")],
                    steps=[
                        TestStep(action=ActionType.CLEAR_SESSION, description="Start signed out"),
                        TestStep(
                            action=ActionType.NAVIGATE,
                            target=route.path,
                            description=f"Open {route.path}",
                        ),
                        TestStep(action=ActionType.WAIT, timeout_ms=1500, description="Settle"),
                        TestStep(
                            action=ActionType.INSPECT_DOM,
                            description="Capture what rendered",
                        ),
                    ],
                    expected=[
                        Expectation(
                            kind=ExpectationKind.URL_NOT_MATCHES,
                            target=route.path,
                            description="The admin page is not served to an anonymous visitor",
                        )
                    ],
                    source_refs=[route.source],
                    rationale=(
                        f"{route.path} is an admin route and "
                        + (
                            "is guarded, so the guard should be verified."
                            if route.is_protected
                            else "has no route guard in source, so it may be publicly reachable."
                        )
                    ),
                    confidence=Confidence.CONFIRMED,
                    workflow_id="wf:authz:admin",
                    tags=["authz", "admin"],
                )
            )

        for endpoint in self.analysis.endpoints:
            if not ADMIN_RE.search(endpoint.path) or endpoint.method != "GET":
                continue
            if endpoint.auth_required:
                continue
            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"Admin API {endpoint.path} requires authentication",
                    category=TestCategory.AUTHORIZATION,
                    priority=Priority.CRITICAL,
                    description=(
                        f"{endpoint.method} {endpoint.path} has no authentication check in "
                        "source. Confirm in the browser whether it really is open."
                    ),
                    preconditions=[Precondition(kind="signed_out")],
                    steps=[
                        TestStep(action=ActionType.CLEAR_SESSION, description="Start signed out"),
                        TestStep(
                            action=ActionType.NAVIGATE,
                            target=_route_for_endpoint(endpoint, self.analysis) or endpoint.path,
                            description="Open the page that calls this endpoint",
                        ),
                        TestStep(action=ActionType.WAIT, timeout_ms=2000, description="Settle"),
                        TestStep(action=ActionType.INSPECT_NETWORK, description="Capture requests"),
                    ],
                    expected=[
                        Expectation(
                            kind=ExpectationKind.NETWORK_STATUS,
                            target=f"{endpoint.method} {endpoint.path}",
                            value="401",
                            description="An unauthenticated call is refused with 401",
                        )
                    ],
                    source_refs=[endpoint.source],
                    rationale=(
                        f"{endpoint.framework} route {endpoint.method} {endpoint.path} has no "
                        "detected auth middleware or guard."
                    ),
                    confidence=Confidence.LIKELY,
                    workflow_id="wf:authz:admin",
                    tags=["authz", "admin", "api"],
                )
            )

        return tests

    # -- functional --------------------------------------------------------

    def _functional_tests(self) -> list[TestCase]:
        tests: list[TestCase] = []
        auth_form_ids = self._auth_form_ids()

        for form in self.analysis.forms:
            route = form.routes[0] if form.routes else None
            if route is None or form.id in auth_form_ids:
                continue
            calls = self._calls_for_form(form)
            write_calls = [c for c in calls if c.method in {"POST", "PUT", "PATCH"}]
            if not write_calls:
                continue

            needs_auth = _route_is_protected(route, self.analysis)
            steps: list[TestStep] = []
            preconditions: list[Precondition] = []
            if needs_auth:
                preconditions.append(Precondition(kind="authenticated", account="test_user"))
                steps.append(
                    TestStep(action=ActionType.LOGIN_AS, target="test_user", description="Sign in")
                )
            steps.append(
                TestStep(action=ActionType.NAVIGATE, target=route, description=f"Open {route}")
            )
            steps += self._fill_steps(form, overrides=_matching_password_overrides(form))
            steps.append(self._submit_step(form))
            steps.append(TestStep(action=ActionType.WAIT, timeout_ms=1500, description="Settle"))

            verb = "Create" if any(c.method == "POST" for c in write_calls) else "Update"
            label = form.submit_label or form.component or route

            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"{verb} via {label}",
                    category=TestCategory.FUNCTIONAL,
                    priority=Priority.HIGH,
                    description=f"Submit the {label} form and confirm the request succeeds.",
                    preconditions=preconditions,
                    steps=steps,
                    expected=self._submit_expectations(write_calls)
                    + [
                        Expectation(
                            kind=ExpectationKind.TEXT_NOT_VISIBLE,
                            target=ERROR_TEXT_HINTS,
                            description="No error message is shown",
                        ),
                        Expectation(
                            kind=ExpectationKind.NO_CONSOLE_ERRORS,
                            description="Submitting logs no console errors",
                            soft=True,
                        ),
                    ],
                    source_refs=self._sources(form, *write_calls),
                    rationale=(
                        f"Form at {form.source} submits "
                        f"{', '.join(f'{c.method} {c.url_template}' for c in write_calls)}."
                    ),
                    confidence=form.confidence,
                    destructive=True,
                    requires_credentials=needs_auth,
                    tags=["crud"],
                )
            )

            if form.has_file_upload:
                self._note(
                    f"Form at {form.source} accepts a file upload; the generated test uploads "
                    "a generated fixture file."
                )

        read_tests = self._read_tests()
        tests += read_tests
        tests += self._signed_in_page_tests({t.name for t in read_tests})
        tests += self._delete_tests()
        tests += self._explore_tests()
        return tests

    def _read_tests(self) -> list[TestCase]:
        """One test per route that loads data when it renders."""
        tests: list[TestCase] = []
        for route in self.analysis.routes:
            if route.path.endswith("*") or not route.component:
                continue
            calls = _mount_calls_for_route(route, self.analysis)
            if not calls:
                continue

            needs_auth = route.is_protected
            steps: list[TestStep] = []
            preconditions: list[Precondition] = []
            if needs_auth:
                preconditions.append(Precondition(kind="authenticated", account="test_user"))
                steps.append(
                    TestStep(action=ActionType.LOGIN_AS, target="test_user", description="Sign in")
                )
            steps += [
                TestStep(
                    action=ActionType.NAVIGATE,
                    target=_concrete_path(route.path),
                    description=f"Open {route.path}",
                ),
                TestStep(action=ActionType.WAIT, timeout_ms=2000, description="Let data load"),
                TestStep(action=ActionType.INSPECT_NETWORK, description="Capture requests"),
            ]

            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"Load {route.path}",
                    category=TestCategory.FUNCTIONAL,
                    priority=Priority.HIGH,
                    description=f"Open {route.path} and confirm its data loads successfully.",
                    preconditions=preconditions,
                    steps=steps,
                    expected=self._submit_expectations(calls)
                    + [
                        Expectation(
                            kind=ExpectationKind.NO_CONSOLE_ERRORS,
                            description="The page logs no console errors",
                        )
                    ],
                    source_refs=[route.source] + [c.source for c in calls],
                    rationale=(
                        f"{route.component} fetches "
                        f"{', '.join(f'{c.method} {c.url_template}' for c in calls)} on mount."
                    ),
                    confidence=Confidence.CONFIRMED,
                    requires_credentials=needs_auth,
                    tags=["crud", "read"],
                )
            )
        return tests

    def _signed_in_page_tests(self, covered: set[str]) -> list[TestCase]:
        """Open each protected page as a signed-in user.

        For pages whose requests could not be traced in the source. Nothing is
        submitted, so these are safe against real data.
        """
        if not self._route_for_flow("login"):
            return []
        tests: list[TestCase] = []
        for route in self.analysis.routes:
            if not route.is_protected or route.path.endswith("*") or ":" in route.path:
                continue
            if f"Load {route.path}" in covered:
                continue
            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"Open {route.path} signed in",
                    category=TestCategory.FUNCTIONAL,
                    priority=Priority.HIGH,
                    description=f"A signed-in user can open {route.path} and its data loads.",
                    preconditions=[Precondition(kind="authenticated", account="test_user")],
                    steps=[
                        TestStep(
                            action=ActionType.LOGIN_AS, target="test_user", description="Sign in"
                        ),
                        TestStep(
                            action=ActionType.NAVIGATE,
                            target=route.path,
                            description=f"Open {route.path}",
                        ),
                        TestStep(
                            action=ActionType.WAIT, timeout_ms=2000, description="Let data load"
                        ),
                    ],
                    expected=[
                        Expectation(
                            kind=ExpectationKind.URL_MATCHES,
                            target=route.path,
                            description=f"The browser stays on {route.path}",
                        ),
                        Expectation(
                            kind=ExpectationKind.NO_FAILED_REQUESTS,
                            description="Every request the page makes succeeds",
                        ),
                        Expectation(
                            kind=ExpectationKind.NO_CONSOLE_ERRORS,
                            description="The page logs no console errors",
                        ),
                    ],
                    source_refs=[route.source],
                    rationale=f"{route.path} needs a session, so it is opened with one.",
                    confidence=Confidence.CONFIRMED,
                    requires_credentials=True,
                    tags=["read", "signed-in"],
                )
            )
        return tests

    def _explore_tests(self) -> list[TestCase]:
        """Use every control on each page, traced in the source or not.

        Not marked destructive: what may be changed is enforced while it runs,
        in the browser's network layer, and by default that is nothing.
        """
        can_sign_in = self._route_for_flow("login") is not None
        flows = {flow.route for flow in self.analysis.auth_flows if flow.kind in _SIGN_IN_FLOWS}
        tests: list[TestCase] = []
        seen: set[str] = set()
        for route in self.analysis.routes:
            path = route.path
            if not route.component or re.search(r"[*:\[]", path) or path in seen:
                continue
            if path in flows or (route.is_protected and not can_sign_in):
                continue
            seen.add(path)
            steps = [TestStep(action=ActionType.EXPLORE, target=path,
                              description=f"Use every control on {path}")]
            if route.is_protected:
                steps.insert(0, TestStep(
                    action=ActionType.LOGIN_AS, target="test_user", description="Sign in"
                ))
            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"Every button and action on {path}",
                    category=TestCategory.FUNCTIONAL,
                    priority=Priority.MEDIUM,
                    description=(
                        f"Open {path}, then press every button, open every dialog, and fill in "
                        "and submit every form on it. Requests that change data are held back "
                        "unless changes are allowed."
                    ),
                    preconditions=[Precondition(kind="authenticated", account="test_user")]
                    if route.is_protected
                    else [],
                    steps=steps,
                    expected=[
                        Expectation(
                            kind=ExpectationKind.CONTROLS_WORK,
                            description=f"Every control on {path} works",
                        )
                    ],
                    source_refs=[route.source],
                    rationale=f"{route.component} is a page; everything on it should work.",
                    confidence=Confidence.CONFIRMED,
                    requires_credentials=route.is_protected,
                    tags=["explore"],
                )
            )
        return tests

    def _delete_tests(self) -> list[TestCase]:
        tests: list[TestCase] = []
        for call in self.analysis.api_calls:
            if call.method != "DELETE" or call.url_confidence is Confidence.UNKNOWN:
                continue
            element = _element_triggering_call(call, self.analysis)
            if element is None:
                self._note(
                    "Some DELETE requests could not be traced to a button in the source. "
                    "The \"Every button and action\" tests find those buttons in the browser."
                )
                continue
            route = _route_for_element(element, self.analysis)
            if route is None:
                continue

            needs_auth = _route_is_protected(route, self.analysis)
            steps: list[TestStep] = []
            preconditions: list[Precondition] = []
            if needs_auth:
                preconditions.append(Precondition(kind="authenticated", account="test_user"))
                steps.append(
                    TestStep(action=ActionType.LOGIN_AS, target="test_user", description="Sign in")
                )
            steps += [
                TestStep(action=ActionType.NAVIGATE, target=route, description=f"Open {route}"),
                TestStep(action=ActionType.WAIT, timeout_ms=2000, description="Let the list load"),
                TestStep(
                    action=ActionType.CLICK,
                    target=element.label or "Delete",
                    selector=selector_for_element(element),
                    description=f"Click {element.label or 'Delete'}",
                ),
                TestStep(action=ActionType.WAIT, timeout_ms=1500, description="Settle"),
            ]

            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"Delete via {element.label or 'control'}",
                    category=TestCategory.FUNCTIONAL,
                    priority=Priority.MEDIUM,
                    description=(
                        f"Clicking {element.label or 'the delete control'} must issue "
                        f"{call.method} {call.url_template} and succeed."
                    ),
                    preconditions=preconditions,
                    steps=steps,
                    expected=[
                        Expectation(
                            kind=ExpectationKind.NETWORK_REQUEST_MADE,
                            target=f"{call.method} {call.url_template}",
                            description="The delete request is actually sent",
                        ),
                        Expectation(
                            kind=ExpectationKind.NETWORK_STATUS_RANGE,
                            target=f"{call.method} {call.url_template}",
                            value="2xx",
                            description="The delete request succeeds",
                        ),
                        Expectation(
                            kind=ExpectationKind.NO_CONSOLE_ERRORS,
                            description="Deleting logs no console errors",
                        ),
                    ],
                    source_refs=[element.source, call.source],
                    rationale=(
                        f"Control at {element.source} is traced through the dependency graph to "
                        f"{call.method} {call.url_template}."
                    ),
                    confidence=Confidence.CONFIRMED,
                    destructive=True,
                    requires_credentials=needs_auth,
                    tags=["crud", "delete"],
                )
            )
        return tests

    # -- validation --------------------------------------------------------

    def _validation_tests(self) -> list[TestCase]:
        tests: list[TestCase] = []
        login_component = self._component_for_flow("login")

        for form in self.analysis.forms:
            route = form.routes[0] if form.routes else None
            if route is None:
                continue
            if _mixes_page_controls(form):
                self._note(
                    f"{form.component or route} ({form.source}) mixes a search box with other "
                    "inputs and has no <form>, so which fields belong together is unknown. "
                    "No validation test was generated."
                )
                continue
            label = form.submit_label or form.component or route
            # A sign-in form checks credentials, not password strength.
            is_login_form = bool(login_component) and form.component == login_component

            required = [f for f in form.fields if f.validation.required]
            if required:
                tests.append(self._empty_fields_test(route, form, label, required))

            email_field = next((f for f in form.fields if f.input_type == "email"), None)
            if email_field:
                tests.append(self._invalid_email_test(route, form, label, email_field))

            password_fields = [f for f in form.fields if f.input_type == "password"]
            confirm = next(
                (f for f in password_fields if CONFIRM_FIELD_RE.search(f.name or f.label or "")),
                None,
            )
            primary = next((f for f in password_fields if f is not confirm), None)
            if confirm is not None and primary is not None and not is_login_form:
                tests.append(self._password_mismatch_test(route, form, label, primary, confirm))
            if primary is not None and primary.validation.min_length and not is_login_form:
                tests.append(self._weak_password_test(route, form, label, primary))
        return tests

    def _validation_shell(
        self, route: str, form: Form, overrides: dict[str, str], skip: set[str] | None = None
    ) -> list[TestStep]:
        needs_auth = _route_is_protected(route, self.analysis)
        steps: list[TestStep] = []
        if needs_auth:
            steps.append(
                TestStep(action=ActionType.LOGIN_AS, target="test_user", description="Sign in")
            )
        steps.append(
            TestStep(action=ActionType.NAVIGATE, target=route, description=f"Open {route}")
        )
        steps += self._fill_steps(form, overrides=overrides, skip=skip)
        steps.append(self._submit_step(form))
        steps.append(TestStep(action=ActionType.WAIT, timeout_ms=1000, description="Settle"))
        return steps

    def _refusal_expectations(self, route: str, form: Form) -> list[Expectation]:
        """A refused submission stays put and says why."""
        expectations = [
            Expectation(
                kind=ExpectationKind.URL_MATCHES,
                target=route,
                description="The browser stays on the form",
            ),
            Expectation(
                kind=ExpectationKind.NO_FAILED_REQUESTS,
                description="No server error is triggered by invalid input",
                soft=True,
            ),
        ]
        for call in self._calls_for_form(form):
            if call.method in {"POST", "PUT", "PATCH"}:
                expectations.append(
                    Expectation(
                        kind=ExpectationKind.NETWORK_STATUS_RANGE,
                        target=f"{call.method} {call.url_template}",
                        value="4xx",
                        description=(
                            f"If the request is sent at all, {call.method} "
                            f"{call.url_template} is refused by the server"
                        ),
                        soft=True,
                    )
                )
        return expectations

    def _empty_fields_test(
        self, route: str, form: Form, label: str, required: list[FormField]
    ) -> TestCase:
        names = [f.name or f.accessible_name or "" for f in required]
        return TestCase(
            id=self._next_id(),
            name=f"Empty required fields on {label}",
            category=TestCategory.VALIDATION,
            priority=Priority.HIGH,
            description=f"Submitting {label} with every required field empty must be refused.",
            preconditions=_preconditions_for(route, self.analysis),
            steps=self._validation_shell(route, form, overrides={}, skip=set(names)),
            expected=self._refusal_expectations(route, form),
            source_refs=[form.source] + [f.source for f in required if f.source],
            rationale=f"Required field(s): {', '.join(n for n in names if n)}.",
            confidence=form.confidence,
            requires_credentials=_route_is_protected(route, self.analysis),
            tags=["validation"],
        )

    def _invalid_email_test(
        self, route: str, form: Form, label: str, field: FormField
    ) -> TestCase:
        key = field.name or field.accessible_name or "email"
        return TestCase(
            id=self._next_id(),
            name=f"Invalid email on {label}",
            category=TestCategory.VALIDATION,
            priority=Priority.MEDIUM,
            description=f"A malformed email must be refused by {label}.",
            preconditions=_preconditions_for(route, self.analysis),
            steps=self._validation_shell(route, form, overrides={key: "{{invalid_email}}"}),
            expected=self._refusal_expectations(route, form),
            source_refs=[form.source] + ([field.source] if field.source else []),
            rationale=f"Field '{key}' is declared type=email.",
            confidence=form.confidence,
            requires_credentials=_route_is_protected(route, self.analysis),
            tags=["validation"],
        )

    def _weak_password_test(
        self, route: str, form: Form, label: str, field: FormField
    ) -> TestCase:
        key = field.name or field.accessible_name or "password"
        minimum = field.validation.min_length
        return TestCase(
            id=self._next_id(),
            name=f"Weak password on {label}",
            category=TestCategory.VALIDATION,
            priority=Priority.MEDIUM,
            description=(
                f"A password shorter than the declared minimum of {minimum} "
                f"characters must be refused."
            ),
            preconditions=_preconditions_for(route, self.analysis),
            steps=self._validation_shell(route, form, overrides={key: "{{weak_password}}"}),
            expected=self._refusal_expectations(route, form),
            source_refs=[form.source] + ([field.source] if field.source else []),
            rationale=f"Field '{key}' declares minLength={minimum}.",
            confidence=form.confidence,
            requires_credentials=_route_is_protected(route, self.analysis),
            tags=["validation"],
        )

    def _password_mismatch_test(
        self, route: str, form: Form, label: str, primary: FormField, confirm: FormField
    ) -> TestCase:
        primary_key = primary.name or primary.accessible_name or "password"
        confirm_key = confirm.name or confirm.accessible_name or "confirmPassword"
        return TestCase(
            id=self._next_id(),
            name=f"Password mismatch on {label}",
            category=TestCategory.VALIDATION,
            priority=Priority.HIGH,
            description=(
                f"'{primary_key}' and '{confirm_key}' differ, so {label} must refuse the "
                "submission and say why."
            ),
            preconditions=_preconditions_for(route, self.analysis),
            steps=self._validation_shell(
                route,
                form,
                overrides={
                    primary_key: "{{random_password}}",
                    confirm_key: "{{random_string}}",
                },
            ),
            expected=self._refusal_expectations(route, form)
            + [
                Expectation(
                    kind=ExpectationKind.TEXT_VISIBLE,
                    target=ERROR_TEXT_HINTS,
                    description="A validation message explains the mismatch",
                )
            ],
            source_refs=[form.source],
            rationale=(
                f"The form has a password field '{primary_key}' and a confirmation field "
                f"'{confirm_key}', so they must be compared."
            ),
            confidence=form.confidence,
            requires_credentials=_route_is_protected(route, self.analysis),
            tags=["validation"],
        )

    # -- error handling ----------------------------------------------------

    def _error_handling_tests(self) -> list[TestCase]:
        tests: list[TestCase] = []
        if self.analysis.routes:
            tests.append(self._not_found_test())
        tests += self._contract_mismatch_tests()
        tests += self._network_failure_tests()
        return tests

    def _not_found_test(self) -> TestCase:
        return TestCase(
            id=self._next_id(),
            name="Unknown route shows a not-found page",
            category=TestCategory.ERROR_HANDLING,
            priority=Priority.MEDIUM,
            description="A URL that matches no route must render a not-found page.",
            steps=[
                TestStep(
                    action=ActionType.NAVIGATE,
                    target="/webqa-nonexistent-route-check",
                    description="Open a URL that cannot exist",
                ),
                TestStep(action=ActionType.WAIT, timeout_ms=1000, description="Settle"),
            ],
            expected=[
                Expectation(
                    kind=ExpectationKind.TEXT_VISIBLE,
                    target="not found|404|does not exist|no such page",
                    description="A not-found message is shown",
                ),
                Expectation(
                    kind=ExpectationKind.NO_CONSOLE_ERRORS,
                    description="The not-found page logs no console errors",
                    soft=True,
                ),
            ],
            source_refs=[self.analysis.routes[0].source],
            rationale=(
                "The application defines client-side routes, so unmatched URLs must be handled."
            ),
            confidence=Confidence.LIKELY,
            tags=["errors"],
        )

    def _contract_mismatch_tests(self) -> list[TestCase]:
        """Client calls that no discovered backend route appears to serve.

        Only generated for calls no other test already exercises, so a real
        mismatch is reported once rather than echoed across categories.
        """
        if not self.analysis.endpoints:
            return []

        tests: list[TestCase] = []
        for call in self.analysis.api_calls:
            if call.id in self._covered_calls or call.url_confidence is Confidence.UNKNOWN:
                continue
            served = _serving_confidence(call, self.analysis)
            if served is Confidence.CONFIRMED:
                continue

            route = _route_for_call(call, self.analysis)
            if route is None:
                self._note(
                    f"{call.method} {call.url_template} has no confirmed backend route, but no "
                    "UI route reaches it, so no test could be generated."
                )
                continue

            detail = (
                "no backend route matches this method and path"
                if served is None
                else "the path matches a backend route but the HTTP method does not"
            )
            needs_auth = _route_is_protected(route, self.analysis)
            steps: list[TestStep] = []
            if needs_auth:
                steps.append(
                    TestStep(action=ActionType.LOGIN_AS, target="test_user", description="Sign in")
                )
            steps += [
                TestStep(
                    action=ActionType.NAVIGATE,
                    target=_concrete_path(route),
                    description=f"Open {route}",
                ),
                TestStep(action=ActionType.WAIT, timeout_ms=2000, description="Settle"),
                TestStep(action=ActionType.INSPECT_NETWORK, description="Capture requests"),
            ]

            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"{call.method} {call.url_template} matches the backend contract",
                    category=TestCategory.ERROR_HANDLING,
                    priority=Priority.HIGH,
                    description=(
                        f"Static analysis found that {detail}. Confirm in the browser whether "
                        "the request actually succeeds."
                    ),
                    preconditions=_preconditions_for(route, self.analysis),
                    steps=steps,
                    expected=[
                        Expectation(
                            kind=ExpectationKind.NETWORK_STATUS_RANGE,
                            target=f"{call.method} {call.url_template}",
                            value="2xx",
                            description="The request is served successfully",
                        )
                    ],
                    source_refs=[call.source],
                    rationale=f"{call.method} {call.url_template} at {call.source}: {detail}.",
                    confidence=Confidence.LIKELY,
                    requires_credentials=needs_auth,
                    tags=["errors", "contract"],
                )
            )
        return tests

    def _network_failure_tests(self) -> list[TestCase]:
        """Submit a form with the network down and require a visible failure."""
        tests: list[TestCase] = []
        for form in self.analysis.forms:
            route = form.routes[0] if form.routes else None
            if route is None:
                continue
            write_calls = [
                c for c in self._calls_for_form(form) if c.method in {"POST", "PUT", "PATCH"}
            ]
            if not write_calls:
                continue
            label = form.submit_label or form.component or route
            needs_auth = _route_is_protected(route, self.analysis)

            steps: list[TestStep] = []
            if needs_auth:
                steps.append(
                    TestStep(action=ActionType.LOGIN_AS, target="test_user", description="Sign in")
                )
            steps.append(
                TestStep(action=ActionType.NAVIGATE, target=route, description=f"Open {route}")
            )
            steps += self._fill_steps(form, overrides=_matching_password_overrides(form))
            steps += [
                TestStep(
                    action=ActionType.SET_NETWORK,
                    value="offline",
                    description="Disconnect the network",
                ),
                self._submit_step(form),
                TestStep(action=ActionType.WAIT, timeout_ms=2000, description="Settle"),
                TestStep(
                    action=ActionType.SET_NETWORK,
                    value="online",
                    description="Restore the network",
                ),
            ]

            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"Network failure on {label} is reported",
                    category=TestCategory.ERROR_HANDLING,
                    priority=Priority.MEDIUM,
                    description=(
                        f"With the network down, submitting {label} must show the user an "
                        "error rather than failing silently or hanging."
                    ),
                    preconditions=_preconditions_for(route, self.analysis),
                    steps=steps,
                    expected=[
                        Expectation(
                            kind=ExpectationKind.TEXT_VISIBLE,
                            target=ERROR_TEXT_HINTS,
                            description="An error message is shown to the user",
                        ),
                        Expectation(
                            kind=ExpectationKind.URL_MATCHES,
                            target=route,
                            description="The browser stays on the form",
                        ),
                    ],
                    source_refs=[form.source] + [c.source for c in write_calls],
                    rationale=(
                        f"{label} submits {write_calls[0].method} "
                        f"{write_calls[0].url_template}; its failure path is only reachable by "
                        "making the request fail."
                    ),
                    confidence=Confidence.LIKELY,
                    requires_credentials=needs_auth,
                    tags=["errors", "network"],
                )
            )
        return tests

    # -- UI ----------------------------------------------------------------

    def _ui_tests(self) -> list[TestCase]:
        tests: list[TestCase] = []
        public = [
            r
            for r in self.analysis.routes
            if not r.is_protected and not r.params and not r.path.endswith("*")
        ]
        if len(public) >= 2:
            steps: list[TestStep] = [
                TestStep(action=ActionType.CLEAR_SESSION, description="Start signed out")
            ]
            for route in public:
                steps.append(
                    TestStep(
                        action=ActionType.NAVIGATE,
                        target=route.path,
                        description=f"Open {route.path}",
                    )
                )
                steps.append(
                    TestStep(action=ActionType.WAIT, timeout_ms=800, description="Let it render")
                )
            tests.append(
                TestCase(
                    id=self._next_id(),
                    name="Navigation across public routes",
                    category=TestCategory.UI,
                    priority=Priority.MEDIUM,
                    description=f"Visit all {len(public)} public routes and confirm each renders.",
                    steps=steps,
                    expected=[
                        Expectation(
                            kind=ExpectationKind.NO_CONSOLE_ERRORS,
                            description="No route logs a console error",
                        ),
                        Expectation(
                            kind=ExpectationKind.NO_FAILED_REQUESTS,
                            description="No route triggers a failed request",
                            soft=True,
                        ),
                    ],
                    source_refs=[r.source for r in public[:5]],
                    rationale=f"{len(public)} public routes were discovered.",
                    confidence=Confidence.CONFIRMED,
                    workflow_id="wf:ui:navigation",
                    tags=["ui", "smoke"],
                )
            )

        # A route that fetches on mount can leave a loading state stuck.
        for route in self.analysis.routes:
            if not route.component or route.path.endswith("*"):
                continue
            component = _component_named(route.component, self.analysis)
            if component is None or not _fetches_on_mount(component, self.analysis):
                continue

            steps = []
            preconditions = _preconditions_for(route.path, self.analysis)
            if route.is_protected:
                steps.append(
                    TestStep(action=ActionType.LOGIN_AS, target="test_user", description="Sign in")
                )
            steps += [
                TestStep(
                    action=ActionType.NAVIGATE,
                    target=_concrete_path(route.path),
                    description=f"Open {route.path}",
                ),
                TestStep(
                    action=ActionType.WAIT,
                    timeout_ms=LOADING_BUDGET_MS,
                    description=f"Allow up to {LOADING_BUDGET_MS}ms for content",
                ),
            ]
            tests.append(
                TestCase(
                    id=self._next_id(),
                    name=f"{route.path} finishes loading and logs no errors",
                    category=TestCategory.UI,
                    priority=Priority.HIGH,
                    description=(
                        f"{route.component} fetches when it mounts. Its loading state must "
                        f"resolve within {LOADING_BUDGET_MS}ms and it must log no console errors."
                    ),
                    preconditions=preconditions,
                    steps=steps,
                    expected=[
                        Expectation(
                            kind=ExpectationKind.NO_CONSOLE_ERRORS,
                            description="The page logs no console errors",
                        ),
                        Expectation(
                            kind=ExpectationKind.TEXT_NOT_VISIBLE,
                            target="loading|please wait|spinner",
                            description=f"No loading indicator remains after {LOADING_BUDGET_MS}ms",
                        ),
                        Expectation(
                            kind=ExpectationKind.RESPONSE_TIME_UNDER,
                            target="*",
                            value=str(LOADING_BUDGET_MS),
                            description=f"Every request completes within {LOADING_BUDGET_MS}ms",
                            soft=True,
                        ),
                    ],
                    source_refs=[route.source, component.source],
                    rationale=(
                        f"{route.component} calls a data hook on mount at {component.source}."
                    ),
                    confidence=Confidence.CONFIRMED,
                    requires_credentials=route.is_protected,
                    tags=["ui", "loading"],
                )
            )
        return tests


#: Pages that end or replace the session, and already have tests of their own.
_SIGN_IN_FLOWS = {"login", "register", "logout", "forgot_password", "reset_password"}


# -- module helpers -------------------------------------------------------


def _describe_calls(calls: list[ApiCall]) -> str:
    """`POST /api/x, GET /api/y`, or a plain statement when nothing resolved."""
    if not calls:
        return "an unknown endpoint"
    return ", ".join(f"{c.method} {c.url_template}" for c in calls)


def _action_for_field(field: FormField) -> tuple[ActionType, str | None]:
    if field.input_type in {"checkbox", "radio"}:
        return ActionType.CHECK, None
    if field.input_type == "select":
        value = field.options[-1] if field.options else "{{random_string}}"
        return ActionType.SELECT, value
    if field.input_type == "file":
        return ActionType.UPLOAD, "{{test_file}}"
    return ActionType.FILL, value_for_field(
        field.name, field.input_type, field.label, field.placeholder
    )


def selector_for_field(field: FormField) -> SelectorHint:
    """Selector guidance in the spec's priority order."""
    role = {
        "textarea": "textbox",
        "select": "combobox",
        "checkbox": "checkbox",
        "radio": "radio",
        "file": None,
    }.get(field.input_type, "textbox")
    if field.input_type in {"password", "email", "text", "search", "tel", "url", "number"}:
        role = "textbox"
    return SelectorHint(
        role=role,
        name=field.label,
        label=field.label,
        placeholder=field.placeholder,
        test_id=field.test_id,
        css=f'[name="{field.name}"]' if field.name else None,
    )


def selector_for_element(element: InteractiveElement) -> SelectorHint:
    role = "link" if element.kind == "link" else "button"
    return SelectorHint(
        role=role,
        name=element.label,
        text=element.label,
        test_id=element.test_id,
    )


def _mixes_page_controls(form: Form) -> bool:
    """Whether a <form>-less group of inputs is a whole page rather than a form."""
    return form.declaration == "input-cluster" and any(
        "search" in f"{f.name or ''} {f.label or ''} {f.placeholder or ''}".lower()
        for f in form.fields
    )


def _credential_overrides(
    form: Form, email_value: str, password_value: str | None
) -> dict[str, str]:
    """Point a login form's fields at the configured test account."""
    overrides: dict[str, str] = {}
    for field in form.fields:
        key = field.name or field.accessible_name
        if not key:
            continue
        haystack = f"{key} {field.label or ''} {field.placeholder or ''}".lower()
        if field.input_type == "email" or "email" in haystack or "user" in haystack:
            overrides[key] = email_value
        elif field.input_type == "password" and password_value is not None:
            overrides[key] = password_value
    return overrides


def _matching_password_overrides(form: Form) -> dict[str, str]:
    """Make a confirmation field echo the password it confirms."""
    passwords = [f for f in form.fields if f.input_type == "password"]
    if len(passwords) < 2:
        return {}
    overrides: dict[str, str] = {}
    for field in passwords:
        key = field.name or field.accessible_name
        if key:
            overrides[key] = "{{random_password}}"
    return overrides


def _preconditions_for(route: str, analysis: ProjectAnalysis) -> list[Precondition]:
    if _route_is_protected(route, analysis):
        return [Precondition(kind="authenticated", account="test_user")]
    return []


def _route_is_protected(path: str, analysis: ProjectAnalysis) -> bool:
    route = analysis.route_by_path(path)
    return bool(route and route.is_protected)


def _concrete_path(path: str) -> str:
    """Replace ``:param`` segments with a plausible concrete value."""
    return re.sub(r":([A-Za-z0-9_]+)", "1", path)


def _component_named(name: str, analysis: ProjectAnalysis) -> Component | None:
    for component in analysis.components:
        if component.name == name:
            return component
    return None


def _fetches_on_mount(component: Component, analysis: ProjectAnalysis) -> bool:
    """True when the component runs an effect and reaches an API call."""
    has_effect = any(h.name in {"useEffect", "useLayoutEffect"} for h in component.hooks)
    if not has_effect:
        return False
    return bool(component.api_call_ids) or _reaches_api(component.name, analysis)


def _reaches_api(component_name: str, analysis: ProjectAnalysis) -> bool:
    node_id = f"component:{component_name}"
    for edge in analysis.graph.edges:
        if edge.source_id == node_id and edge.relation == "calls":
            return True
    return any(c.component == component_name for c in analysis.api_calls)


def _mount_calls_for_route(route: Route, analysis: ProjectAnalysis) -> list[ApiCall]:
    """GET calls made by the component a route renders."""
    if not route.component:
        return []
    component = _component_named(route.component, analysis)
    if component is None or not _fetches_on_mount(component, analysis):
        return []
    return [
        call
        for call in analysis.api_calls
        if call.id in component.api_call_ids
        and call.method == "GET"
        and call.url_confidence is not Confidence.UNKNOWN
    ]


def _element_triggering_call(
    call: ApiCall, analysis: ProjectAnalysis
) -> InteractiveElement | None:
    """Walk the dependency graph backwards from an API call to a control."""
    graph = analysis.graph
    api_node = f"api:{call.id}"
    seen: set[str] = set()
    frontier = [api_node]
    depth = 0
    # `renders` and `routes_to` describe layout, not causation. Following them
    # backwards would reach any link that merely navigates to the page.
    causal = {"calls", "handles", "submits"}
    while frontier and depth < 8:
        depth += 1
        next_frontier: list[str] = []
        for node_id in frontier:
            sources = [
                e.source_id for e in graph.edges
                if e.target_id == node_id and e.relation in causal
            ]
            for source_id in sources:
                if source_id in seen:
                    continue
                seen.add(source_id)
                node = graph.node(source_id)
                if node is None:
                    continue
                if node.kind == "element":
                    for element in analysis.elements:
                        if (
                            element.source.file == node.source.file
                            and element.source.line == node.source.line
                        ):
                            return element
                next_frontier.append(source_id)
        frontier = next_frontier
    return None


def _route_for_element(element: InteractiveElement, analysis: ProjectAnalysis) -> str | None:
    """The route whose component tree contains this element."""
    if not element.component:
        return None
    direct = next(
        (r.path for r in analysis.routes if r.component == element.component), None
    )
    if direct:
        return direct
    # The element may sit in a child component; walk `renders` edges inward.
    for route in analysis.routes:
        if not route.component:
            continue
        if _renders_component(route.component, element.component, analysis):
            return route.path
    return None


def _renders_component(
    root: str, target: str, analysis: ProjectAnalysis, max_depth: int = 4
) -> bool:
    seen = {root}
    frontier = [(root, 0)]
    by_name = {c.name: c for c in analysis.components}
    while frontier:
        name, depth = frontier.pop()
        if depth >= max_depth:
            continue
        component = by_name.get(name)
        if component is None:
            continue
        for child in component.renders:
            if child == target:
                return True
            if child not in seen:
                seen.add(child)
                frontier.append((child, depth + 1))
    return False


def _serving_confidence(call: ApiCall, analysis: ProjectAnalysis) -> Confidence | None:
    """How well a client call matches a discovered backend route."""
    node_id = f"api:{call.id}"
    ranking = {
        Confidence.CONFIRMED: 3,
        Confidence.LIKELY: 2,
        Confidence.POSSIBLE: 1,
        Confidence.UNKNOWN: 0,
    }
    best: Confidence | None = None
    for edge in analysis.graph.edges:
        if edge.source_id != node_id or edge.relation != "serves":
            continue
        if best is None or ranking[edge.confidence] > ranking[best]:
            best = edge.confidence
    return best


def _route_for_call(call: ApiCall, analysis: ProjectAnalysis) -> str | None:
    """A UI route whose component reaches this API call."""
    for route in analysis.routes:
        if not route.component:
            continue
        component = _component_named(route.component, analysis)
        if component is not None and call.id in component.api_call_ids:
            return route.path
    return None


def _route_for_endpoint(endpoint: ApiEndpoint, analysis: ProjectAnalysis) -> str | None:
    """A UI route whose page calls this backend endpoint."""
    for call in analysis.api_calls:
        if call.url_template.rstrip("/") != endpoint.path.rstrip("/"):
            continue
        if not call.component:
            continue
        for route in analysis.routes:
            if route.component == call.component:
                return route.path
    return None


def fingerprint(analysis: ProjectAnalysis) -> str:
    """A stable hash of the analysis facts a plan depends on.

    Lets WebQA tell the user their plan is stale after the code changed,
    without re-running generation to find out.
    """
    payload = {
        "routes": sorted((r.path, r.component, r.is_protected) for r in analysis.routes),
        "forms": sorted(
            (f.id, tuple(sorted(x.name or "" for x in f.fields))) for f in analysis.forms
        ),
        "api_calls": sorted((c.method, c.url_template) for c in analysis.api_calls),
        "endpoints": sorted((e.method, e.path) for e in analysis.endpoints),
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]
