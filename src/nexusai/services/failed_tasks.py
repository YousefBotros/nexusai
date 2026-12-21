"""Dead letters: list, replay, close (P9-04). Org admins only (`tasks:manage`).

A replay puts the work back on its normal path with a fresh attempt budget, exactly as the
per-document retry does; the dispatcher picks it up on its next pass. A dead letter is closed,
never deleted: by the replay, by the per-document retry, when a newer version of its document
exists, or when its document is deleted. Every way out of `dead` goes through `close_open`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from nexusai.core.constants import IngestionStatus, JobStatus
from nexusai.core.exceptions import ConflictError
from nexusai.core.pagination import PageParams
from nexusai.db.models.document import DocumentVersion, IngestionJob
from nexusai.db.models.failed_task import (
    FailedTask,
    FailedTaskKind,
    FailedTaskResolution,
    FailedTaskStatus,
)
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


async def close_open(
    session: AsyncSession,
    org_id: uuid.UUID,
    resolution: FailedTaskResolution,
    *,
    closed_by: uuid.UUID | None,
    reference_ids: Sequence[uuid.UUID] = (),
    document_id: uuid.UUID | None = None,
) -> None:
    """Close this organization's open dead letters for these jobs or this document, in the
    caller's transaction. Scoped by `org_id` like a repository: never another tenant's rows."""
    match: list[ColumnElement[bool]] = []
    if reference_ids:
        match.append(FailedTask.reference_id.in_(list(reference_ids)))
    if document_id is not None:
        match.append(FailedTask.document_id == document_id)
    if not match:
        return
    await session.execute(
        update(FailedTask)
        .where(
            FailedTask.org_id == org_id,
            FailedTask.status == FailedTaskStatus.DEAD.value,
            or_(*match),
        )
        .values(
            status=FailedTaskStatus.CLOSED.value,
            resolution=resolution.value,
            closed_at=datetime.now(UTC),
            closed_by=closed_by,
        )
        .execution_options(synchronize_session=False)
    )


async def replay_failed_task(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, task_id: uuid.UUID
) -> FailedTask:
    """404 for another organization's task (the repository is org-scoped). 409 if it is closed
    already, or if replaying it would be wrong: its job was retried another way, or its document
    has a newer version (completing the old one would make it current again). Those two close
    the dead letter, so it does not stay in the backlog, and are committed before the 409."""
    task = await FailedTaskRepository(session, org_id).require(task_id)
    if task.status != FailedTaskStatus.DEAD.value:
        raise ConflictError("this dead letter is already closed")
    if task.kind == FailedTaskKind.INGESTION.value:
        job = await session.scalar(
            select(IngestionJob)
            .where(IngestionJob.id == task.reference_id, IngestionJob.org_id == org_id)
            .with_for_update()
        )
        version = (
            await session.scalar(
                select(DocumentVersion).where(
                    DocumentVersion.id == job.document_version_id, DocumentVersion.org_id == org_id
                )
            )
            if job is not None
            else None
        )
        refusal = await _replay_refusal(session, org_id, job, version)
        if refusal is not None:
            resolution, message = refusal
            await close_open(
                session, org_id, resolution, closed_by=user_id, reference_ids=[task.reference_id]
            )
            await session.commit()
            raise ConflictError(message)
        assert job is not None
        requeue_failed_job(job, version)
    await close_open(
        session,
        org_id,
        FailedTaskResolution.REPLAYED,
        closed_by=user_id,
        reference_ids=[task.reference_id],
    )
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


async def _replay_refusal(
    session: AsyncSession,
    org_id: uuid.UUID,
    job: IngestionJob | None,
    version: DocumentVersion | None,
) -> tuple[FailedTaskResolution, str] | None:
    if job is None or version is None or job.status != JobStatus.FAILED.value:
        return (
            FailedTaskResolution.RETRIED,
            "the job is no longer failed; it was retried another way",
        )
    newest = await session.scalar(
        select(func.max(DocumentVersion.version_number)).where(
            DocumentVersion.org_id == org_id, DocumentVersion.document_id == version.document_id
        )
    )
    if newest is not None and newest > version.version_number:
        return (
            FailedTaskResolution.SUPERSEDED,
            "a newer version of this document exists; replaying would replace it",
        )
    return None
