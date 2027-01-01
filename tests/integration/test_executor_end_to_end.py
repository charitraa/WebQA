"""End-to-end execution: a TestCase in, a verdict backed by evidence out.

These run the real executor against the fixture app, so they check the claim
that matters most: a test passes only when a browser verified it, and a
failure names what was actually observed.
"""

from __future__ import annotations

import pytest

from webqa.tests.executor import TestExecutor, check_target_reachable
from webqa.tests.models import (
    ActionType,
    Expectation,
    Precondition,
    TestCase,
    TestCategory,
    TestPlan,
    TestStep,
)
from webqa.tests.models import (
    ExpectationKind as K,
)
from webqa.tests.results import Outcome

pytestmark = pytest.mark.integration


def make_test(steps, expected, **overrides) -> TestCase:
    data = {
        "id": "TEST-001",
        "name": "Example",
        "category": TestCategory.FUNCTIONAL,
        "steps": steps,
        "expected": expected,
    }
    data.update(overrides)
    return TestCase(**data)


@pytest.fixture
def executor(engine_config, fixture_app, monkeypatch):
    monkeypatch.setenv("WEBQA_TEST_EMAIL", "test@example.com")
    monkeypatch.setenv("WEBQA_TEST_PASSWORD", "pw-correct")
    engine_config.auth.test_user.email_env = "WEBQA_TEST_EMAIL"
    engine_config.auth.test_user.password_env = "WEBQA_TEST_PASSWORD"
    return TestExecutor(engine_config, base_url=fixture_app, seed=4242)


LOGIN_STEPS = [
    TestStep(action=ActionType.CLEAR_SESSION),
    TestStep(action=ActionType.NAVIGATE, target="/"),
    TestStep(action=ActionType.FILL, target="Email", value="{{test_email}}"),
    TestStep(action=ActionType.FILL, target="Password", value="{{test_password}}"),
    TestStep(action=ActionType.CLICK, target="Sign in"),
]


# -- verdicts -------------------------------------------------------------


def test_a_passing_test_really_ran(executor) -> None:
    test = make_test(
        LOGIN_STEPS,
        [
            Expectation(kind=K.NETWORK_STATUS_RANGE, target="POST /api/login", value="2xx"),
            Expectation(kind=K.STORAGE_HAS, target="authToken"),
            Expectation(kind=K.TEXT_VISIBLE, target="signed in"),
        ],
    )
    summary = executor.run([test])
    result = summary.results[0]

    assert result.outcome is Outcome.PASSED
    assert summary.exit_code() == 0
    # A pass must be backed by real steps and real observations.
    assert len(result.steps) == len(LOGIN_STEPS)
    assert all(step.ok for step in result.steps)
    assert all(e.passed for e in result.expectations)
    assert any(n.path == "/api/login" and n.status == 200 for n in result.network)
    assert "authToken" in result.storage_keys


def test_a_failing_expectation_reports_what_was_observed(executor) -> None:
    steps = list(LOGIN_STEPS)
    steps[3] = TestStep(action=ActionType.FILL, target="Password", value="wrong-password")
    test = make_test(
        steps,
        [Expectation(kind=K.NETWORK_STATUS_RANGE, target="POST /api/login", value="2xx")],
    )
    result = executor.run([test]).results[0]

    assert result.outcome is Outcome.FAILED
    failure = result.failed_expectations()[0]
    assert "401" in failure.observed


def test_a_missing_element_errors_rather_than_failing(executor) -> None:
    """A broken step is not the same as a failed assertion."""
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.CLICK, target="No Such Button"),
        ],
        [Expectation(kind=K.NO_CONSOLE_ERRORS)],
    )
    result = executor.run([test]).results[0]

    assert result.outcome is Outcome.ERROR
    assert "could not find" in result.message
    assert result.selector_failures


def test_steps_after_a_failure_do_not_run(executor) -> None:
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.CLICK, target="No Such Button"),
            TestStep(action=ActionType.CLICK, target="Fetch OK"),
        ],
        [Expectation(kind=K.NO_CONSOLE_ERRORS)],
    )
    result = executor.run([test]).results[0]
    assert len(result.steps) == 2


