"""Test history: what was run, what changed, and when a bug was seen."""

from __future__ import annotations

from pathlib import Path

import pytest

from webqa.analyzer.models import Confidence, SourceRef
from webqa.config.models import WebQAConfig
from webqa.debugger.models import FailureAnalysis, FailureSignal, RootCause, SignalKind
from webqa.reports import bugs as bug_reports
from webqa.storage.database import SCHEMA_VERSION, StorageError, open_database
from webqa.storage.history import History
from webqa.storage.models import SchemaVersion
from webqa.tests.models import TestCategory
from webqa.tests.results import Outcome, RunSummary, TestResult


@pytest.fixture
def config(tmp_path: Path) -> WebQAConfig:
    config = WebQAConfig(project_root=tmp_path)
    config.project.name = "demo"
    for directory in config.all_dirs():
        directory.mkdir(parents=True, exist_ok=True)
    return config


def cause(summary: str = "GET /api/admin/users has no authentication check") -> RootCause:
    return RootCause(
        category="missing_auth_check",
        summary=summary,
        confidence=Confidence.CONFIRMED,
        explanation=["Observed: served without a session."],
        sources=[SourceRef(file="server.mjs", line=222)],
        signal_origin="expectation",
    )


def result(
    test_id: str = "TEST-006",
    name: str = "Admin API requires authentication",
    outcome: Outcome = Outcome.FAILED,
    root_cause: RootCause | None = None,
    **overrides,
) -> TestResult:
    analysis = None
    if outcome in {Outcome.FAILED, Outcome.ERROR}:
        analysis = FailureAnalysis(
            test_id=test_id,
            signals=[
                FailureSignal(
                    kind=SignalKind.UNEXPECTED_SUCCESS,
                    summary="served without a session",
                    observed="GET /api/admin/users -> 200",
                    origin="expectation",
                )
            ],
            causes=[root_cause] if root_cause is not None else [],
        )
    data = {
        "test_id": test_id,
        "name": name,
        "category": TestCategory.AUTHORIZATION,
        "outcome": outcome,
        "analysis": analysis,
        "duration_ms": 120.0,
        "git_commit": "7a91c2d",
        "git_branch": "main",
    }
    data.update(overrides)
    return TestResult(**data)


def run(*results: TestResult, run_id: str) -> RunSummary:
    return RunSummary(
        run_id=run_id,
        started_at="2026-08-25T12:00:00+00:00",
        target_url="http://localhost:5173",
        browser="chromium",
        results=list(results),
    )


def record(config: WebQAConfig, summary: RunSummary, history: History) -> None:
    """Record a run the way the CLI does: bugs first, then history."""
    previous = bug_reports.load(bug_reports.bugs_path(config)) or history.bug_collection()
    collection = bug_reports.build(summary, config, previous=previous)
    bug_reports.save(collection, bug_reports.bugs_path(config))
    history.record(summary, collection)


# -- runs -----------------------------------------------------------------


def test_a_run_is_recorded_with_its_results(config) -> None:
    with History(config) as history:
        history.record(run(result(), run_id="20260825-120000"))

        runs = history.recent_runs()
        assert len(runs) == 1
        assert runs[0].run_id == "20260825-120000"
        assert runs[0].failed == 1
        assert runs[0].git_commit == "7a91c2d"

        entries = history.test_history("TEST-006")
        assert [entry.outcome for entry in entries] == ["failed"]


def test_runs_come_back_newest_first(config) -> None:
    with History(config) as history:
        history.record(run(result(), run_id="20260825-120000"))
        history.record(run(result(), run_id="20260825-130000"))

        assert [r.run_id for r in history.recent_runs()] == [
            "20260825-130000",
            "20260825-120000",
        ]
        assert history.stats()["runs"] == 2


def test_recording_the_same_run_twice_does_not_duplicate_it(config) -> None:
    summary = run(result(), run_id="20260825-120000")
    with History(config) as history:
        history.record(summary)
        history.record(summary)

        assert history.stats()["runs"] == 1
        assert len(history.test_history("TEST-006")) == 1


def test_the_cause_is_stored_with_the_result(config) -> None:
    with History(config) as history:
        history.record(run(result(root_cause=cause()), run_id="20260825-120000"))

        entry = history.test_history("TEST-006")[0]
        assert entry.cause_summary == "GET /api/admin/users has no authentication check"
        assert entry.cause_confidence == "confirmed"


# -- change detection -----------------------------------------------------


def test_a_fix_since_the_previous_run_is_detected(config) -> None:
    with History(config) as history:
        history.record(run(result(outcome=Outcome.FAILED), run_id="20260825-120000"))

        latest = run(result(outcome=Outcome.PASSED), run_id="20260825-130000")
        changes = history.changes_since_previous(latest)

        assert len(changes) == 1
        assert changes[0].is_fix and not changes[0].is_regression
        assert changes[0].was == "failed" and changes[0].now == "passed"


