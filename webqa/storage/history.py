"""The history facade.

One object the rest of WebQA uses to remember and recall runs. It owns the
session lifetime so no caller has to, and it fails soft: history is valuable,
but a database problem must never lose a run that already happened. Every
write returns whether it succeeded, and the CLI says so when it did not.
"""

from __future__ import annotations

from dataclasses import dataclass

from webqa.config.models import WebQAConfig
from webqa.reports.models import BugCollection
from webqa.storage.database import Database, StorageError, open_database
from webqa.storage.repositories.bugs import BugHistory, BugRepository
from webqa.storage.repositories.runs import (
    LastOutcome,
    ResultRecord,
    RunRecord,
    RunRepository,
)
from webqa.util.logging import get_logger

log = get_logger("storage.history")


@dataclass
class Change:
    """A test whose outcome differs from the previous run."""

    test_id: str
    name: str
    was: str
    now: str

    @property
    def is_regression(self) -> bool:
        return self.was == "passed" and self.now in {"failed", "error"}

    @property
    def is_fix(self) -> bool:
        return self.was in {"failed", "error"} and self.now == "passed"


class History:
    """Reads and writes the project's test history."""

    def __init__(self, config: WebQAConfig, database: Database | None = None) -> None:
        self.config = config
        self._database = database
        self._owned = database is None

    def __enter__(self) -> History:
        self.open()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def open(self) -> Database:
        if self._database is None:
            self._database = open_database(self.config)
            self._owned = True
        return self._database

    def close(self) -> None:
        if self._database is not None and self._owned:
            self._database.dispose()
            self._database = None

    # -- writing -----------------------------------------------------------

    def record(self, summary, collection: BugCollection | None = None) -> bool:
        """Store a run and its bugs. Returns whether the write succeeded."""
        try:
            database = self.open()
            with database.session() as session:
                run_row = RunRepository(session).add(summary)
                if collection is not None:
                    BugRepository(session).record(collection, run_row)
            return True
        except StorageError as exc:
            log.warning("history not recorded: %s", exc)
            return False
        except Exception as exc:  # noqa: BLE001 - history must not lose a run
            log.warning("could not record history: %s", exc)
            return False

    # -- reading -----------------------------------------------------------

    def previous_outcomes(self, before_run_id: str | None = None) -> dict[str, str]:
        """How each test did in the run before *before_run_id*."""
        return self._read(lambda session: RunRepository(session).previous_outcomes(
            before_run_id
        ), default={})

    def changes_since_previous(self, summary) -> list[Change]:
        """Which tests changed outcome, compared with the run before this one.

        Only tests present in both runs are compared. A test that did not run
        last time has nothing to be compared against, and saying otherwise
        would invent a transition that was never observed.
        """
        previous = self.previous_outcomes(before_run_id=summary.run_id)
        if not previous:
            return []
        changes = []
        for result in summary.results:
            was = previous.get(result.test_id)
            if was is None or was == result.outcome.value:
                continue
            changes.append(
                Change(
                    test_id=result.test_id,
                    name=result.name,
                    was=was,
                    now=result.outcome.value,
                )
            )
        return changes

    def last_known_outcomes(self, limit_runs: int = 50) -> dict[str, LastOutcome]:
        """How each test did the last time it ran."""
        return self._read(
            lambda session: RunRepository(session).last_known_outcomes(limit_runs),
            default={},
        )

    def outcomes_in(self, run_id: str) -> dict[str, str]:
        """How each test did in one specific run."""
        return self._read(
            lambda session: RunRepository(session).outcomes_in(run_id), default={}
        )

    def recent_runs(self, limit: int = 20) -> list[RunRecord]:
        return self._read(lambda session: RunRepository(session).recent(limit), default=[])

    def test_history(self, test_id: str, limit: int = 20) -> list[ResultRecord]:
        return self._read(
            lambda session: RunRepository(session).history_for(test_id, limit), default=[]
        )

    def bugs(self) -> list[BugHistory]:
        return self._read(lambda session: BugRepository(session).all(), default=[])

    def bug_history(self, bug_id: str) -> BugHistory | None:
        return self._read(
            lambda session: BugRepository(session).by_bug_id(bug_id), default=None
        )

    def bug_collection(self) -> BugCollection | None:
        """Known bugs, for keeping ids stable when `bugs.json` is missing."""
        collection = self._read(
            lambda session: BugRepository(session).as_collection(), default=None
        )
        if collection is None or not collection.bugs:
            return None
        return collection

    def stats(self) -> dict[str, int]:
        def read(session) -> dict[str, int]:
            return {
                "runs": RunRepository(session).count(),
                "open_bugs": BugRepository(session).open_count(),
            }

        return self._read(read, default={"runs": 0, "open_bugs": 0})

    # -- internals ---------------------------------------------------------

    def _read(self, operation, default):
        """Run a read, returning *default* when history is unavailable.

        A missing or unreadable database means "nothing is known", which is
        different from "nothing happened" -- callers phrase it that way.
        """
        try:
            database = self.open()
            with database.session() as session:
                return operation(session)
        except Exception as exc:  # noqa: BLE001
            log.debug("history unavailable: %s", exc)
            return default


def record_run(summary, collection: BugCollection | None, config: WebQAConfig) -> bool:
    """Record one run, opening and closing the database around it."""
    with History(config) as history:
        return history.record(summary, collection)
