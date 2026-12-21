"""P9-04: dead letters are listed per organization, replayed once by an org admin, and closed
(never left open) when the work is retried another way, superseded or deleted."""

from __future__ import annotations

import uuid

from httpx import AsyncClient
from prometheus_client import REGISTRY
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.api.test_answers import org_with_employee
from tests.integration.test_access_resolution import make_doc

from nexusai.core.constants import AccessLevel, JobStatus
from nexusai.db.models.audit import AuditLog
from nexusai.db.models.document import DocumentVersion, IngestionJob
from nexusai.db.models.failed_task import FailedTask, FailedTaskResolution
from nexusai.db.session import create_session_factory
from nexusai.observability.worker_gauges import read_worker_gauges
from nexusai.services.failed_tasks import close_open


async def dead_letter(session: AsyncSession, org_id: uuid.UUID, dept) -> FailedTask:  # type: ignore[no-untyped-def]
    doc = await make_doc(
        session,
        type("O", (), {"id": org_id})(),
        dept,
        f"D-{uuid.uuid4().hex[:6]}",
        access=AccessLevel.ALL_EMPLOYEES,
    )
    version = await session.scalar(
        select(DocumentVersion).where(DocumentVersion.document_id == doc.id)
    )
    assert version is not None
    job = IngestionJob(
        org_id=org_id,
        document_version_id=version.id,
        status=JobStatus.FAILED.value,
        attempts=5,
        max_attempts=5,
        last_error="EmbeddingError: ingestion stage failed",
    )
    session.add(job)
    await session.flush()
    task = FailedTask(
        org_id=org_id,
        kind="ingestion",
        reference_id=job.id,
        document_id=doc.id,
        error="maximum attempts exhausted",
        attempts=5,
    )
    session.add(task)
    await session.commit()
    await session.refresh(task)
    return task


async def test_an_org_admin_sees_only_their_organizations_dead_letters(
    client: AsyncClient, session: AsyncSession
) -> None:
    admin, _, dept = await org_with_employee(client, session, "dl-a")
    other, _, other_dept = await org_with_employee(client, session, "dl-b")
    mine = await dead_letter(session, admin.org_id, dept)
    await dead_letter(session, other.org_id, other_dept)

    body = (await client.get("/api/v1/failed-tasks", headers=admin.headers)).json()

    assert body["total"] == 1
    assert body["items"][0]["id"] == str(mine.id)
    assert body["items"][0]["status"] == "dead"


async def test_a_replay_requeues_the_job_with_a_fresh_budget_and_is_audited(
    client: AsyncClient, session: AsyncSession
) -> None:
    admin, _, dept = await org_with_employee(client, session, "dl-replay")
    task = await dead_letter(session, admin.org_id, dept)

    resp = await client.post(f"/api/v1/failed-tasks/{task.id}/replay", headers=admin.headers)

    assert resp.status_code == 200
    body = resp.json()
    assert (body["status"], body["resolution"]) == ("closed", "replayed")
    assert body["closed_by"] == str(admin.user_id)
    task_id, job_id = task.id, task.reference_id
    session.expire_all()  # read what the API committed, not this session's copy
    job = await session.get(IngestionJob, job_id)
    assert job is not None and (job.status, job.attempts) == (JobStatus.QUEUED.value, 0)
    assert job.last_error == "EmbeddingError: ingestion stage failed"  # kept for diagnosis
    audit = (
        await session.scalars(select(AuditLog).where(AuditLog.action == "failed_task.replayed"))
    ).one()
    assert (audit.org_id, audit.resource_id) == (admin.org_id, str(task_id))


async def test_a_task_is_replayed_only_once(client: AsyncClient, session: AsyncSession) -> None:
    admin, _, dept = await org_with_employee(client, session, "dl-twice")
    task = await dead_letter(session, admin.org_id, dept)
    url = f"/api/v1/failed-tasks/{task.id}/replay"

    await client.post(url, headers=admin.headers)
    again = await client.post(url, headers=admin.headers)

    assert again.status_code == 409


async def test_a_job_already_retried_another_way_is_not_replayed(
    client: AsyncClient, session: AsyncSession
) -> None:
    admin, _, dept = await org_with_employee(client, session, "dl-retried")
    task = await dead_letter(session, admin.org_id, dept)
    job = await session.get(IngestionJob, task.reference_id)
    assert job is not None
    job.status = JobStatus.QUEUED.value  # requeued some other way, outside the retry endpoint
    await session.commit()
    task_id = task.id

    resp = await client.post(f"/api/v1/failed-tasks/{task_id}/replay", headers=admin.headers)

    assert resp.status_code == 409
    assert await closed_as(session, task_id) == ("closed", "retried")  # not left in the backlog


