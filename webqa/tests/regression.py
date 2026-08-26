"""Regression testing.

A regression run is an ordinary browser run with a question attached: *did
anything that used to work stop working?* Answering it needs a baseline, and
the baseline comes from recorded history rather than from anything inferred
during this run.

Two rules keep the answer honest.

**A test with no history cannot regress.** It is reported as `new`, never as a
pass or a failure relative to a past that was never observed.

**A skipped test is not evidence.** A test that could not run this time is
carried as `not run`, and a bug is not declared fixed because nobody looked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from webqa.tests.models import TestCase, TestPlan
from webqa.tests.results import Outcome, RunSummary


class Selection(StrEnum):
    """Which of the plan's tests a regression run should cover."""

    #: Every test the history knows an outcome for. The default.
    KNOWN = "known"
    #: Only tests that were passing -- the strict regression suite.
    PASSING = "passing"
    #: Only tests that were failing -- did the fixes land?
    FAILING = "failing"
    #: Every enabled test in the plan, compared against history where it exists.
    ALL = "all"


class Verdict(StrEnum):
    """What this run says about one test, relative to the baseline."""

    REGRESSED = "regressed"
    FIXED = "fixed"
    STILL_FAILING = "still_failing"
    STILL_PASSING = "still_passing"
    #: Ran, but nothing was known about it before.
    NEW = "new"
    #: Known before, but not exercised this time.
    NOT_RUN = "not_run"


#: Outcomes that count as the application being broken.
BROKEN = {Outcome.FAILED.value, Outcome.ERROR.value}
WORKING = {Outcome.PASSED.value}


@dataclass
class Baseline:
    """What was known before this run."""

    outcomes: dict[str, str] = field(default_factory=dict)
    #: Where each outcome came from, for reporting.
    runs: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    #: A single run id when the baseline is one run, else ``None``.
    run_id: str | None = None
    #: ``last-known`` or ``run``.
    source: str = "last-known"

    def __bool__(self) -> bool:
        return bool(self.outcomes)

    def outcome_of(self, test_id: str) -> str | None:
        return self.outcomes.get(test_id)

    def passing_ids(self) -> set[str]:
        return {t for t, outcome in self.outcomes.items() if outcome in WORKING}

    def failing_ids(self) -> set[str]:
        return {t for t, outcome in self.outcomes.items() if outcome in BROKEN}


def baseline_from_history(history, run_id: str | None = None) -> Baseline:
    """Build a baseline from recorded history.

    With *run_id*, that run alone is the baseline -- useful for "compare
    against the release we shipped". Without it, the baseline is the last
    thing observed about each test, which is not the same as the previous run:
    a test skipped last time may have failed in the run before, and that is
    still what is known about it.
    """
    if run_id:
        outcomes = history.outcomes_in(run_id)
        return Baseline(
            outcomes=dict(outcomes),
            runs={test_id: run_id for test_id in outcomes},
            run_id=run_id,
            source="run",
        )

    known = history.last_known_outcomes()
    return Baseline(
        outcomes={test_id: entry.outcome for test_id, entry in known.items()},
        runs={test_id: entry.run_id for test_id, entry in known.items()},
        names={test_id: entry.name for test_id, entry in known.items()},
        source="last-known",
    )


def select(
    plan: TestPlan,
    baseline: Baseline,
    selection: Selection = Selection.KNOWN,
    only_tests: set[str] | None = None,
) -> tuple[list[TestCase], list[tuple[str, str]]]:
    """Choose which tests to run, and record why each other one was left out.

    Returns ``(tests, excluded)`` where *excluded* pairs a test id with the
    reason -- so a regression run never silently drops something.
    """
    tests: list[TestCase] = []
    excluded: list[tuple[str, str]] = []

    for test in plan.enabled_tests():
        if only_tests is not None and test.id not in only_tests:
            continue
        previous = baseline.outcome_of(test.id)

        if selection is Selection.ALL:
            tests.append(test)
            continue
        if previous is None:
            excluded.append((test.id, "no recorded history"))
            continue
        if selection is Selection.PASSING and previous not in WORKING:
            excluded.append((test.id, f"was {previous}, not passing"))
            continue
        if selection is Selection.FAILING and previous not in BROKEN:
            excluded.append((test.id, f"was {previous}, not failing"))
            continue
        if selection is Selection.KNOWN and previous == Outcome.SKIPPED.value:
            excluded.append((test.id, "was skipped, so nothing is known about it"))
            continue
        tests.append(test)

    return tests, excluded