def test_console_errors_fail_a_test_that_asserts_on_them(executor) -> None:
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.CLICK, target="Break"),
            TestStep(action=ActionType.WAIT, timeout_ms=300),
        ],
        [Expectation(kind=K.NO_CONSOLE_ERRORS)],
    )
    result = executor.run([test]).results[0]

    assert result.outcome is Outcome.FAILED
    assert result.console_errors()
    assert "Cannot read properties of undefined" in result.console_errors()[0].text


def test_soft_expectations_do_not_fail_a_test(executor) -> None:
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.CLICK, target="Break"),
            TestStep(action=ActionType.WAIT, timeout_ms=300),
        ],
        [Expectation(kind=K.NO_CONSOLE_ERRORS, soft=True)],
    )
    result = executor.run([test]).results[0]
    assert result.outcome is Outcome.PASSED
    assert any(not e.passed for e in result.expectations)


def test_offline_submission_surfaces_an_error(executor) -> None:
    """The network-failure path is only reachable by making the request fail."""
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.FILL, target="Email", value="{{test_email}}"),
            TestStep(action=ActionType.FILL, target="Password", value="{{test_password}}"),
            TestStep(action=ActionType.SET_NETWORK, value="offline"),
            TestStep(action=ActionType.CLICK, target="Sign in"),
            TestStep(action=ActionType.WAIT, timeout_ms=800),
            TestStep(action=ActionType.SET_NETWORK, value="online"),
        ],
        [Expectation(kind=K.NETWORK_STATUS_RANGE, target="POST /api/login", value="2xx")],
    )
    result = executor.run([test]).results[0]
    assert result.outcome is Outcome.FAILED
    assert any(n.failed for n in result.network if n.path == "/api/login")


# -- isolation and safety -------------------------------------------------


def test_tests_are_isolated_from_each_other(executor) -> None:
    """The second test must not inherit the first one's session."""
    signin = make_test(
        LOGIN_STEPS,
        [Expectation(kind=K.STORAGE_HAS, target="authToken")],
        id="TEST-001",
        name="Sign in",
    )
    fresh = make_test(
        [TestStep(action=ActionType.NAVIGATE, target="/")],
        [Expectation(kind=K.STORAGE_LACKS, target="authToken")],
        id="TEST-002",
        name="Starts signed out",
    )
    summary = executor.run([signin, fresh])
    assert [r.outcome for r in summary.results] == [Outcome.PASSED, Outcome.PASSED]


def test_login_as_replays_the_plans_login_test(executor) -> None:
    login_test = make_test(
        LOGIN_STEPS,
        [Expectation(kind=K.STORAGE_HAS, target="authToken")],
        id="TEST-001",
        name="Login",
        category=TestCategory.AUTHENTICATION,
        workflow_id="wf:auth:login",
    )
    dependent = make_test(
        [
            TestStep(action=ActionType.LOGIN_AS, target="test_user"),
            TestStep(action=ActionType.NAVIGATE, target="/other"),
        ],
        [Expectation(kind=K.STORAGE_HAS, target="authToken")],
        id="TEST-002",
        name="Needs a session",
        preconditions=[Precondition(kind="authenticated", account="test_user")],
        requires_credentials=True,
    )
    summary = executor.run([dependent], plan=TestPlan(tests=[login_test, dependent]))
    assert summary.results[0].outcome is Outcome.PASSED


def test_login_noise_does_not_pollute_the_test(executor) -> None:
    """Console errors from signing in are setup noise, not findings."""
    login_test = make_test(
        LOGIN_STEPS + [
            TestStep(action=ActionType.CLICK, target="Break"),
            TestStep(action=ActionType.WAIT, timeout_ms=300),
        ],
        [Expectation(kind=K.STORAGE_HAS, target="authToken")],
        id="TEST-001",
        name="Login",
        category=TestCategory.AUTHENTICATION,
        workflow_id="wf:auth:login",
    )
    dependent = make_test(
        [
            TestStep(action=ActionType.LOGIN_AS, target="test_user"),
            TestStep(action=ActionType.NAVIGATE, target="/other"),
        ],
        [Expectation(kind=K.NO_CONSOLE_ERRORS)],
        id="TEST-002",
        name="Clean page",
        requires_credentials=True,
    )
    summary = executor.run([dependent], plan=TestPlan(tests=[login_test, dependent]))
    assert summary.results[0].outcome is Outcome.PASSED


