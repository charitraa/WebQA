"""Regression testing: baselines, selection and verdicts."""

from __future__ import annotations

from webqa.analyzer.models import Confidence, SourceRef
from webqa.debugger.models import FailureAnalysis, RootCause
from webqa.tests.models import (
    ActionType,
    TestCase,
    TestCategory,
    TestPlan,
    TestStep,
)
from webqa.tests.regression import (
    Baseline,
    Selection,
    Verdict,
    baseline_from_history,
    compare,
    select,
    tests_for_bug,
)
from webqa.tests.results import Outcome, RunSummary, TestResult

# -- helpers --------------------------------------------------------------


def make_plan(*ids: str) -> TestPlan:
    return TestPlan(
        tests=[
            TestCase(
                id=test_id,
                name=f"Test {test_id}",
                category=TestCategory.FUNCTIONAL,
                steps=[TestStep(action=ActionType.NAVIGATE, target="/")],
            )
            for test_id in ids
        ]
    )


def make_baseline(**outcomes: str) -> Baseline:
    return Baseline(
        outcomes=dict(outcomes),
        runs={test_id: "20260825-120000" for test_id in outcomes},
        names={test_id: f"Test {test_id}" for test_id in outcomes},
    )


def make_summary(*pairs: tuple[str, Outcome], with_cause: str | None = None) -> RunSummary:
    results = []
    for test_id, outcome in pairs:
        analysis = None
        if with_cause and outcome in {Outcome.FAILED, Outcome.ERROR}:
            analysis = FailureAnalysis(
                test_id=test_id,
                causes=[
                    RootCause(
                        category="unguarded_route",
                        summary=with_cause,
                        confidence=Confidence.CONFIRMED,
                        sources=[SourceRef(file="src/App.tsx", line=42)],
                        signal_origin="expectation",
                    )
                ],
            )
        results.append(
            TestResult(
                test_id=test_id,
                name=f"Test {test_id}",
                category=TestCategory.FUNCTIONAL,
                outcome=outcome,
                analysis=analysis,
            )
        )
    return RunSummary(run_id="20260825-130000", results=results)


class FakeHistory:
    """Only what a baseline needs."""

    def __init__(self, known=None, per_run=None):
        self._known = known or {}
        self._per_run = per_run or {}

    def last_known_outcomes(self, limit_runs: int = 50):
        return self._known

    def outcomes_in(self, run_id: str):
        return self._per_run.get(run_id, {})


class Entry:
    def __init__(self, outcome, run_id, name=""):
        self.outcome = outcome
        self.run_id = run_id
        self.name = name


# -- baselines ------------------------------------------------------------


def test_the_baseline_is_the_last_thing_known_about_each_test() -> None:
    """Not the previous run: a test skipped last time still has a history."""
    history = FakeHistory(
        known={
            "TEST-001": Entry("passed", "20260825-130000", "Login"),
            "TEST-002": Entry("failed", "20260825-120000", "Logout"),
        }
    )

    baseline = baseline_from_history(history)

    assert baseline.outcomes == {"TEST-001": "passed", "TEST-002": "failed"}
    assert baseline.runs["TEST-002"] == "20260825-120000"
    assert baseline.source == "last-known"
    assert baseline.passing_ids() == {"TEST-001"}
    assert baseline.failing_ids() == {"TEST-002"}


def test_a_baseline_can_be_pinned_to_one_run() -> None:
    history = FakeHistory(per_run={"20260825-120000": {"TEST-001": "passed"}})

    baseline = baseline_from_history(history, "20260825-120000")

    assert baseline.source == "run"
    assert baseline.run_id == "20260825-120000"
    assert baseline.outcomes == {"TEST-001": "passed"}


def test_an_empty_history_makes_an_empty_baseline() -> None:
    assert not baseline_from_history(FakeHistory())


# -- selection ------------------------------------------------------------


def test_the_default_suite_is_every_test_with_history() -> None:
    plan = make_plan("TEST-001", "TEST-002", "TEST-003")
    baseline = make_baseline(**{"TEST-001": "passed", "TEST-002": "failed"})

    tests, excluded = select(plan, baseline, Selection.KNOWN)

    assert [t.id for t in tests] == ["TEST-001", "TEST-002"]
    assert excluded == [("TEST-003", "no recorded history")]


def test_the_strict_suite_is_only_what_was_passing() -> None:
    plan = make_plan("TEST-001", "TEST-002")
    baseline = make_baseline(**{"TEST-001": "passed", "TEST-002": "failed"})

    tests, excluded = select(plan, baseline, Selection.PASSING)

    assert [t.id for t in tests] == ["TEST-001"]
    assert excluded == [("TEST-002", "was failed, not passing")]


def test_the_failing_suite_rechecks_known_failures() -> None:
    plan = make_plan("TEST-001", "TEST-002", "TEST-003")
    baseline = make_baseline(
        **{"TEST-001": "passed", "TEST-002": "failed", "TEST-003": "error"}
    )

    tests, _ = select(plan, baseline, Selection.FAILING)

    assert [t.id for t in tests] == ["TEST-002", "TEST-003"]


