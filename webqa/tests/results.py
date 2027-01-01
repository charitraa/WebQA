"""Results of running tests.

A result is a record of what a browser actually did. `PASS` is only ever set
when every hard expectation was checked against a real observation and held.
There is no code path that marks a test passed without executing it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from webqa.debugger.models import FailureAnalysis
from webqa.tests.models import TestCategory


class Outcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    #: The test could not run (missing credentials, blocked by safety settings).
    SKIPPED = "skipped"
    #: A step or the browser broke in a way that is not an application failure.
    ERROR = "error"


class StepResult(BaseModel):
    """What happened when one step ran."""

    index: int
    action: str
    description: str = ""
    ok: bool = False
    detail: str = ""
    error: str | None = None
    selector_strategy: str | None = None
    duration_ms: float = 0.0
    #: Requests this step triggered, as ``METHOD /path -> status``.
    network: list[str] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    #: Set only by an explicit `screenshot` step, and only if a file was written.
    screenshot: str | None = None


class ExpectationResult(BaseModel):
    """Whether one expectation held, and the evidence for that judgement."""

    kind: str
    description: str
    passed: bool
    soft: bool = False
    #: What was actually observed. Empty only when nothing could be observed.
    observed: str = ""
    expected: str = ""
    #: The expectation's own subject -- ``POST /api/x``, a storage key, a text
    #: fragment. Carried through so failure analysis works from the structured
    #: value rather than re-parsing the description.
    target: str | None = None
    value: str | None = None

    @property
    def counts_against(self) -> bool:
        """A soft expectation is reported but never fails a test."""
        return not self.passed and not self.soft


class NetworkSummary(BaseModel):
    method: str
    path: str
    status: int | None = None
    failed: bool = False
    failure_text: str | None = None
    duration_ms: float | None = None
    #: WebQA held the request back, so the server never saw it.
    blocked: bool = False

    def describe(self) -> str:
        if self.blocked:
            return f"{self.method} {self.path} -> held back by WebQA (nothing was changed)"
        if self.failed:
            return f"{self.method} {self.path} -> failed ({self.failure_text or 'unknown'})"
        if self.status is None:
            return f"{self.method} {self.path} -> no response"
        return f"{self.method} {self.path} -> {self.status}"


class ConsoleSummary(BaseModel):
    level: str
    text: str
    location: str | None = None
    stack: str | None = None


class Verdict(StrEnum):
    """What using one control showed."""

    WORKS = "works"
    #: It sends a request that changes data, which WebQA stopped on its way out.
    HELD_BACK = "held_back"
    #: The app or server turned the action down, perhaps because of the values.
    REFUSED = "refused"
    NO_EFFECT = "no_effect"
    BROKEN = "broken"
    NOT_TESTED = "not_tested"

    @property
    def label(self) -> str:
        return {
            "works": "work",
            "held_back": "send a change (held back)",
            "refused": "refused",
            "no_effect": "did nothing",
            "broken": "BROKEN",
            "not_tested": "not tested",
        }[self.value]


class Interaction(BaseModel):
    """One control on one page, and what happened when it was used."""

    page: str
    control: str
    action: str = ""
    verdict: Verdict
    detail: str = ""
    requests: list[str] = Field(default_factory=list)
    screenshot: str | None = None


class TestResult(BaseModel):
    """The full record of one test execution."""

    test_id: str
    name: str
    category: TestCategory
    outcome: Outcome
    started_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat()
    )
    duration_ms: float = 0.0

    steps: list[StepResult] = Field(default_factory=list)
    expectations: list[ExpectationResult] = Field(default_factory=list)

    #: Every request and console message observed during the test.
    network: list[NetworkSummary] = Field(default_factory=list)
    console: list[ConsoleSummary] = Field(default_factory=list)

    #: Where the browser ended up.
    final_url: str = ""
    #: Storage keys present at the end. Values are never recorded.
    storage_keys: list[str] = Field(default_factory=list)

    #: Evidence paths, relative to the project root. A field is set only when
    #: the file it names was really written.
    screenshot: str | None = None
    dom_snapshot: str | None = None
    trace: str | None = None
    evidence_dir: str | None = None
    #: Cookie names present at the end. Values are never recorded.
    cookies: list[str] = Field(default_factory=list)

    #: What the debugger concluded about this failure. ``None`` when the test
    #: passed, or when no analysis was run.
    analysis: FailureAnalysis | None = None

    #: Why a test was skipped, or what broke when it errored.
    message: str = ""
    #: Selectors that could not be resolved, so brittleness is visible.
    selector_failures: list[dict[str, Any]] = Field(default_factory=list)

    #: Every control used, for a test that explores a page.
    interactions: list[Interaction] = Field(default_factory=list)
    #: Each broken control as a failure of its own, so each becomes its own bug.
    findings: list[TestResult] = Field(default_factory=list)
    #: Pages seen while exploring. Needed during the run only.
    links: list[str] = Field(default_factory=list, exclude=True)
    dead_links: list[str] = Field(default_factory=list, exclude=True)
    layout: str = Field(default="", exclude=True)

    #: Repository state at run time, so a result ties to a commit.
    git_commit: str | None = None
    git_branch: str | None = None
    git_dirty: bool = False

    @property
    def passed(self) -> bool:
        return self.outcome is Outcome.PASSED

    @property
    def failed(self) -> bool:
        return self.outcome is Outcome.FAILED

    def failed_expectations(self) -> list[ExpectationResult]:
        return [e for e in self.expectations if e.counts_against]

    def failed_steps(self) -> list[StepResult]:
        return [s for s in self.steps if not s.ok]

    def console_errors(self) -> list[ConsoleSummary]:
        return [c for c in self.console if c.level in {"error", "pageerror"}]

    def failed_requests(self) -> list[NetworkSummary]:
        return [
            n
            for n in self.network
            if not n.blocked and (n.failed or (n.status is not None and n.status >= 400))
        ]

    def summary_line(self) -> str:
        if self.outcome is Outcome.PASSED:
            return f"{self.test_id} {self.name}: PASS"
        reasons = [e.description for e in self.failed_expectations()]
        if not reasons and self.message:
            reasons = [self.message]
        return f"{self.test_id} {self.name}: {self.outcome.value.upper()} — {'; '.join(reasons)}"

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class RunCoverage(BaseModel):
    """How much of the application one run exercised."""

    #: Requests found in the source, as ``METHOD /path``.
    api_exercised: list[str] = Field(default_factory=list)
    api_missed: list[str] = Field(default_factory=list)


class RunSummary(BaseModel):
    """Aggregate of one `webqa test` invocation."""

    started_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat()
    )
    duration_ms: float = 0.0
    target_url: str = ""
    browser: str = ""
    #: Identifies this run's screenshots, traces and evidence directories.
    run_id: str = ""
    #: The test-data seed this run used. Replay it with `webqa test --seed N`.
    seed: int | None = None
    #: Which buttons and API requests the run exercised, and which it did not.
    coverage: RunCoverage | None = None
    results: list[TestResult] = Field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.outcome is Outcome.PASSED)

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.outcome is Outcome.FAILED)

    @property
    def skipped(self) -> int:
        return sum(1 for r in self.results if r.outcome is Outcome.SKIPPED)

    @property
    def errored(self) -> int:
        return sum(1 for r in self.results if r.outcome is Outcome.ERROR)

    @property
    def total(self) -> int:
        return len(self.results)

    def interactions(self) -> list[Interaction]:
        return [i for r in self.results for i in r.interactions]

    def evidence_bundles(self) -> list[str]:
        """Every evidence directory this run wrote."""
        return [r.evidence_dir for r in self.results if r.evidence_dir]

    def exit_code(self) -> int:
        """Non-zero when anything failed or errored, so CI can gate on it."""
        return 1 if (self.failed or self.errored) else 0

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
