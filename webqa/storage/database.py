"""Database access.

History lives in SQLite by default, reached only through SQLAlchemy and the
repositories in :mod:`webqa.storage.repositories`. Nothing outside this package
writes SQL, and the URL comes from
:meth:`~webqa.config.models.WebQAConfig.database_url`, so pointing WebQA at
PostgreSQL later is a configuration change rather than a rewrite.

The schema is created on first use and stamped with a version. WebQA refuses
to write to a database written by a *newer* version of itself rather than
corrupting it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from webqa.config.models import WebQAConfig
from webqa.storage.models import Base, SchemaVersion
from webqa.util.logging import get_logger

log = get_logger("storage.database")

#: Bumped whenever the tables change. See ``webqa/storage/migrations``.
SCHEMA_VERSION = 1


class StorageError(RuntimeError):
    """The database cannot be used safely."""


@dataclass
class Database:
    """An open database plus its session factory."""

    engine: object
    session_factory: object
    url: str

    @contextmanager
    def session(self) -> Iterator[Session]:
        """A transactional scope. Rolls back on error, always closes."""
        session = self.session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def dispose(self) -> None:
        self.engine.dispose()


def open_database(config: WebQAConfig, create: bool = True) -> Database:
    """Open (and by default create) the project's history database."""
    url = config.database_url()
    if url.startswith("sqlite"):
        _ensure_parent(config.database_path)

    engine = create_engine(url, future=True)
    if create:
        Base.metadata.create_all(engine)

    database = Database(
        engine=engine, session_factory=sessionmaker(bind=engine, future=True), url=url
    )
    if create:
        _stamp_version(database)
    return database


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _stamp_version(database: Database) -> None:
    """Record the schema version, refusing a database from a newer WebQA."""
    with database.session() as session:
        stamped = session.scalars(select(SchemaVersion).limit(1)).first()
        if stamped is None:
            session.add(SchemaVersion(version=SCHEMA_VERSION))
            return
        if stamped.version > SCHEMA_VERSION:
            raise StorageError(
                f"{database.url} was written by a newer WebQA "
                f"(schema {stamped.version}, this build understands {SCHEMA_VERSION}). "
                "Upgrade WebQA, or point WEBQA_DATABASE_URL somewhere else."
            )
        if stamped.version < SCHEMA_VERSION:
            # No migration has been needed yet; when one is, it runs here.
            log.debug(
                "database is at schema %d, current is %d", stamped.version, SCHEMA_VERSION
            )
