"""Building bug reports from a run.

Every test that did not pass becomes a bug, deduplicated by fingerprint so a
defect found by three tests is one report seen three times. Nothing is
invented on the way: the title, the reasoning and the source references all
come from the failure analysis, and a failure that was never explained becomes
a bug whose confidence is `unknown` rather than a plausible-sounding guess.

Bug ids are stable. They are stored alongside the reports, so a bug keeps its
number between runs and `webqa fix BUG-004` will always mean the same defect.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from webqa.analyzer.models import Confidence, SourceRef
from webqa.config.models import WebQAConfig
from webqa.reports.models import (
    SEVERITY_ORDER,
    BugCollection,
    BugReport,
    BugStatus,
    Severity,
    fingerprint_of,
)
from webqa.tests.results import Outcome, RunSummary, TestResult
from webqa.util.logging import get_logger

log = get_logger("reports.bugs")

BUGS_FILENAME = "bugs.json"

#: Root-cause category -> how bad it is when nothing else is known.
_CATEGORY_SEVERITY: dict[str, Severity] = {
    "missing_auth_check": Severity.CRITICAL,
    "unguarded_route": Severity.CRITICAL,
    "guard_ineffective": Severity.CRITICAL,
    "client_exception": Severity.HIGH,
    "contract_mismatch": Severity.HIGH,
    "method_not_implemented": Severity.HIGH,
    "server_error": Severity.HIGH,
    "missing_request": Severity.HIGH,
    "cors_refused": Severity.HIGH,
    "sign_in_failed": Severity.HIGH,
    "request_rejected": Severity.MEDIUM,
    "validation_not_enforced": Severity.MEDIUM,
    "render_cascade": Severity.MEDIUM,
    "element_missing": Severity.MEDIUM,
    "element_not_rendered": Severity.MEDIUM,
    "broken_control": Severity.MEDIUM,
    "unknown": Severity.MEDIUM,
}

#: An authorization failure is a security finding whatever caused it, so it
#: raises the severity by one. Authentication is deliberately not in this set:
#: a broken password-reset endpoint is a serious bug, not a critical one, and
#: the causes that really are auth bypasses are already critical above.
_SECURITY_CATEGORIES = {"authorization"}

MAX_EVIDENCE_LINES = 8


def build(
    summary: RunSummary,
    config: WebQAConfig | None = None,
    previous: BugCollection | None = None,
) -> BugCollection:
    """Turn a run into a bug collection, reusing ids from *previous*."""
    collection = BugCollection(
        run_id=summary.run_id,
        target_url=summary.target_url,
        project_name=config.project.name if config else "",
        tests_run=summary.total,
        tests_passed=summary.passed,
        tests_failed=summary.failed,
        tests_errored=summary.errored,
        tests_skipped=summary.skipped,
    )

    grouped: dict[str, BugReport] = {}
    for result in summary.results:
        if result.outcome not in {Outcome.FAILED, Outcome.ERROR}:
            continue
        # A page with three broken buttons is three bugs, not one failed test.
        for failure in result.findings or [result]:
            bug = _bug_from(failure, summary)
            if bug is None:
                continue
            existing = grouped.get(bug.fingerprint)
            if existing is None:
                grouped[bug.fingerprint] = bug
            else:
                _merge_sighting(existing, bug)

    collection.bugs = list(grouped.values())
    _assign_ids(collection, previous)
    _carry_forward(collection, previous, summary)
    return collection


# -- one failure ----------------------------------------------------------


def _bug_from(result: TestResult, summary: RunSummary) -> BugReport | None:
    analysis = result.analysis
    cause = analysis.primary() if analysis else None
    signal = analysis.signals[0] if analysis and analysis.signals else None

    if cause is None and signal is None:
        # A failure with neither a signal nor a cause carries nothing to
        # report. This happens only when a result was never analysed.
        log.debug("no analysis for %s; skipping bug creation", result.test_id)
        return None

    category = cause.category if cause else "unknown"
    confidence = cause.confidence if cause else Confidence.UNKNOWN
    title = _title_for(cause, signal, result)
    subject = _subject_of(signal)
    sources = list(cause.sources) if cause else []

    now = datetime.now(UTC).isoformat()
    return BugReport(
        id="",  # assigned once the collection is complete
        fingerprint=fingerprint_of(category, title, sources, subject),
        title=title,
        severity=_severity_for(category, result, confidence),
        category=category,
        confidence=confidence,
        test_ids=[result.test_id],
        test_names=[result.name],
        observed=_observed(result, signal),
        expected=_expected(result, signal),
        explanation=list(cause.explanation) if cause else [],
        sources=sources,
        evidence_dir=result.evidence_dir,
        screenshot=result.screenshot,
        network=[n.describe() for n in result.failed_requests()][:MAX_EVIDENCE_LINES],
        console=[c.text for c in result.console_errors()][:MAX_EVIDENCE_LINES],
        steps=[f"{s.index}. {s.detail or s.description}" for s in result.steps],
        first_seen_at=now,
        last_seen_at=now,
        first_seen_run=summary.run_id,
        last_seen_run=summary.run_id,
        git_commit=result.git_commit,
        git_branch=result.git_branch,
    )


def _title_for(cause, signal, result: TestResult) -> str:
    if cause is not None and cause.is_claim:
        return _capitalise(cause.summary)
    if signal is not None:
        if signal.summary.endswith(" works") and signal.observed:
            # A control's expectation is that it works; the bug is what it did.
            return _capitalise(f"{result.name}: {signal.observed}")
        return _capitalise(signal.summary)
    return f"{result.name} failed"


def _subject_of(signal) -> str:
    """What the failure is about, for fingerprinting."""
    if signal is None:
        return ""
    parts = [signal.kind.value]
    if signal.method and signal.path:
        parts.append(f"{signal.method} {signal.path}")
    elif signal.target:
        parts.append(signal.target)
    return " ".join(parts)


def _severity_for(category: str, result: TestResult, confidence: Confidence) -> Severity:
    severity = _CATEGORY_SEVERITY.get(category, Severity.MEDIUM)
    if result.category.value in _SECURITY_CATEGORIES:
        severity = _bump(severity)
    if confidence is Confidence.UNKNOWN and severity is Severity.CRITICAL:
        # An unexplained failure in a security test is still serious, but it
        # has not been shown to be a hole.
        severity = Severity.HIGH
    return severity


def _bump(severity: Severity) -> Severity:
    index = SEVERITY_ORDER.index(severity)
    return SEVERITY_ORDER[max(0, index - 1)]


def _observed(result: TestResult, signal) -> list[str]:
    """What was seen, once each.

    The signal and the expectation it came from say the same thing in
    different words; the fuller line wins rather than both being listed.
    """
    lines: list[str] = []
    if signal is not None and signal.observed:
        lines.append(signal.observed)
    for expectation in result.failed_expectations():
        line = f"{expectation.description}: {expectation.observed}"
        if any(expectation.observed and expectation.observed in seen for seen in lines):
            lines = [line if expectation.observed in seen else seen for seen in lines]
            continue
        if line not in lines:
            lines.append(line)
    if result.message and result.message not in lines:
        lines.append(result.message)
    return lines[:MAX_EVIDENCE_LINES]


def _expected(result: TestResult, signal) -> str:
    failed = result.failed_expectations()
    if failed:
        return failed[0].description
    return signal.expected if signal is not None else ""


def _merge_sighting(existing: BugReport, other: BugReport) -> None:
    """Fold a second test's finding into the bug it already describes."""
    for test_id, name in zip(other.test_ids, other.test_names, strict=False):
        if test_id not in existing.test_ids:
            existing.test_ids.append(test_id)
            existing.test_names.append(name)
    for line in other.observed:
        if line not in existing.observed:
            existing.observed.append(line)
    existing.observed = existing.observed[:MAX_EVIDENCE_LINES]
    if existing.evidence_dir is None:
        existing.evidence_dir = other.evidence_dir
        existing.screenshot = other.screenshot
    # The worst severity wins: the same defect found by an authorization test
    # is as serious as that test implies.
    if SEVERITY_ORDER.index(other.severity) < SEVERITY_ORDER.index(existing.severity):
        existing.severity = other.severity


