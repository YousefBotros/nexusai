"""Dead letters (P9-04): background work that used up its retries.

Celery never retries on its own here; Postgres is the retry scheduler (`ingestion_jobs`). When a
job fails for good (attempts exhausted, or a permanent error) a row is written in the same
transaction, so the failure stays on record after the job itself is retried. An org admin lists
them and replays one. A dead letter is closed, never deleted, so it stays as history; its
`resolution` says how: replayed here, retried from the document, superseded by a newer version
of the document, or the document deleted. Only open (`dead`) rows count as a backlog.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.db.base import TenantModel, check_in


class FailedTaskKind(StrEnum):
    INGESTION = "ingestion"


class FailedTaskStatus(StrEnum):
    DEAD = "dead"  # open: waiting for someone to look at it
    CLOSED = "closed"


class FailedTaskResolution(StrEnum):
    REPLAYED = "replayed"  # requeued from the dead-letter list
    RETRIED = "retried"  # requeued another way (the per-document retry)
    SUPERSEDED = "superseded"  # a newer version of the document exists; replaying would undo it
    DOCUMENT_DELETED = "document_deleted"


class FailedTask(TenantModel):
    __tablename__ = "failed_tasks"
    __table_args__ = (
        Index("ix_failed_tasks_org_id_status_created_at", "org_id", "status", "created_at"),
        CheckConstraint(check_in("kind", FailedTaskKind), name="kind"),
        CheckConstraint(check_in("status", FailedTaskStatus), name="status"),
        CheckConstraint(check_in("resolution", FailedTaskResolution), name="resolution"),
        # Closed rows say how; open rows have nothing to say yet.
        CheckConstraint("(status = 'dead') = (resolution IS NULL)", name="closed_has_resolution"),
    )

    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    # The work to replay: for ingestion, the ingestion job.
    reference_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    # Exception type and stage only, like ingestion_jobs.last_error: never document text.
    error: Mapped[str] = mapped_column(String(500), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=FailedTaskStatus.DEAD.value
    )
    resolution: Mapped[str | None] = mapped_column(String(20), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The user who closed it; None when the system did (for example on deletion by a job).
    closed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
