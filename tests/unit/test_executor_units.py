"""Executor logic that needs no live browser."""

from __future__ import annotations

from pathlib import Path

from webqa.config.models import WebQAConfig
from webqa.tests.executor import TestExecutor
from webqa.tests.models import (
    ActionType,
    Expectation,
    ExpectationKind,
    Precondition,
    TestCase,
    TestCategory,
    TestPlan,
    TestStep,
)
from webqa.tests.results import Outcome, RunSummary, TestResult


def make_test(**overrides) -> TestCase:
    data = {
        "id": "TEST-001",
        "name": "Example",
        "category": TestCategory.FUNCTIONAL,
        "steps": [TestStep(action=ActionType.NAVIGATE, target="/")],
        "expected": [Expectation(kind=ExpectationKind.NO_CONSOLE_ERRORS)],
    }
    data.update(overrides)
    return TestCase(**data)


def executor_for(tmp_path: Path, **security) -> TestExecutor:
    config = WebQAConfig(project_root=tmp_path)
    for key, value in security.items():
        setattr(config.security, key, value)
    return TestExecutor(config, base_url="http://localhost:5173")


# -- skipping -------------------------------------------------------------


def test_destructive_tests_are_skipped_by_default(tmp_path: Path) -> None:
    executor = executor_for(tmp_path)
    runnable, skipped = executor._partition([make_test(destructive=True)])
    assert runnable == []
    assert skipped[0].outcome is Outcome.SKIPPED
    assert "allow_destructive_actions" in skipped[0].message


def test_destructive_tests_run_when_enabled(tmp_path: Path) -> None:
    executor = executor_for(tmp_path, allow_destructive_actions=True)
    runnable, skipped = executor._partition([make_test(destructive=True)])
    assert len(runnable) == 1
    assert skipped == []


def test_tests_needing_credentials_are_skipped_when_absent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("WEBQA_TEST_PASSWORD", raising=False)
    executor = executor_for(tmp_path)
    _, skipped = executor._partition([make_test(requires_credentials=True)])
    assert "needs test credentials" in skipped[0].message


def test_out_of_band_tests_are_skipped_with_the_reason(tmp_path: Path) -> None:
    """A reset token cannot be obtained, so this must not fail as a bug."""
    test = make_test(
        preconditions=[
            Precondition(kind="out_of_band", detail="a reset password token delivered by email")
        ]
    )
    runnable, skipped = executor_for(tmp_path)._partition([test])
    assert runnable == []
    assert "reset password token" in skipped[0].message


def test_disabled_tests_are_skipped(tmp_path: Path) -> None:
    _, skipped = executor_for(tmp_path)._partition([make_test(enabled=False)])
    assert "disabled in the plan" in skipped[0].message


def test_a_skipped_test_is_never_reported_as_passed(tmp_path: Path) -> None:
    _, skipped = executor_for(tmp_path)._partition([make_test(destructive=True)])
    assert all(not result.passed for result in skipped)


# -- login procedure ------------------------------------------------------


def test_login_procedure_is_learned_from_the_plan(tmp_path: Path) -> None:
    """`login_as` reuses the real login test, so it signs in like a user."""
    login = make_test(
        id="TEST-001",
        name="Login",
        category=TestCategory.AUTHENTICATION,
        workflow_id="wf:auth:login",
        steps=[
            TestStep(action=ActionType.CLEAR_SESSION),
            TestStep(action=ActionType.NAVIGATE, target="/login"),
            TestStep(action=ActionType.FILL, target="Email", value="{{test_email}}"),
            TestStep(action=ActionType.CLICK, target="Sign in"),
        ],
    )
    executor = executor_for(tmp_path)
    executor._learn_login_procedure(TestPlan(tests=[login]))

    steps = executor._login_steps["test_user"]
    assert [s.action for s in steps] == [
        ActionType.NAVIGATE,
        ActionType.FILL,
        ActionType.CLICK,
    ]


def test_negative_login_tests_are_not_used_as_the_procedure(tmp_path: Path) -> None:
    bad_login = make_test(
        name="Invalid credentials",
        workflow_id="wf:auth:login",
        tags=["auth", "negative"],
        steps=[TestStep(action=ActionType.NAVIGATE, target="/login")],
    )
    executor = executor_for(tmp_path)
    executor._learn_login_procedure(TestPlan(tests=[bad_login]))
    assert executor._login_steps == {}


# -- secrets --------------------------------------------------------------


def test_resolved_credentials_are_registered_for_scrubbing(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("WEBQA_TEST_EMAIL", "test@example.com")
    monkeypatch.setenv("WEBQA_TEST_PASSWORD", "hunter2")
    config = WebQAConfig(project_root=tmp_path)
    config.auth.test_user.email_env = "WEBQA_TEST_EMAIL"
    config.auth.test_user.password_env = "WEBQA_TEST_PASSWORD"

    executor = TestExecutor(config, base_url="http://localhost")
    assert "hunter2" in executor.secret_values
    # An email is an identifier, not a secret, and stays readable in evidence.
    assert "test@example.com" not in executor.secret_values


# -- summaries ------------------------------------------------------------


def result_with(outcome: Outcome) -> TestResult:
    return TestResult(
        test_id="TEST-001", name="x", category=TestCategory.UI, outcome=outcome
    )


def test_exit_code_reflects_failures() -> None:
    assert RunSummary(results=[result_with(Outcome.PASSED)]).exit_code() == 0
    assert RunSummary(results=[result_with(Outcome.SKIPPED)]).exit_code() == 0
    assert RunSummary(results=[result_with(Outcome.FAILED)]).exit_code() == 1
    assert RunSummary(results=[result_with(Outcome.ERROR)]).exit_code() == 1


def test_summary_counts() -> None:
    summary = RunSummary(
        results=[
            result_with(Outcome.PASSED),
            result_with(Outcome.PASSED),
            result_with(Outcome.FAILED),
            result_with(Outcome.SKIPPED),
        ]
    )
    assert (summary.total, summary.passed, summary.failed, summary.skipped) == (4, 2, 1, 1)


def test_result_summary_line_explains_a_failure() -> None:
    from webqa.tests.results import ExpectationResult

    result = result_with(Outcome.FAILED)
    result.expectations = [
        ExpectationResult(
            kind="network_status_range",
            description="POST /api/x succeeds",
            passed=False,
            observed="POST /api/x -> 500",
        )
    ]
    assert "POST /api/x succeeds" in result.summary_line()


# -- test-data seeding ----------------------------------------------------


def test_each_test_gets_distinct_data(tmp_path: Path) -> None:
    """Two registration tests must not fight over the same identity."""
    executor = executor_for(tmp_path)
    first = executor._data_provider_for("TEST-001").resolve("{{random_email}}")
    second = executor._data_provider_for("TEST-002").resolve("{{random_email}}")
    assert first != second


def test_a_run_is_replayable_from_its_seed(tmp_path: Path) -> None:
    config = WebQAConfig(project_root=tmp_path)
    a = TestExecutor(config, base_url="http://localhost", seed=4242)
    b = TestExecutor(config, base_url="http://localhost", seed=4242)
    assert a._data_provider_for("TEST-001").resolve("{{random_email}}") == b._data_provider_for(
        "TEST-001"
    ).resolve("{{random_email}}")


def test_runs_differ_by_default(tmp_path: Path) -> None:
    """A fixed seed would collide with the previous run's registrations."""
    config = WebQAConfig(project_root=tmp_path)
    seeds = {TestExecutor(config, base_url="http://localhost").seed for _ in range(5)}
    assert len(seeds) > 1
