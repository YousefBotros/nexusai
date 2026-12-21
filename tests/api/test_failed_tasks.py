"""P9-04: dead letters are listed per organization and replayed once, by an org admin."""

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
from nexusai.db.models.failed_task import FailedTask
from nexusai.db.session import create_session_factory
from nexusai.observability.worker_gauges import read_worker_gauges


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
    assert (resp.json()["status"], resp.json()["replayed_by"]) == ("replayed", str(admin.user_id))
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
    job.status = JobStatus.QUEUED.value  # the per-document retry got there first
    await session.commit()

    resp = await client.post(f"/api/v1/failed-tasks/{task.id}/replay", headers=admin.headers)

    assert resp.status_code == 409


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
