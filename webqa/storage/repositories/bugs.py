"""Bug history.

A bug's identity is its fingerprint, so the same defect found in twenty runs
is one row with twenty sightings. That is what makes "when did this appear?"
and "which commit was it last seen against?" answerable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from webqa.reports.models import BugCollection, BugReport, BugStatus
from webqa.storage.models import BugRow, RunRow, SightingRow
from webqa.util.logging import get_logger

log = get_logger("storage.bugs")


@dataclass
class SightingRecord:
    run_id: str
    started_at: str
    test_ids: list[str] = field(default_factory=list)
    evidence_dir: str | None = None
    git_commit: str | None = None


@dataclass
class BugHistory:
    """What is known about one bug over time."""

    bug_id: str
    fingerprint: str
    title: str
    severity: str
    status: str
    times_seen: int
    first_seen_run: str
    last_seen_run: str
    resolved_in_run: str | None = None
    sightings: list[SightingRecord] = field(default_factory=list)


class BugRepository:
    """Stores and reads bug history."""

    def __init__(self, session: Session) -> None:
        self.session = session

    # -- writing -----------------------------------------------------------

    def record(self, collection: BugCollection, run: RunRow) -> None:
        """Persist a run's bugs, adding a sighting for each one reproduced."""
        for bug in collection.bugs:
            row = self._row_for(bug)
            reproduced = bug.status is BugStatus.OPEN and bug.last_seen_run == run.run_id
            _apply(row, bug, reproduced=reproduced, run_id=run.run_id)
            if reproduced:
                self._add_sighting(row, bug, run)
        self.session.flush()

    def _row_for(self, bug: BugReport) -> BugRow:
        row = self.session.scalars(
            select(BugRow).where(BugRow.fingerprint == bug.fingerprint)
        ).first()
        if row is None:
            row = BugRow(fingerprint=bug.fingerprint, bug_id=bug.id)
            self.session.add(row)
        return row

    def _add_sighting(self, row: BugRow, bug: BugReport, run: RunRow) -> None:
        """One sighting per bug per run; re-recording a run replaces it."""
        self.session.flush()
        existing = [s for s in row.sightings if s.run_pk == run.id]
        for sighting in existing:
            self.session.delete(sighting)
            row.sightings.remove(sighting)
        row.sightings.append(
            SightingRow(
                run=run,
                test_ids=",".join(bug.test_ids),
                evidence_dir=bug.evidence_dir,
                observed="\n".join(bug.observed[:4]),
                git_commit=bug.git_commit,
            )
        )

    # -- reading -----------------------------------------------------------

    def all(self) -> list[BugHistory]:
        rows = self.session.scalars(select(BugRow).order_by(BugRow.id)).all()
        return [self._history(row) for row in rows]

    def by_bug_id(self, bug_id: str) -> BugHistory | None:
        wanted = _normalise(bug_id)
        for row in self.session.scalars(select(BugRow)).all():
            if _normalise(row.bug_id) == wanted:
                return self._history(row)
        return None

    def open_count(self) -> int:
        rows = self.session.scalars(
            select(BugRow).where(BugRow.status == BugStatus.OPEN.value)
        ).all()
        return len(rows)

    def known_ids(self) -> dict[str, str]:
        """fingerprint -> bug id, so ids stay stable even without `bugs.json`."""
        return {
            row.fingerprint: row.bug_id
            for row in self.session.scalars(select(BugRow)).all()
        }

    def as_collection(self) -> BugCollection:
        """History rebuilt into a collection, for id assignment.

        Only the fields identity depends on are filled: this is a seed for the
        next run's numbering, not a substitute for the run's own reports.
        """
        collection = BugCollection()
        for row in self.session.scalars(select(BugRow).order_by(BugRow.id)).all():
            collection.bugs.append(
                BugReport(
                    id=row.bug_id,
                    fingerprint=row.fingerprint,
                    title=row.title,
                    severity=row.severity,
                    category=row.category,
                    confidence=row.confidence,
                    status=row.status,
                    first_seen_at=row.first_seen_at,
                    last_seen_at=row.last_seen_at,
                    first_seen_run=row.first_seen_run,
                    last_seen_run=row.last_seen_run,
                    times_seen=row.times_seen,
                )
            )
        return collection

    def _history(self, row: BugRow) -> BugHistory:
        sightings = sorted(row.sightings, key=lambda s: s.id)
        return BugHistory(
            bug_id=row.bug_id,
            fingerprint=row.fingerprint,
            title=row.title,
            severity=row.severity,
            status=row.status,
            times_seen=row.times_seen,
            first_seen_run=row.first_seen_run,
            last_seen_run=row.last_seen_run,
            resolved_in_run=row.resolved_in_run,
            sightings=[
                SightingRecord(
                    run_id=sighting.run.run_id,
                    started_at=sighting.run.started_at,
                    test_ids=[t for t in sighting.test_ids.split(",") if t],
                    evidence_dir=sighting.evidence_dir,
                    git_commit=sighting.git_commit,
                )
                for sighting in sightings
            ],
        )


def _apply(row: BugRow, bug: BugReport, reproduced: bool, run_id: str) -> None:
    row.bug_id = bug.id
    row.title = bug.title
    row.severity = bug.severity.value
    row.category = bug.category
    row.confidence = bug.confidence.value
    row.status = bug.status.value
    row.times_seen = bug.times_seen
    row.first_seen_at = bug.first_seen_at
    row.last_seen_at = bug.last_seen_at
    row.first_seen_run = bug.first_seen_run
    row.last_seen_run = bug.last_seen_run
    if bug.sources:
        row.source_file = bug.sources[0].file
        row.source_line = bug.sources[0].line
    if reproduced:
        # It is back: whatever run had closed it no longer applies.
        row.resolved_in_run = None
    elif bug.status is BugStatus.NOT_REPRODUCED and row.resolved_in_run is None:
        row.resolved_in_run = run_id


def _normalise(value: str) -> str:
    text = str(value).strip().lower().removeprefix("bug-")
    return text.lstrip("0") or "0"