def test_a_test_that_was_skipped_is_left_out_of_the_default_suite() -> None:
    """Skipping is not an outcome to compare against."""
    plan = make_plan("TEST-001")
    baseline = make_baseline(**{"TEST-001": "skipped"})

    tests, excluded = select(plan, baseline, Selection.KNOWN)

    assert tests == []
    assert "nothing is known" in excluded[0][1]


def test_all_includes_tests_with_no_history() -> None:
    plan = make_plan("TEST-001", "TEST-009")
    baseline = make_baseline(**{"TEST-001": "passed"})

    tests, excluded = select(plan, baseline, Selection.ALL)

    assert [t.id for t in tests] == ["TEST-001", "TEST-009"]
    assert excluded == []


def test_a_bug_narrows_the_suite_to_the_tests_that_found_it() -> None:
    plan = make_plan("TEST-001", "TEST-002", "TEST-003")
    baseline = make_baseline(
        **{"TEST-001": "failed", "TEST-002": "failed", "TEST-003": "failed"}
    )

    tests, _ = select(plan, baseline, Selection.KNOWN, only_tests={"TEST-002"})

    assert [t.id for t in tests] == ["TEST-002"]


# -- verdicts -------------------------------------------------------------


def test_a_test_that_used_to_pass_and_now_fails_is_a_regression() -> None:
    report = compare(
        make_summary(("TEST-001", Outcome.FAILED), with_cause="the guard is gone"),
        make_baseline(**{"TEST-001": "passed"}),
    )

    assert report.has_regressions
    regression = report.regressions[0]
    assert regression.verdict is Verdict.REGRESSED
    assert regression.previous == "passed" and regression.current == "failed"
    assert regression.baseline_run == "20260825-120000"
    # The cause travels with it, so the report says why it broke.
    assert regression.cause == "the guard is gone"
    assert report.exit_code() == 1
    assert "Regression detected" in report.headline()


def test_an_error_is_a_regression_too() -> None:
    report = compare(
        make_summary(("TEST-001", Outcome.ERROR)), make_baseline(**{"TEST-001": "passed"})
    )

    assert report.has_regressions


def test_a_test_that_used_to_fail_and_now_passes_is_a_fix() -> None:
    report = compare(
        make_summary(("TEST-001", Outcome.PASSED)), make_baseline(**{"TEST-001": "failed"})
    )

    assert report.fixes[0].verdict is Verdict.FIXED
    assert not report.has_regressions
    assert report.exit_code() == 0
    assert "1 test(s) now pass" in report.headline()


def test_a_pre_existing_failure_does_not_fail_the_command() -> None:
    """A gate that cannot go green while a known bug is open is a gate nobody keeps."""
    report = compare(
        make_summary(("TEST-001", Outcome.FAILED)), make_baseline(**{"TEST-001": "failed"})
    )

    assert report.still_failing[0].verdict is Verdict.STILL_FAILING
    assert report.exit_code() == 0
    # Unless the caller asks for it.
    assert report.exit_code(strict=True) == 1


def test_a_test_with_no_history_cannot_regress() -> None:
    report = compare(make_summary(("TEST-009", Outcome.FAILED)), make_baseline())

    assert report.new_tests[0].verdict is Verdict.NEW
    assert not report.has_regressions
    assert report.exit_code() == 0


def test_a_skipped_test_is_not_treated_as_evidence() -> None:
    """A bug is not fixed because nobody looked."""
    report = compare(
        make_summary(("TEST-001", Outcome.SKIPPED)), make_baseline(**{"TEST-001": "failed"})
    )

    assert report.comparisons[0].verdict is Verdict.NOT_RUN
    assert not report.fixes
    assert not report.has_regressions


def test_known_tests_that_were_not_run_are_named() -> None:
    report = compare(
        make_summary(("TEST-001", Outcome.PASSED)),
        make_baseline(**{"TEST-001": "passed", "TEST-002": "failed"}),
    )

    not_run = report.of(Verdict.NOT_RUN)
    assert [c.test_id for c in not_run] == ["TEST-002"]
    assert not_run[0].previous == "failed"


def test_counts_cover_every_verdict() -> None:
    report = compare(
        make_summary(
            ("TEST-001", Outcome.FAILED),
            ("TEST-002", Outcome.PASSED),
            ("TEST-003", Outcome.PASSED),
        ),
        make_baseline(
            **{"TEST-001": "passed", "TEST-002": "failed", "TEST-003": "passed"}
        ),
    )

    counts = report.counts()
    assert counts["regressed"] == 1
    assert counts["fixed"] == 1
    assert counts["still_passing"] == 1


# -- bug-driven selection -------------------------------------------------


def test_tests_for_bug_reads_the_collection() -> None:
    from webqa.reports.models import BugCollection, BugReport, Severity

    collection = BugCollection(
        bugs=[
            BugReport(
                id="BUG-003",
                fingerprint="abc",
                title="Dashboard throws",
                severity=Severity.HIGH,
                category="client_exception",
                confidence=Confidence.CONFIRMED,
                test_ids=["TEST-014", "TEST-018"],
            )
        ]
    )

    ids, title = tests_for_bug(collection, "BUG-003")

    assert ids == {"TEST-014", "TEST-018"}
    assert title == "Dashboard throws"
    assert tests_for_bug(collection, "BUG-999") == (set(), None)
    assert tests_for_bug(None, "BUG-003") == (set(), None)
