"""Dead letters (P9-04): background work that used up its retries.

Celery never retries on its own here; Postgres is the retry scheduler (`ingestion_jobs`). When a
job fails for good (attempts exhausted, or a permanent error) a row is written in the same
transaction, so the failure stays on record after the job itself is retried. An org admin lists
them and replays one; the row then records who replayed it and when.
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
    DEAD = "dead"  # waiting for someone to look at it
    REPLAYED = "replayed"


class FailedTask(TenantModel):
    __tablename__ = "failed_tasks"
    __table_args__ = (
        Index("ix_failed_tasks_org_id_status_created_at", "org_id", "status", "created_at"),
        CheckConstraint(check_in("kind", FailedTaskKind), name="kind"),
        CheckConstraint(check_in("status", FailedTaskStatus), name="status"),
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
    replayed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replayed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
