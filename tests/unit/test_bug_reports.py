"""Bug reports: grouping, severity, identity across runs, and rendering."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from webqa.analyzer.models import Confidence, SourceRef
from webqa.config.models import WebQAConfig
from webqa.debugger.models import FailureAnalysis, FailureSignal, RootCause, SignalKind
from webqa.reports import bugs as bug_reports
from webqa.reports import html as html_report
from webqa.reports import json as json_report
from webqa.reports import markdown as markdown_report
from webqa.reports.models import BugStatus, Severity
from webqa.tests.models import TestCategory
from webqa.tests.results import (
    ConsoleSummary,
    ExpectationResult,
    Outcome,
    RunSummary,
    TestResult,
)

# -- builders -------------------------------------------------------------


def cause(
    category: str = "client_exception",
    summary: str = "src/pages/Dashboard.tsx:46 threw: TypeError",
    confidence: Confidence = Confidence.CONFIRMED,
    files: tuple[str, ...] = ("src/pages/Dashboard.tsx",),
) -> RootCause:
    return RootCause(
        category=category,
        summary=summary,
        confidence=confidence,
        explanation=["Observed: an uncaught exception.", "That line reads: user.x"],
        sources=[SourceRef(file=name, line=46) for name in files],
        evidence=["TypeError: boom"],
        signal_origin="expectation",
    )


def result(
    test_id: str = "TEST-001",
    name: str = "Load dashboard",
    outcome: Outcome = Outcome.FAILED,
    category: TestCategory = TestCategory.FUNCTIONAL,
    root_cause: RootCause | None = None,
    signal_kind: SignalKind = SignalKind.UNCAUGHT_EXCEPTION,
    **overrides,
) -> TestResult:
    analysis = FailureAnalysis(
        test_id=test_id,
        signals=[
            FailureSignal(
                kind=signal_kind,
                summary="the page threw",
                observed="TypeError: boom",
                origin="expectation",
            )
        ],
        causes=[root_cause] if root_cause is not None else [],
    )
    data = {
        "test_id": test_id,
        "name": name,
        "category": category,
        "outcome": outcome,
        "analysis": analysis,
        "expectations": [
            ExpectationResult(
                kind="no_console_errors",
                description="no console errors",
                passed=False,
                observed="TypeError: boom",
            )
        ],
        "console": [ConsoleSummary(level="pageerror", text="TypeError: boom")],
        "git_commit": "7a91c2",
        "git_branch": "main",
    }
    data.update(overrides)
    return TestResult(**data)


def run(*results: TestResult, run_id: str = "20260825-120000") -> RunSummary:
    return RunSummary(
        run_id=run_id,
        target_url="http://localhost:5173",
        results=list(results),
    )


@pytest.fixture
def config(tmp_path: Path) -> WebQAConfig:
    config = WebQAConfig(project_root=tmp_path)
    config.project.name = "demo"
    for directory in config.all_dirs():
        directory.mkdir(parents=True, exist_ok=True)
    return config


# -- grouping -------------------------------------------------------------


def test_one_defect_found_by_three_tests_is_one_bug() -> None:
    shared = cause()
    collection = bug_reports.build(
        run(
            result("TEST-014", "Load dashboard", root_cause=shared),
            result("TEST-018", "Dashboard logs no errors", root_cause=cause()),
            result("TEST-025", "Password mismatch", root_cause=cause()),
        )
    )

    assert len(collection.bugs) == 1
    bug = collection.bugs[0]
    assert bug.test_ids == ["TEST-014", "TEST-018", "TEST-025"]


def test_different_defects_stay_separate() -> None:
    collection = bug_reports.build(
        run(
            result("TEST-014", root_cause=cause()),
            result(
                "TEST-012",
                root_cause=cause(
                    category="method_not_implemented",
                    summary="the server implements PATCH for /api/profile, not PUT",
                    files=("server.mjs",),
                ),
            ),
        )
    )

    assert len(collection.bugs) == 2


def test_passing_and_skipped_tests_produce_no_bugs() -> None:
    collection = bug_reports.build(
        run(
            result("TEST-001", outcome=Outcome.PASSED),
            result("TEST-002", outcome=Outcome.SKIPPED),
        )
    )

    assert collection.bugs == []
    assert collection.counts() == {"critical": 0, "high": 0, "medium": 0, "low": 0}


# -- severity and confidence ----------------------------------------------


def test_an_auth_hole_is_critical() -> None:
    collection = bug_reports.build(
        run(
            result(
                "TEST-006",
                category=TestCategory.AUTHORIZATION,
                root_cause=cause(
                    category="missing_auth_check",
                    summary="GET /api/admin/users has no authentication check",
                    files=("server.mjs",),
                ),
            )
        )
    )

    assert collection.bugs[0].severity is Severity.CRITICAL


def test_an_authorization_failure_is_raised_one_level() -> None:
    """Whatever broke, an authorization test failing is a security finding."""
    collection = bug_reports.build(
        run(
            result(
                "TEST-007",
                category=TestCategory.AUTHORIZATION,
                root_cause=cause(category="render_cascade", summary="a control is missing"),
            )
        )
    )

    assert collection.bugs[0].severity is Severity.HIGH


def test_an_unexplained_failure_still_becomes_a_bug() -> None:
    """A failure with no cause is reported, with its confidence stated."""
    collection = bug_reports.build(run(result("TEST-033", root_cause=None)))

    bug = collection.bugs[0]
    assert bug.confidence is Confidence.UNKNOWN
    assert bug.category == "unknown"
    assert not bug.is_explained
    assert bug.observed  # what was seen is still recorded


def test_a_title_that_starts_with_a_path_is_not_capitalised() -> None:
    collection = bug_reports.build(run(result("TEST-014", root_cause=cause())))

    assert collection.bugs[0].title.startswith("src/pages/Dashboard.tsx")


# -- identity across runs -------------------------------------------------


def test_a_bug_keeps_its_id_between_runs(config) -> None:
    first = bug_reports.record_run(run(result("TEST-014", root_cause=cause())), config)
    original_id = first.bugs[0].id

    second = bug_reports.record_run(
        run(result("TEST-014", root_cause=cause()), run_id="20260825-130000"), config
    )

    assert second.bugs[0].id == original_id
    assert second.bugs[0].times_seen == 2
    assert second.bugs[0].first_seen_run == "20260825-120000"
    assert second.bugs[0].last_seen_run == "20260825-130000"


def test_a_new_defect_gets_the_next_number(config) -> None:
    bug_reports.record_run(run(result("TEST-014", root_cause=cause())), config)

    second = bug_reports.record_run(
        run(
            result("TEST-014", root_cause=cause()),
            result(
                "TEST-012",
                root_cause=cause(
                    category="method_not_implemented",
                    summary="PUT is not implemented",
                    files=("server.mjs",),
                ),
            ),
        ),
        config,
    )

    assert sorted(bug.id for bug in second.bugs) == ["BUG-001", "BUG-002"]


def test_a_bug_a_rerun_did_not_reproduce_is_marked_not_reproduced(config) -> None:
    bug_reports.record_run(run(result("TEST-014", root_cause=cause())), config)

    second = bug_reports.record_run(
        run(result("TEST-014", outcome=Outcome.PASSED), run_id="20260825-130000"), config
    )

    assert second.bugs[0].status is BugStatus.NOT_REPRODUCED
    assert second.open_bugs() == []


def test_a_bug_whose_test_was_not_rerun_is_left_alone(config) -> None:
    """Not running a test is not evidence that its bug is gone."""
    bug_reports.record_run(run(result("TEST-014", root_cause=cause())), config)

    second = bug_reports.record_run(
        run(result("TEST-099", outcome=Outcome.PASSED), run_id="20260825-130000"), config
    )

    assert second.bugs[0].status is BugStatus.OPEN


def test_bugs_survive_a_round_trip_through_disk(config) -> None:
    bug_reports.record_run(run(result("TEST-014", root_cause=cause())), config)

    loaded = bug_reports.load(bug_reports.bugs_path(config))

    assert loaded is not None
    assert loaded.bugs[0].sources[0].file == "src/pages/Dashboard.tsx"
    assert bug_reports.load(config.reports_dir / "nope.json") is None


def test_lookup_accepts_any_reasonable_spelling_of_an_id(config) -> None:
    collection = bug_reports.record_run(run(result("TEST-014", root_cause=cause())), config)

    for spelling in ("BUG-001", "bug-1", "1", "001"):
        assert collection.by_id(spelling) is not None
    assert collection.by_id("BUG-777") is None


# -- rendering ------------------------------------------------------------


def test_markdown_states_the_counts_and_every_bug() -> None:
    summary = run(
        result("TEST-014", root_cause=cause()),
        result("TEST-001", outcome=Outcome.PASSED),
    )
    collection = bug_reports.build(summary)

    text = markdown_report.render(collection, summary)

    assert "# WebQA report" in text
    assert "Tests run: **2**" in text
    assert "BUG-001" in text
    assert "**Confidence:** confirmed" in text
    assert "src/pages/Dashboard.tsx:46" in text
    # The results table lists every test, not only the failures.
    assert "TEST-001" in text and "PASS" in text


def test_html_is_self_contained_and_escapes_content(tmp_path: Path) -> None:
    summary = run(
        result(
            "TEST-014",
            name="<script>alert(1)</script>",
            root_cause=cause(summary="a <b>bold</b> claim"),
        )
    )
    collection = bug_reports.build(summary)

    document = html_report.render(collection, summary)

    assert document.startswith("<!doctype html>")
    assert "<style>" in document
    # No external requests: nothing to fetch when the file is opened offline.
    assert "http://" not in document.replace("http://localhost:5173", "")
    assert "<script>alert(1)</script>" not in document
    assert "&lt;script&gt;" in document
    assert "A &lt;b&gt;bold&lt;/b&gt; claim" in document


def test_html_links_evidence_only_when_the_file_exists(config) -> None:
    shot = config.evidence_dir / "test-014" / "screenshots" / "final.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\n")
    relative = str(shot.relative_to(config.project_root))

    summary = run(
        result("TEST-014", root_cause=cause(), screenshot=relative),
        result("TEST-015", root_cause=cause(category="server_error", summary="500"),
               screenshot="does/not/exist.png"),
    )
    collection = bug_reports.build(summary, config)
    output = config.reports_dir / "report.html"

    document = html_report.render(
        collection, summary, output_path=output, project_root=config.project_root
    )

    assert "../evidence/test-014/screenshots/final.png" in document
    assert "does/not/exist.png" not in document


def test_json_carries_the_run_and_the_bugs() -> None:
    summary = run(result("TEST-014", root_cause=cause()))
    collection = bug_reports.build(summary)

    payload = json.loads(json_report.render(collection, summary))

    assert payload["counts"]["failed"] == 1
    assert payload["bugs"][0]["confidence"] == "confirmed"
    assert payload["run"]["results"][0]["test_id"] == "TEST-014"


def test_a_report_with_no_bugs_says_so() -> None:
    summary = run(result("TEST-001", outcome=Outcome.PASSED))
    collection = bug_reports.build(summary)

    assert "No bugs were reported" in markdown_report.render(collection, summary)
    assert "No bugs were reported" in html_report.render(collection, summary)
