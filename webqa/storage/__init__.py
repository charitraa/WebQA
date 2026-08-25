"""Test history.

Runs, results and bugs are kept in SQLite so WebQA can answer questions across
time: what changed since the last run, when a defect first appeared, which
commit it was last seen against.

Everything goes through :mod:`webqa.storage.repositories`; no module above this
package sees a session or a row. The URL comes from configuration, so moving to
PostgreSQL is a setting rather than a rewrite.
"""

from webqa.storage.database import Database, StorageError, open_database
from webqa.storage.history import History, record_run

__all__ = ["Database", "History", "StorageError", "open_database", "record_run"]
