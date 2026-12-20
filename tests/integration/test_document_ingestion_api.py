"""Status, manual retry, re-index and delete: authorization, state rules and failure handling.

Builds on the Task 5 fixtures. Qdrant is replaced by a fake here; the live Qdrant behaviour is
verified separately against the real server.
"""

# pytest injects fixtures by parameter name, which the linter reads as a redefinition.
# ruff: noqa: F811
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import Tenant
from tests.integration.test_document_api import stored_files, upload, world  # noqa: F401
from tests.unit.ingestion.builders import make_pdf

from nexusai.db.models.audit import AuditLog
from nexusai.db.models.document import IngestionJob
from nexusai.ingestion import vector_store as vector_store_module


class FakeQdrant:
    deleted: list[uuid.UUID] = []
    hybrid_deleted: list[str] = []
    fail_delete = False

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        self.client = self

    def collection_exists(self, name: str) -> bool:
        return True

    def delete_document(self, document_id: uuid.UUID) -> None:
        if FakeQdrant.fail_delete:
            raise ConnectionError("qdrant unreachable")
        FakeQdrant.deleted.append(document_id)

    def delete(self, collection_name: str, points_selector: object, wait: bool = True) -> None:
        """The hybrid collection is cleaned too; record it so tests can see both deletions."""
        if FakeQdrant.fail_delete:
            raise ConnectionError("qdrant unreachable")
        FakeQdrant.hybrid_deleted.append(collection_name)

    def close(self) -> None:
        return None


@pytest.fixture
def fake_qdrant(monkeypatch: pytest.MonkeyPatch) -> type[FakeQdrant]:
    FakeQdrant.deleted = []
    FakeQdrant.hybrid_deleted = []
    FakeQdrant.fail_delete = False
    monkeypatch.setattr(vector_store_module, "QdrantVectorStore", FakeQdrant)
    return FakeQdrant


async def first_job(session: AsyncSession, doc_id: str) -> IngestionJob:
    from nexusai.db.models.document import DocumentVersion

    version = (
        await session.scalars(
            select(DocumentVersion)
            .where(DocumentVersion.document_id == uuid.UUID(doc_id))
            .order_by(DocumentVersion.version_number.desc())
        )
    ).first()
    assert version is not None
    job = (
        await session.scalars(
            select(IngestionJob).where(IngestionJob.document_version_id == version.id)
        )
    ).first()
    assert job is not None
    return job


async def make_failed(session: AsyncSession, doc_id: str) -> IngestionJob:
    job = await first_job(session, doc_id)
    job.status = "FAILED"
    job.attempts = 3
    job.last_error = "PermanentEmbeddingError: ingestion stage failed"
    job.finished_at = datetime.now(UTC)
    await session.commit()
    return job