def test_destructive_tests_are_skipped_without_launching_anything(executor) -> None:
    test = make_test(
        [TestStep(action=ActionType.NAVIGATE, target="/")],
        [Expectation(kind=K.NO_CONSOLE_ERRORS)],
        destructive=True,
    )
    summary = executor.run([test])
    assert summary.results[0].outcome is Outcome.SKIPPED
    assert summary.exit_code() == 0


def test_credentials_never_appear_in_results(executor) -> None:
    test = make_test(LOGIN_STEPS, [Expectation(kind=K.STORAGE_HAS, target="authToken")])
    result = executor.run([test]).results[0]
    serialised = result.model_dump_json()
    assert "pw-correct" not in serialised


def test_seed_is_recorded_for_replay(executor) -> None:
    summary = executor.run(
        [make_test([TestStep(action=ActionType.NAVIGATE, target="/")], [Expectation(kind=K.NO_CONSOLE_ERRORS)])]
    )
    assert summary.seed == 4242


# -- preflight ------------------------------------------------------------


def test_reachability_check(fixture_app) -> None:
    assert check_target_reachable(fixture_app) is None
    error = check_target_reachable("http://127.0.0.1:1")
    assert error and "not reachable" in error


# -- slow guards and failed sign-ins --------------------------------------


def test_a_slow_redirect_is_not_reported_as_a_broken_guard(executor) -> None:
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/slow-guard"),
            TestStep(action=ActionType.WAIT, timeout_ms=200),
        ],
        [Expectation(kind=K.URL_NOT_MATCHES, target="/slow-guard")],
    )
    assert executor.run([test]).results[0].outcome is Outcome.PASSED


def test_a_failed_sign_in_is_reported_once(executor, monkeypatch) -> None:
    """One wrong password is one problem, not one per signed-in test."""
    monkeypatch.setattr("webqa.tests.executor.REDIRECT_SECONDS", 1.0)
    executor.credentials["password"] = "wrong"
    monkeypatch.setenv("WEBQA_TEST_PASSWORD", "wrong")
    login_test = make_test(LOGIN_STEPS, [], id="TEST-001", name="Login", workflow_id="wf:auth:login")
    dependents = [
        make_test(
            [TestStep(action=ActionType.LOGIN_AS, target="test_user")],
            [],
            id=f"TEST-00{n}",
            requires_credentials=True,
        )
        for n in (2, 3)
    ]
    first, second = executor.run(dependents, plan=TestPlan(tests=[login_test])).results
    assert first.outcome is Outcome.ERROR
    assert "POST /api/login -> 401" in first.message
    assert second.outcome is Outcome.SKIPPED
    assert "sign-in did not work" in second.message


def _login_and_dependents(count: int):
    login_test = make_test(LOGIN_STEPS, [], id="TEST-001", name="Login", workflow_id="wf:auth:login")
    dependents = [
        make_test(
            [
                TestStep(action=ActionType.LOGIN_AS, target="test_user"),
                TestStep(action=ActionType.NAVIGATE, target="/other"),
            ],
            [Expectation(kind=K.STORAGE_HAS, target="authToken")],
            id=f"TEST-00{n}",
            requires_credentials=True,
        )
        for n in range(2, 2 + count)
    ]
    return dependents, TestPlan(tests=[login_test])


def test_one_login_serves_the_tests_that_follow(executor) -> None:
    """Servers limit login attempts, so signing in per test looks like an attack."""
    dependents, plan = _login_and_dependents(2)
    first, second = executor.run(dependents, plan=plan).results
    assert first.outcome is second.outcome is Outcome.PASSED
    assert "same session" not in first.steps[0].detail
    assert "same session" in second.steps[0].detail


def test_a_login_the_server_fails_on_is_not_blamed_on_the_password(executor, monkeypatch) -> None:
    import webqa.tests.executor as module

    monkeypatch.setenv(executor.config.auth.test_user.password_env, "pw-crash")
    monkeypatch.setattr(module, "REDIRECT_SECONDS", 1.0)
    monkeypatch.setattr(module, "LOGIN_RETRY_SECONDS", {"busy": (0,), "error": (0, 0)})
    dependents, plan = _login_and_dependents(1)
    result = executor.run(dependents, plan=plan).results[0]
    assert "POST /api/login -> 500" in result.message
    assert "not about the password" in result.message
    assert result.analysis.primary().category == "server_error"
