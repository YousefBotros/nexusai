"""Dead letters: list and replay (P9-04). Org admins only (`tasks:manage`).

A replay puts the work back on its normal path with a fresh attempt budget, exactly as the
per-document retry does; the dispatcher picks it up on its next pass. The dead letter is kept,
marked as replayed by whom and when, and the replay is audited.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import IngestionStatus, JobStatus
from nexusai.core.exceptions import ConflictError
from nexusai.core.pagination import PageParams
from nexusai.db.models.document import DocumentVersion, IngestionJob
from nexusai.db.models.failed_task import FailedTask, FailedTaskKind, FailedTaskStatus
from nexusai.db.repositories.audit import AuditLogRepository
from nexusai.db.repositories.failed_task import FailedTaskRepository
from nexusai.services.audit import audit_entry


async def list_failed_tasks(
    session: AsyncSession, org_id: uuid.UUID, params: PageParams, *, status: str | None
) -> tuple[Sequence[FailedTask], int]:
    filters = {"status": status} if status else None
    return await FailedTaskRepository(session, org_id).list_page(
        params, filters=filters, order_by="created_at", descending=True
    )


def requeue_failed_job(job: IngestionJob, version: DocumentVersion | None) -> None:
    """Back to queued with a fresh attempt budget; `last_error` stays for diagnosis. Shared by
    the per-document retry and the dead-letter replay."""
    job.status = JobStatus.QUEUED.value
    job.attempts = 0
    job.finished_at = None
    job.lease_owner = None
    job.lease_expires_at = None
    job.next_retry_at = None
    if version is not None and not version.is_current:
        version.ingestion_status = IngestionStatus.QUEUED.value


async def replay_failed_task(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, task_id: uuid.UUID
) -> FailedTask:
    """404 for another organization's task (the repository is org-scoped); 409 if it was
    replayed already, or its job is no longer failed (retried another way)."""
    task = await FailedTaskRepository(session, org_id).require(task_id)
    if task.status != FailedTaskStatus.DEAD.value:
        raise ConflictError("this task has already been replayed")
    if task.kind == FailedTaskKind.INGESTION.value:
        job = await session.scalar(
            select(IngestionJob)
            .where(IngestionJob.id == task.reference_id, IngestionJob.org_id == org_id)
            .with_for_update()
        )
        if job is None or job.status != JobStatus.FAILED.value:
            raise ConflictError("the job is no longer failed; it was retried another way")
        version = await session.scalar(
            select(DocumentVersion).where(
                DocumentVersion.id == job.document_version_id, DocumentVersion.org_id == org_id
            )
        )
        requeue_failed_job(job, version)
    task.status = FailedTaskStatus.REPLAYED.value
    task.replayed_at = datetime.now(UTC)
    task.replayed_by = user_id
    AuditLogRepository(session, org_id).add(
        audit_entry(
            org_id=org_id,
            actor_user_id=user_id,
            action="failed_task.replayed",
            resource_type="failed_task",
            resource_id=task.id,
            detail={"kind": task.kind, "reference_id": str(task.reference_id)},
        )
    )
    await session.commit()
    await session.refresh(task)  # commit expired it; the response reads every column
    return task