# ---- status -------------------------------------------------------------------
async def test_status_reports_queued_job_to_an_authorized_caller(
    client: AsyncClient,
    world,
    session: AsyncSession,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    resp = await client.get(f"/api/v1/documents/{doc['id']}/status", headers=world["admin"].headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "QUEUED" and body["attempts"] == 0
    assert body["next_retry_at"] is None and body["last_error"] is None


async def test_status_is_hidden_from_another_tenant_and_other_departments(
    client: AsyncClient,
    world,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    assert (
        await client.get(f"/api/v1/documents/{doc['id']}/status", headers=world["other"].headers)
    ).status_code == 404
    assert (
        await client.get(
            f"/api/v1/documents/{doc['id']}/status", headers=world["fin_admin"].headers
        )
    ).status_code == 404


async def test_status_for_an_unknown_document_is_404(client: AsyncClient, world) -> None:  # noqa: F811
    resp = await client.get(
        f"/api/v1/documents/{uuid.uuid4()}/status", headers=world["admin"].headers
    )
    assert resp.status_code == 404


async def test_status_exposes_no_storage_path_or_internal_detail(
    client: AsyncClient,
    world,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    text = (
        await client.get(f"/api/v1/documents/{doc['id']}/status", headers=world["admin"].headers)
    ).text
    assert "storage_key" not in text and "lease_owner" not in text and "/storage" not in text


# ---- manual retry -------------------------------------------------------------
async def test_retry_requeues_a_failed_job_and_keeps_the_failure_history(
    client: AsyncClient,
    world,
    session: AsyncSession,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    await make_failed(session, doc["id"])
    resp = await client.post(f"/api/v1/documents/{doc['id']}/retry", headers=world["admin"].headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "QUEUED" and body["attempts"] == 0
    assert body["last_error"] == "PermanentEmbeddingError: ingestion stage failed"


async def test_retry_is_refused_unless_the_job_failed(client: AsyncClient, world) -> None:  # noqa: F811
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    resp = await client.post(f"/api/v1/documents/{doc['id']}/retry", headers=world["admin"].headers)
    assert resp.status_code == 409


async def test_retry_is_scoped_by_tenant_and_department(
    client: AsyncClient,
    world,
    session: AsyncSession,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    await make_failed(session, doc["id"])
    assert (
        await client.post(f"/api/v1/documents/{doc['id']}/retry", headers=world["other"].headers)
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/documents/{doc['id']}/retry", headers=world["fin_admin"].headers
        )
    ).status_code == 404
    assert (
        await client.post(f"/api/v1/documents/{doc['id']}/retry", headers=world["employee"].headers)
    ).status_code == 403


# ---- re-index -----------------------------------------------------------------
async def test_reindex_creates_one_active_job_and_refuses_a_second(
    client: AsyncClient,
    world,
    session: AsyncSession,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    await make_failed(session, doc["id"])
    first = await client.post(
        f"/api/v1/documents/{doc['id']}/reindex", headers=world["admin"].headers
    )
    assert first.status_code == 200, first.text
    second = await client.post(
        f"/api/v1/documents/{doc['id']}/reindex", headers=world["admin"].headers
    )
    assert second.status_code == 409


async def test_reindex_is_tenant_scoped(client: AsyncClient, world) -> None:  # noqa: F811
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    resp = await client.post(
        f"/api/v1/documents/{doc['id']}/reindex", headers=world["other"].headers
    )
    assert resp.status_code == 404


# ---- delete -------------------------------------------------------------------
async def test_delete_removes_metadata_file_and_vectors(
    client: AsyncClient,
    world,
    session: AsyncSession,
    fake_qdrant,
    settings,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    assert len(stored_files(settings)) == 1
    resp = await client.delete(f"/api/v1/documents/{doc['id']}", headers=world["admin"].headers)
    assert resp.status_code == 204, resp.text
    assert uuid.UUID(doc["id"]) in fake_qdrant.deleted
    assert stored_files(settings) == []
    assert (
        await client.get(f"/api/v1/documents/{doc['id']}", headers=world["admin"].headers)
    ).status_code == 404


async def test_delete_is_refused_while_a_job_is_running(
    client: AsyncClient,
    world,
    session: AsyncSession,
    fake_qdrant,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    job = await first_job(session, doc["id"])
    job.status = "RUNNING"
    job.lease_owner = "worker-x"
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
    await session.commit()
    resp = await client.delete(f"/api/v1/documents/{doc['id']}", headers=world["admin"].headers)
    assert resp.status_code == 409
    assert (
        await client.get(f"/api/v1/documents/{doc['id']}", headers=world["admin"].headers)
    ).status_code == 200


async def test_a_failed_vector_delete_leaves_the_document_intact(
    client: AsyncClient,
    world,
    session: AsyncSession,
    fake_qdrant,
    settings,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    fake_qdrant.fail_delete = True
    resp = await client.delete(f"/api/v1/documents/{doc['id']}", headers=world["admin"].headers)
    assert resp.status_code == 500
    assert (
        await client.get(f"/api/v1/documents/{doc['id']}", headers=world["admin"].headers)
    ).status_code == 200
    assert len(stored_files(settings)) == 1  # the file is kept, so a retry can still succeed
    fake_qdrant.fail_delete = False
    retry = await client.delete(f"/api/v1/documents/{doc['id']}", headers=world["admin"].headers)
    assert retry.status_code == 204


async def test_a_failed_file_removal_is_recorded_for_cleanup_not_reported_as_failure(
    client: AsyncClient,
    world,
    session: AsyncSession,
    fake_qdrant,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()

    from nexusai.storage import LocalObjectStorage

    def broken_delete(self, key: str) -> None:  # type: ignore[no-untyped-def]
        raise OSError("disk unavailable")

    monkeypatch.setattr(LocalObjectStorage, "delete", broken_delete)
    resp = await client.delete(f"/api/v1/documents/{doc['id']}", headers=world["admin"].headers)
    assert resp.status_code == 204
    rows = (
        await session.scalars(
            select(AuditLog).where(AuditLog.action == "document.storage_cleanup_pending")
        )
    ).all()
    assert len(rows) == 1 and rows[0].detail["orphaned_object_count"] == 1


async def test_only_authorized_roles_can_delete(client: AsyncClient, world) -> None:  # noqa: F811
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    assert (
        await client.delete(f"/api/v1/documents/{doc['id']}", headers=world["employee"].headers)
    ).status_code == 403
    assert (
        await client.delete(f"/api/v1/documents/{doc['id']}", headers=world["other"].headers)
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/documents/{doc['id']}", headers=world["fin_admin"].headers)
    ).status_code == 404


def test_tenant_type_is_usable() -> None:
    assert Tenant is not None
