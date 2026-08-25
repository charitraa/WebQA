"""Bug reports.

A bug report is the durable form of a failure: what was observed, what it
means, where to look, and how strongly WebQA believes it. It is built entirely
from a test result and its analysis -- there is no field here that is not
backed by something the browser did or the analyzer read.

One bug can be found by several tests. Three tests failing because the same
component throws is one bug, seen three times, not three bugs; grouping is by
a fingerprint that survives re-runs so a bug keeps its identity.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from webqa.analyzer.models import Confidence, SourceRef


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


#: Worst first, for sorting and for capping a bump.
SEVERITY_ORDER = [Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW]


class BugStatus(StrEnum):
    #: Seen in the most recent run.
    OPEN = "open"
    #: Known from an earlier run and not reproduced in the latest one. Only a
    #: run that actually exercised the same test may set this.
    NOT_REPRODUCED = "not_reproduced"


class BugReport(BaseModel):
    """One defect, as evidenced by one or more failing tests."""

    id: str
    #: Stable identity across runs, derived from what the bug *is*.
    fingerprint: str
    title: str
    severity: Severity
    #: The root-cause category, or ``unknown`` when nothing was concluded.
    category: str
    confidence: Confidence
    status: BugStatus = BugStatus.OPEN

    #: Tests that found it, and the category they belong to.
    test_ids: list[str] = Field(default_factory=list)
    test_names: list[str] = Field(default_factory=list)

    observed: list[str] = Field(default_factory=list)
    expected: str = ""
    #: The reasoning, one fact per line, as the debugger recorded it.
    explanation: list[str] = Field(default_factory=list)
    sources: list[SourceRef] = Field(default_factory=list)

    #: Where the evidence for the most recent sighting lives.
    evidence_dir: str | None = None
    screenshot: str | None = None
    network: list[str] = Field(default_factory=list)
    console: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)

    first_seen_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    last_seen_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    first_seen_run: str = ""
    last_seen_run: str = ""
    #: How many runs have reproduced it.
    times_seen: int = 1

    git_commit: str | None = None
    git_branch: str | None = None

    @property
    def is_explained(self) -> bool:
        return self.confidence is not Confidence.UNKNOWN

    def where(self) -> str:
        return "; ".join(str(ref) for ref in self.sources) or "not located"

    def summary_line(self) -> str:
        return (
            f"{self.id} [{self.severity.value}] {self.title} "
            f"({self.confidence.value})"
        )

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class BugCollection(BaseModel):
    """Every bug known from a run, newest run's findings first."""

    schema_version: int = 1
    generated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    run_id: str = ""
    target_url: str = ""
    project_name: str = ""
    bugs: list[BugReport] = Field(default_factory=list)
    #: Counts from the run these bugs came from, so a report can state them
    #: without recomputing from partial data.
    tests_run: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    tests_errored: int = 0
    tests_skipped: int = 0

    def by_id(self, bug_id: str) -> BugReport | None:
        wanted = _normalise_id(bug_id)
        for bug in self.bugs:
            if _normalise_id(bug.id) == wanted:
                return bug
        return None

    def by_severity(self, severity: str) -> list[BugReport]:
        return [b for b in self.bugs if b.severity.value == severity.lower()]

    def open_bugs(self) -> list[BugReport]:
        return [b for b in self.bugs if b.status is BugStatus.OPEN]

    def counts(self) -> dict[str, int]:
        counts = {level.value: 0 for level in SEVERITY_ORDER}
        for bug in self.bugs:
            counts[bug.severity.value] += 1
        return counts

    def sorted_bugs(self) -> list[BugReport]:
        """Worst first, then by how sure WebQA is, then by id."""
        return sorted(
            self.bugs,
            key=lambda b: (
                SEVERITY_ORDER.index(b.severity),
                _CONFIDENCE_ORDER.index(b.confidence),
                b.id,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


_CONFIDENCE_ORDER = [
    Confidence.CONFIRMED,
    Confidence.LIKELY,
    Confidence.POSSIBLE,
    Confidence.UNKNOWN,
]


def _normalise_id(value: str) -> str:
    """``3``, ``bug-3`` and ``BUG-003`` all name the same bug."""
    text = str(value).strip().lower().removeprefix("bug-")
    return text.lstrip("0") or "0"


def fingerprint_of(category: str, summary: str, refs: list[SourceRef], subject: str) -> str:
    """A stable identity for a bug.

    Line numbers and ids are normalised away so that editing a file above the
    defect, or a test running against a different record id, does not turn one
    bug into two.
    """
    files = sorted({ref.file for ref in refs if ref.file})
    material = "|".join(
        [
            category,
            _normalise_text(summary),
            ",".join(files),
            _normalise_text(subject),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def _normalise_text(text: str) -> str:
    return re.sub(r"\d+", "#", (text or "").strip().lower())