async def test_another_organizations_task_is_not_found(
    client: AsyncClient, session: AsyncSession
) -> None:
    admin, _, _ = await org_with_employee(client, session, "dl-own")
    other, _, other_dept = await org_with_employee(client, session, "dl-theirs")
    theirs = await dead_letter(session, other.org_id, other_dept)

    resp = await client.post(f"/api/v1/failed-tasks/{theirs.id}/replay", headers=admin.headers)

    assert resp.status_code == 404
    theirs_id = theirs.id
    session.expire_all()
    assert (await session.get(FailedTask, theirs_id)).status == "dead"  # type: ignore[union-attr]


async def test_the_dead_letter_backlog_is_exported(
    client: AsyncClient, session: AsyncSession, engine: AsyncEngine
) -> None:
    admin, _, dept = await org_with_employee(client, session, "dl-gauge")
    await dead_letter(session, admin.org_id, dept)

    await read_worker_gauges(create_session_factory(engine), None)

    assert REGISTRY.get_sample_value("nexusai_failed_tasks_dead") == 1


async def closed_as(session: AsyncSession, task_id: uuid.UUID) -> tuple[str, str | None]:
    session.expire_all()
    task = await session.get(FailedTask, task_id)
    assert task is not None
    return task.status, task.resolution


async def test_an_old_version_is_not_replayed_over_a_newer_one(
    client: AsyncClient, session: AsyncSession
) -> None:
    """v1 failed for good, then v2 was uploaded: completing v1 now would make it current again
    and retire v2. The replay is refused and the dead letter closed as superseded."""
    admin, _, dept = await org_with_employee(client, session, "dl-newer")
    task = await dead_letter(session, admin.org_id, dept)
    task_id, job_id, document_id = task.id, task.reference_id, task.document_id
    session.add(
        DocumentVersion(
            org_id=admin.org_id,
            document_id=document_id,
            version_number=2,
            ingestion_status="QUEUED",
            is_current=False,
            filename="v2.pdf",
            file_type="PDF",
            size_bytes=1,
            content_sha256="b" * 64,
        )
    )
    await session.commit()

    resp = await client.post(f"/api/v1/failed-tasks/{task_id}/replay", headers=admin.headers)

    assert resp.status_code == 409
    assert await closed_as(session, task_id) == ("closed", "superseded")
    job = await session.get(IngestionJob, job_id)
    assert job is not None and job.status == JobStatus.FAILED.value  # not requeued


async def test_the_per_document_retry_closes_the_dead_letter(
    client: AsyncClient, session: AsyncSession
) -> None:
    admin, _, dept = await org_with_employee(client, session, "dl-doc-retry")
    task = await dead_letter(session, admin.org_id, dept)
    task_id, document_id = task.id, task.document_id

    resp = await client.post(f"/api/v1/documents/{document_id}/retry", headers=admin.headers)

    assert resp.status_code == 200
    assert await closed_as(session, task_id) == ("closed", "retried")


async def test_closing_by_document_touches_only_that_organizations_open_rows(
    client: AsyncClient, session: AsyncSession
) -> None:
    """What document deletion calls: the delete path itself needs Qdrant and is covered by the
    document API tests."""
    admin, _, dept = await org_with_employee(client, session, "dl-del")
    other, _, other_dept = await org_with_employee(client, session, "dl-del-other")
    mine = await dead_letter(session, admin.org_id, dept)
    theirs = await dead_letter(session, other.org_id, other_dept)
    mine_id, theirs_id, document_id = mine.id, theirs.id, mine.document_id

    await close_open(
        session,
        admin.org_id,
        FailedTaskResolution.DOCUMENT_DELETED,
        closed_by=admin.user_id,
        document_id=document_id,
    )
    # Another organization's row, even if a caller passed its document id, stays open.
    await close_open(
        session,
        admin.org_id,
        FailedTaskResolution.DOCUMENT_DELETED,
        closed_by=admin.user_id,
        document_id=theirs.document_id,
    )
    await session.commit()

    assert await closed_as(session, mine_id) == ("closed", "document_deleted")
    assert await closed_as(session, theirs_id) == ("dead", None)