# -- identity across runs -------------------------------------------------


def _assign_ids(collection: BugCollection, previous: BugCollection | None) -> None:
    """Give each bug a number, reusing the one it had before."""
    known: dict[str, str] = {}
    highest = 0
    if previous is not None:
        for bug in previous.bugs:
            known[bug.fingerprint] = bug.id
            highest = max(highest, _number_of(bug.id))

    for bug in collection.sorted_bugs():
        existing = known.get(bug.fingerprint)
        if existing:
            bug.id = existing
            continue
        highest += 1
        bug.id = f"BUG-{highest:03d}"


def _carry_forward(
    collection: BugCollection, previous: BugCollection | None, summary: RunSummary
) -> None:
    """Keep first-seen history, and remember bugs this run did not reproduce.

    A bug is only marked `not_reproduced` when this run actually re-ran a test
    that found it. Bugs from tests the run did not touch are carried forward
    untouched: not running a test is not evidence that its bug is gone.
    """
    if previous is None:
        return

    seen_now = {bug.fingerprint for bug in collection.bugs}
    ran = {result.test_id for result in summary.results}

    for bug in collection.bugs:
        earlier = next(
            (b for b in previous.bugs if b.fingerprint == bug.fingerprint), None
        )
        if earlier is None:
            continue
        bug.first_seen_at = earlier.first_seen_at
        bug.first_seen_run = earlier.first_seen_run or bug.first_seen_run
        bug.times_seen = earlier.times_seen + 1

    for earlier in previous.bugs:
        if earlier.fingerprint in seen_now:
            continue
        carried = earlier.model_copy(deep=True)
        carried.status = (
            BugStatus.NOT_REPRODUCED
            if any(test_id in ran for test_id in earlier.test_ids)
            else earlier.status
        )
        collection.bugs.append(carried)