def test_a_regression_since_the_previous_run_is_detected(config) -> None:
    with History(config) as history:
        history.record(run(result(outcome=Outcome.PASSED), run_id="20260825-120000"))

        latest = run(result(outcome=Outcome.FAILED), run_id="20260825-130000")
        changes = history.changes_since_previous(latest)

        assert changes[0].is_regression


def test_a_test_with_no_history_is_not_reported_as_changed(config) -> None:
    """Nothing to compare against is not a transition."""
    with History(config) as history:
        history.record(run(result("TEST-006"), run_id="20260825-120000"))

        latest = run(result("TEST-099", outcome=Outcome.PASSED), run_id="20260825-130000")

        assert history.changes_since_previous(latest) == []


def test_the_first_run_reports_no_changes(config) -> None:
    with History(config) as history:
        assert history.changes_since_previous(run(result(), run_id="20260825-120000")) == []


def test_a_rerun_is_compared_against_the_run_before_it(config) -> None:
    """Recording must not make a run its own predecessor."""
    with History(config) as history:
        history.record(run(result(outcome=Outcome.FAILED), run_id="20260825-120000"))
        latest = run(result(outcome=Outcome.PASSED), run_id="20260825-130000")
        history.record(latest)

        changes = history.changes_since_previous(latest)

        assert len(changes) == 1 and changes[0].is_fix


# -- bugs over time -------------------------------------------------------


def test_a_bug_accumulates_sightings(config) -> None:
    with History(config) as history:
        record(config, run(result(root_cause=cause()), run_id="20260825-120000"), history)
        record(config, run(result(root_cause=cause()), run_id="20260825-130000"), history)

        bugs = history.bugs()
        assert len(bugs) == 1
        assert bugs[0].times_seen == 2
        assert [s.run_id for s in bugs[0].sightings] == [
            "20260825-120000",
            "20260825-130000",
        ]
        assert bugs[0].sightings[0].test_ids == ["TEST-006"]


def test_a_bug_that_stops_reproducing_records_where_it_stopped(config) -> None:
    with History(config) as history:
        record(config, run(result(root_cause=cause()), run_id="20260825-120000"), history)
        record(
            config,
            run(result(outcome=Outcome.PASSED), run_id="20260825-130000"),
            history,
        )

        bug = history.bug_history("BUG-001")
        assert bug is not None
        assert bug.status == "not_reproduced"
        assert bug.resolved_in_run == "20260825-130000"
        # The sighting from when it did reproduce is still there.
        assert len(bug.sightings) == 1


def test_a_bug_that_comes_back_is_reopened(config) -> None:
    with History(config) as history:
        record(config, run(result(root_cause=cause()), run_id="20260825-120000"), history)
        record(config, run(result(outcome=Outcome.PASSED), run_id="20260825-130000"), history)
        record(config, run(result(root_cause=cause()), run_id="20260825-140000"), history)

        bug = history.bug_history("BUG-001")
        assert bug.status == "open"
        assert bug.resolved_in_run is None
        assert len(bug.sightings) == 2


def test_ids_stay_stable_when_the_bug_file_is_deleted(config) -> None:
    """History is the fallback source of identity, so numbering is not reset."""
    with History(config) as history:
        record(config, run(result(root_cause=cause()), run_id="20260825-120000"), history)
        bug_reports.bugs_path(config).unlink()

        record(config, run(result(root_cause=cause()), run_id="20260825-130000"), history)

        assert [bug.bug_id for bug in history.bugs()] == ["BUG-001"]


# -- resilience -----------------------------------------------------------


def test_history_reads_as_empty_when_there_is_no_database(config) -> None:
    history = History(config)
    assert history.recent_runs() == []
    assert history.test_history("TEST-001") == []
    assert history.bug_collection() is None
    history.close()


def test_a_database_from_a_newer_webqa_is_refused(config) -> None:
    database = open_database(config)
    with database.session() as session:
        stamped = session.query(SchemaVersion).one()
        stamped.version = SCHEMA_VERSION + 1
    database.dispose()

    with pytest.raises(StorageError, match="newer WebQA"):
        open_database(config)


def test_a_failed_write_is_reported_rather_than_swallowed(config, monkeypatch) -> None:
    history = History(config)
    history.open()

    def explode(*args, **kwargs):
        raise RuntimeError("disk is on fire")

    monkeypatch.setattr("webqa.storage.repositories.runs.RunRepository.add", explode)

    assert history.record(run(result(), run_id="20260825-120000")) is False
    history.close()


def test_the_database_url_can_be_overridden(config, monkeypatch, tmp_path: Path) -> None:
    """Nothing is hard-coded to the project's sqlite file."""
    elsewhere = tmp_path / "elsewhere.sqlite"
    monkeypatch.setenv("WEBQA_DATABASE_URL", f"sqlite+pysqlite:///{elsewhere}")

    with History(config) as history:
        history.record(run(result(), run_id="20260825-120000"))

    assert elsewhere.is_file()
    assert not config.database_path.exists()
