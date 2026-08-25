"""Repositories.

The only code that talks to the database. Everything above this layer works
with WebQA's own models -- :class:`~webqa.tests.results.RunSummary`,
:class:`~webqa.reports.models.BugReport` -- and never sees a row or a session.
"""

from webqa.storage.repositories.bugs import BugRepository
from webqa.storage.repositories.runs import RunRepository

__all__ = ["BugRepository", "RunRepository"]