def _number_of(bug_id: str) -> int:
    digits = "".join(char for char in bug_id if char.isdigit())
    return int(digits) if digits else 0


def _capitalise(text: str) -> str:
    """Sentence-case a title, unless it opens with something case-sensitive.

    Titles frequently start with a path or an identifier
    (`src/pages/Dashboard.tsx:46 threw ...`), and capitalising those makes the
    reference wrong.
    """
    text = (text or "").strip()
    if not text or not text[0].isalpha():
        return text
    first = text.split(" ", 1)[0]
    if any(char in first for char in "/.:_"):
        return text
    return text[0].upper() + text[1:]


# -- persistence ----------------------------------------------------------


def bugs_path(config: WebQAConfig) -> Path:
    return config.reports_dir / BUGS_FILENAME


def save(collection: BugCollection, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(collection.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return path


def load(path: Path) -> BugCollection | None:
    """Read a stored collection. A missing or unreadable file is simply absent."""
    if not path.is_file():
        return None
    try:
        return BugCollection.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.debug("could not read %s: %s", path, exc)
        return None


def record_run(summary: RunSummary, config: WebQAConfig) -> BugCollection:
    """Build the bugs for a finished run and store them."""
    collection = build(summary, config, previous=load(bugs_path(config)))
    save(collection, bugs_path(config))
    return collection


def source_files(bug: BugReport) -> list[str]:
    return [ref.file for ref in bug.sources if ref.file]


def as_source_ref(file: str, line: int | None = None) -> SourceRef:
    return SourceRef(file=file, line=line)
