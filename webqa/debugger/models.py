"""Typed results of failure investigation.

Two stages, kept apart on purpose.

A :class:`FailureSignal` is an *observation*: the browser saw a 500, an
element was not there, a request never left. Signals are derived mechanically
from a result and never involve judgement.

A :class:`RootCause` is a *claim* about why, and every claim carries the
strength of its evidence:

``confirmed``
    The browser observed it and source confirms it. The stack frame named a
    file and the line at that file does what the error says.
``likely``
    Observation plus a strong source correlation, with one inferential step.
``possible``
    A lead worth following. Consistent with what was observed, not proven.
``unknown``
    No rule matched. WebQA says so instead of inventing an explanation.

Nothing here may state a cause the evidence does not support. A rule that
cannot reach its own conclusion returns nothing and the analysis reports
`unknown`, which is a useful answer.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from webqa.analyzer.models import Confidence, SourceRef


class SignalKind(StrEnum):
    """What kind of thing went wrong, as observed."""

    #: A request came back with an error status where success was expected.
    HTTP_ERROR = "http_error"
    #: The request never completed -- DNS, offline, connection reset.
    REQUEST_FAILED = "request_failed"
    #: An expected request was never sent at all.
    REQUEST_MISSING = "request_missing"
    #: A request succeeded that should have been refused. Authorization holes
    #: look like this: a 200 is the failure.
    UNEXPECTED_SUCCESS = "unexpected_success"
    #: An uncaught exception in the page.
    UNCAUGHT_EXCEPTION = "uncaught_exception"
    CONSOLE_ERROR = "console_error"
    #: A step could not find the element it needed.
    ELEMENT_NOT_FOUND = "element_not_found"
    ELEMENT_MISSING = "element_missing"
    ELEMENT_UNEXPECTED = "element_unexpected"
    #: The browser ended up somewhere other than expected.
    WRONG_LOCATION = "wrong_location"
    TEXT_MISSING = "text_missing"
    TEXT_UNEXPECTED = "text_unexpected"
    STORAGE_MISSING = "storage_missing"
    STORAGE_UNEXPECTED = "storage_unexpected"
    SLOW_RESPONSE = "slow_response"
    #: A step broke in a way that is not one of the above.
    STEP_FAILED = "step_failed"
    #: An expectation failed whose kind has no signal mapping yet.
    OTHER = "other"


class FailureSignal(BaseModel):
    """One thing the browser observed going wrong."""

    kind: SignalKind
    summary: str
    #: What was actually seen. Never a paraphrase of what was expected.
    observed: str = ""
    expected: str = ""
    #: Set for network signals.
    method: str | None = None
    path: str | None = None
    status: int | None = None
    #: Element, text or storage key the signal is about.
    target: str | None = None
    #: A source location the *browser* reported, verbatim.
    frame: str | None = None
    stack: str | None = None
    #: Index of the step this came from, when it came from one.
    step_index: int | None = None
    #: Where the signal came from: a step that could not run, an expectation
    #: that failed, or something recorded during the test that no expectation
    #: asked about. This is what separates the reason for the verdict from
    #: everything else that happened to be true at the same time.
    origin: str = "recorded"
    #: The expectation kind behind the signal, when it came from one. Two very
    #: different failures -- "should be here" and "should not be here" -- are
    #: both a wrong location, and only this tells them apart.
    expectation_kind: str | None = None

    def describe(self) -> str:
        return f"{self.summary} — observed: {self.observed}" if self.observed else self.summary


class RootCause(BaseModel):
    """A claim about why a failure happened, with the evidence behind it."""

    category: str
    summary: str
    confidence: Confidence = Confidence.UNKNOWN
    #: One line per fact, in the order they lead to the conclusion. Each says
    #: whether it was observed in the browser or read from source.
    explanation: list[str] = Field(default_factory=list)
    #: Where in the project to look. Empty when nothing could be located.
    sources: list[SourceRef] = Field(default_factory=list)
    #: The observations this rests on, quoted from the run.
    evidence: list[str] = Field(default_factory=list)
    #: Which signal this explains.
    signal_kind: SignalKind = SignalKind.OTHER
    #: Where that signal came from -- see :attr:`FailureSignal.origin`. A
    #: cause that explains why the verdict fell leads, even when something
    #: else observed during the test carries firmer evidence.
    signal_origin: str = "recorded"

    @property
    def is_claim(self) -> bool:
        """Whether this actually names a cause, rather than reporting none."""
        return self.confidence is not Confidence.UNKNOWN

    def describe(self) -> str:
        label = self.confidence.value.capitalize()
        where = "; ".join(str(ref) for ref in self.sources)
        head = f"{self.summary} [{label}]"
        return f"{head}\n  {where}" if where else head


class FailureAnalysis(BaseModel):
    """Everything the debugger concluded about one failed test."""

    test_id: str
    signals: list[FailureSignal] = Field(default_factory=list)
    causes: list[RootCause] = Field(default_factory=list)
    #: Recorded so a stale analysis is visible rather than silently trusted.
    analysis_available: bool = True

    def primary(self) -> RootCause | None:
        """The cause that explains the verdict, or ``None`` if none was found.

        Ordered by what the failure was *about* first and evidence strength
        second. A confirmed exception that happened to be logged during a test
        about something else is real, and is kept in :attr:`causes`, but it is
        not why the test failed and must not be presented as though it were.
        """
        if not self.causes:
            return None
        return sorted(
            self.causes,
            key=lambda c: (
                _ORIGIN_RANK.get(c.signal_origin, 2),
                _RANK.index(c.confidence),
            ),
        )[0]

    def confirmed(self) -> list[RootCause]:
        return [c for c in self.causes if c.confidence is Confidence.CONFIRMED]

    def source_files(self) -> list[str]:
        """Distinct files implicated, nearest cause first."""
        seen: list[str] = []
        for cause in self.causes:
            for ref in cause.sources:
                if ref.file not in seen:
                    seen.append(ref.file)
        return seen

    def describe(self) -> str:
        if not self.causes:
            return "No root cause was established."
        return "\n".join(cause.describe() for cause in self.causes)


#: The reason for the verdict outranks everything else that was true.
_ORIGIN_RANK = {"step": 0, "expectation": 1, "recorded": 2}

#: Strongest first, for ranking causes.
_RANK = [
    Confidence.CONFIRMED,
    Confidence.LIKELY,
    Confidence.POSSIBLE,
    Confidence.UNKNOWN,
]
