"""The history schema.

Four tables, and the shape of them follows the questions history has to
answer: what has been run, how each test did, which defects exist, and when
each defect was seen.

Nothing here duplicates evidence. Screenshots, DOM snapshots and traces stay
on disk in their bundles; the database records *where* they are, so history
stays small enough to keep for a long time.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


class SchemaVersion(Base):
    __tablename__ = "schema_version"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    stamped_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class RunRow(Base):
    """One `webqa test` invocation."""

    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    started_at: Mapped[str] = mapped_column(String(40), default="")
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    target_url: Mapped[str] = mapped_column(String(500), default="")
    browser: Mapped[str] = mapped_column(String(32), default="")
    seed: Mapped[int | None] = mapped_column(Integer, nullable=True)

    total: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    errored: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)

    git_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(200), nullable=True)
    git_dirty: Mapped[bool] = mapped_column(Boolean, default=False)

    results: Mapped[list[ResultRow]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    sightings: Mapped[list[SightingRow]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class ResultRow(Base):
    """One test's outcome in one run."""

    __tablename__ = "test_results"
    __table_args__ = (UniqueConstraint("run_pk", "test_id", name="uq_result_per_run"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_pk: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    test_id: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    category: Mapped[str] = mapped_column(String(32), default="")
    outcome: Mapped[str] = mapped_column(String(16), index=True)
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    message: Mapped[str] = mapped_column(Text, default="")
    final_url: Mapped[str] = mapped_column(String(500), default="")

    #: Where the evidence for this result lives, if any was kept.
    evidence_dir: Mapped[str | None] = mapped_column(String(500), nullable=True)
    screenshot: Mapped[str | None] = mapped_column(String(500), nullable=True)

    #: The debugger's headline conclusion, flattened for querying.
    cause_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    cause_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cause_confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    source_line: Mapped[int | None] = mapped_column(Integer, nullable=True)

    run: Mapped[RunRow] = relationship(back_populates="results")


class BugRow(Base):
    """A defect, identified across runs by its fingerprint."""

    __tablename__ = "bugs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    bug_id: Mapped[str] = mapped_column(String(16), index=True)
    title: Mapped[str] = mapped_column(Text, default="")
    severity: Mapped[str] = mapped_column(String(16), index=True)
    category: Mapped[str] = mapped_column(String(64), default="")
    confidence: Mapped[str] = mapped_column(String(16), default="unknown")
    status: Mapped[str] = mapped_column(String(24), default="open", index=True)

    first_seen_run: Mapped[str] = mapped_column(String(32), default="")
    last_seen_run: Mapped[str] = mapped_column(String(32), default="")
    first_seen_at: Mapped[str] = mapped_column(String(40), default="")
    last_seen_at: Mapped[str] = mapped_column(String(40), default="")
    times_seen: Mapped[int] = mapped_column(Integer, default=1)

    source_file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    source_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The run in which the bug stopped reproducing, when that has happened.
    resolved_in_run: Mapped[str | None] = mapped_column(String(32), nullable=True)

    sightings: Mapped[list[SightingRow]] = relationship(
        back_populates="bug", cascade="all, delete-orphan"
    )


class SightingRow(Base):
    """One run in which a bug was reproduced."""

    __tablename__ = "bug_sightings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bug_pk: Mapped[int] = mapped_column(ForeignKey("bugs.id"), index=True)
    run_pk: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    test_ids: Mapped[str] = mapped_column(String(500), default="")
    evidence_dir: Mapped[str | None] = mapped_column(String(500), nullable=True)
    observed: Mapped[str] = mapped_column(Text, default="")
    git_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)

    bug: Mapped[BugRow] = relationship(back_populates="sightings")
    run: Mapped[RunRow] = relationship(back_populates="sightings")