@dataclass
class Comparison:
    """One test, then and now."""

    test_id: str
    name: str
    verdict: Verdict
    previous: str | None = None
    current: str | None = None
    baseline_run: str | None = None
    #: The failure's headline cause, when this run produced one.
    cause: str | None = None

    @property
    def changed(self) -> bool:
        return self.verdict in {Verdict.REGRESSED, Verdict.FIXED}


@dataclass
class RegressionReport:
    """The answer to "did anything that used to work stop working?"."""

    comparisons: list[Comparison] = field(default_factory=list)
    baseline_run_id: str | None = None
    baseline_source: str = "last-known"
    excluded: list[tuple[str, str]] = field(default_factory=list)

    def of(self, verdict: Verdict) -> list[Comparison]:
        return [c for c in self.comparisons if c.verdict is verdict]

    @property
    def regressions(self) -> list[Comparison]:
        return self.of(Verdict.REGRESSED)

    @property
    def fixes(self) -> list[Comparison]:
        return self.of(Verdict.FIXED)

    @property
    def still_failing(self) -> list[Comparison]:
        return self.of(Verdict.STILL_FAILING)

    @property
    def new_tests(self) -> list[Comparison]:
        return self.of(Verdict.NEW)

    @property
    def has_regressions(self) -> bool:
        return bool(self.regressions)

    def counts(self) -> dict[str, int]:
        counts = {verdict.value: 0 for verdict in Verdict}
        for comparison in self.comparisons:
            counts[comparison.verdict.value] += 1
        return counts

    def exit_code(self, strict: bool = False) -> int:
        """Non-zero when something regressed.

        A pre-existing failure is reported but does not fail the command: it is
        not a regression, and a gate that cannot go green while a known bug is
        open is a gate nobody keeps. ``--strict`` treats any failure as a
        failure.
        """
        if self.has_regressions:
            return 1
        if strict and any(c.current in BROKEN for c in self.comparisons):
            return 1
        return 0

    def headline(self) -> str:
        if self.has_regressions:
            count = len(self.regressions)
            return f"Regression detected in {count} test(s)."
        if self.fixes:
            return f"No regressions. {len(self.fixes)} test(s) now pass."
        return "No regressions."


def compare(summary: RunSummary, baseline: Baseline) -> RegressionReport:
    """Compare a finished run against *baseline*."""
    report = RegressionReport(
        baseline_run_id=baseline.run_id, baseline_source=baseline.source
    )
    ran: set[str] = set()

    for result in summary.results:
        ran.add(result.test_id)
        previous = baseline.outcome_of(result.test_id)
        current = result.outcome.value
        cause = None
        if result.analysis is not None and result.analysis.primary() is not None:
            cause = result.analysis.primary().summary

        report.comparisons.append(
            Comparison(
                test_id=result.test_id,
                name=result.name,
                verdict=_verdict(previous, current),
                previous=previous,
                current=current,
                baseline_run=baseline.runs.get(result.test_id),
                cause=cause,
            )
        )

    # Tests that were known but not exercised are named, not assumed.
    for test_id, previous in baseline.outcomes.items():
        if test_id in ran:
            continue
        report.comparisons.append(
            Comparison(
                test_id=test_id,
                name=baseline.names.get(test_id, ""),
                verdict=Verdict.NOT_RUN,
                previous=previous,
                baseline_run=baseline.runs.get(test_id),
            )
        )

    report.comparisons.sort(key=lambda c: c.test_id)
    return report


def _verdict(previous: str | None, current: str) -> Verdict:
    if previous is None:
        return Verdict.NEW
    if current == Outcome.SKIPPED.value:
        # Skipping is not evidence either way; it is simply not a data point.
        return Verdict.NOT_RUN
    was_working = previous in WORKING
    is_working = current in WORKING
    if was_working and not is_working:
        return Verdict.REGRESSED
    if not was_working and is_working:
        return Verdict.FIXED if previous in BROKEN else Verdict.NEW
    if is_working:
        return Verdict.STILL_PASSING
    return Verdict.STILL_FAILING


def bug_test_ids(collection, bug_id: str) -> tuple[set[str], str | None]:
    """The tests that found a bug, so a fix can be checked against them.

    Named to avoid starting with ``test``: pytest collects any imported
    name matching ``test*`` as a test case.
    """
    if collection is None:
        return set(), None
    bug = collection.by_id(bug_id)
    if bug is None:
        return set(), None
    return set(bug.test_ids), bug.title
