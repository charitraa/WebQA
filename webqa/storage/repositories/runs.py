"""Run and result history."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from webqa.storage.models import ResultRow, RunRow
from webqa.tests.results import RunSummary, TestResult
from webqa.util.logging import get_logger

log = get_logger("storage.runs")


@dataclass
class RunRecord:
    """A stored run, in the shape the CLI wants to print."""

    run_id: str
    started_at: str
    target_url: str
    total: int
    passed: int
    failed: int
    errored: int
    skipped: int
    duration_ms: float
    git_commit: str | None = None
    git_branch: str | None = None

    @property
    def short_commit(self) -> str:
        return (self.git_commit or "")[:8]


@dataclass
class LastOutcome:
    """The most recent recorded outcome of one test, and where it came from."""

    outcome: str
    run_id: str
    name: str = ""


@dataclass
class ResultRecord:
    """One test's outcome in one run."""

    run_id: str
    started_at: str
    test_id: str
    name: str
    outcome: str
    duration_ms: float
    message: str = ""
    cause_summary: str | None = None
    cause_confidence: str | None = None
    evidence_dir: str | None = None
    git_commit: str | None = None

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"


class RunRepository:
    """Stores and reads run history."""

    def __init__(self, session: Session) -> None:
        self.session = session

    # -- writing -----------------------------------------------------------

    def add(self, summary: RunSummary) -> RunRow:
        """Record a run and every result in it.

        Re-recording the same ``run_id`` replaces its results rather than
        duplicating them, so a re-run that reuses an id stays consistent.
        """
        row = self.session.scalars(
            select(RunRow).where(RunRow.run_id == summary.run_id)
        ).first()
        if row is None:
            row = RunRow(run_id=summary.run_id)
            self.session.add(row)
        else:
            for existing in list(row.results):
                self.session.delete(existing)
            row.results.clear()

        first = summary.results[0] if summary.results else None
        row.started_at = summary.started_at
        row.duration_ms = summary.duration_ms
        row.target_url = summary.target_url
        row.browser = summary.browser
        row.seed = summary.seed
        row.total = summary.total
        row.passed = summary.passed
        row.failed = summary.failed
        row.errored = summary.errored
        row.skipped = summary.skipped
        row.git_commit = first.git_commit if first else None
        row.git_branch = first.git_branch if first else None
        row.git_dirty = bool(first.git_dirty) if first else False

        for result in summary.results:
            row.results.append(_result_row(result))
        self.session.flush()
        return row

    # -- reading -----------------------------------------------------------

    def recent(self, limit: int = 20) -> list[RunRecord]:
        rows = self.session.scalars(
            select(RunRow).order_by(RunRow.id.desc()).limit(limit)
        ).all()
        return [_run_record(row) for row in rows]

    def latest(self) -> RunRecord | None:
        rows = self.recent(limit=1)
        return rows[0] if rows else None

    def by_run_id(self, run_id: str) -> RunRecord | None:
        row = self.session.scalars(select(RunRow).where(RunRow.run_id == run_id)).first()
        return _run_record(row) if row is not None else None

    def history_for(self, test_id: str, limit: int = 20) -> list[ResultRecord]:
        """Every recorded outcome for one test, newest first."""
        rows = self.session.execute(
            select(ResultRow, RunRow)
            .join(RunRow, ResultRow.run_pk == RunRow.id)
            .where(ResultRow.test_id == test_id)
            .order_by(RunRow.id.desc())
            .limit(limit)
        ).all()
        return [_result_record(result, run) for result, run in rows]

    def previous_outcomes(self, before_run_id: str | None = None) -> dict[str, str]:
        """The outcome of every test as of the run before *before_run_id*.

        This is what makes "was failing, now passes" answerable without
        re-reading the whole history.
        """
        query = select(RunRow).order_by(RunRow.id.desc())
        if before_run_id:
            query = query.where(RunRow.run_id != before_run_id)
        row = self.session.scalars(query.limit(1)).first()
        if row is None:
            return {}
        return {result.test_id: result.outcome for result in row.results}

    def last_known_outcomes(self, limit_runs: int = 50) -> dict[str, LastOutcome]:
        """How each test did the last time it ran, across recent runs.

        The previous *run* is not the same thing as what was previously known:
        a test skipped in the last run may have failed in the one before, and
        that is still the last thing observed about it.
        """
        rows = self.session.scalars(
            select(RunRow).order_by(RunRow.id.desc()).limit(limit_runs)
        ).all()
        known: dict[str, LastOutcome] = {}
        for run in rows:
            for result in run.results:
                known.setdefault(
                    result.test_id,
                    LastOutcome(
                        outcome=result.outcome, run_id=run.run_id, name=result.name
                    ),
                )
        return known

    def outcomes_in(self, run_id: str) -> dict[str, str]:
        row = self.session.scalars(select(RunRow).where(RunRow.run_id == run_id)).first()
        if row is None:
            return {}
        return {result.test_id: result.outcome for result in row.results}

    def count(self) -> int:
        return len(self.session.scalars(select(RunRow.id)).all())


# -- conversion -----------------------------------------------------------


def _result_row(result: TestResult) -> ResultRow:
    cause = result.analysis.primary() if result.analysis else None
    source = cause.sources[0] if cause and cause.sources else None
    return ResultRow(
        test_id=result.test_id,
        name=result.name,
        category=result.category.value,
        outcome=result.outcome.value,
        duration_ms=result.duration_ms,
        message=result.message,
        final_url=result.final_url,
        evidence_dir=result.evidence_dir,
        screenshot=result.screenshot,
        cause_summary=cause.summary if cause else None,
        cause_category=cause.category if cause else None,
        cause_confidence=cause.confidence.value if cause else None,
        source_file=source.file if source else None,
        source_line=source.line if source else None,
    )


def _run_record(row: RunRow) -> RunRecord:
    return RunRecord(
        run_id=row.run_id,
        started_at=row.started_at,
        target_url=row.target_url,
        total=row.total,
        passed=row.passed,
        failed=row.failed,
        errored=row.errored,
        skipped=row.skipped,
        duration_ms=row.duration_ms,
        git_commit=row.git_commit,
        git_branch=row.git_branch,
    )


def _result_record(result: ResultRow, run: RunRow) -> ResultRecord:
    return ResultRecord(
        run_id=run.run_id,
        started_at=run.started_at,
        test_id=result.test_id,
        name=result.name,
        outcome=result.outcome,
        duration_ms=result.duration_ms,
        message=result.message,
        cause_summary=result.cause_summary,
        cause_confidence=result.cause_confidence,
        evidence_dir=result.evidence_dir,
        git_commit=run.git_commit,
    )
