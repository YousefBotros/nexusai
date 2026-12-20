"""Task 5 end to end: upload, versions, duplicates, scoping, classification and search gating.

Runs on SQLite and Postgres. Files go to a temporary storage root from the conftest settings.
"""

import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import PASSWORD, Api, Tenant
from tests.unit.ingestion.builders import make_pdf

from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.core.constants import LifecycleStatus
from nexusai.db.models.audit import AuditLog
from nexusai.db.models.document import DocumentVersion, IngestionJob
from nexusai.db.models.organization import Department
from nexusai.services.access import readable_document_ids


async def departments(
    session: AsyncSession, org_id: uuid.UUID, *names: str
) -> dict[str, uuid.UUID]:
    out: dict[str, uuid.UUID] = {}
    for name in names:
        dept = Department(org_id=org_id, name=name)
        session.add(dept)
        await session.flush()
        out[name] = dept.id
    await session.commit()
    return out


async def member(
    client: AsyncClient,
    api: Api,
    admin: Tenant,
    email: str,
    roles: list[str],
    dept: uuid.UUID | None = None,
) -> Tenant:
    body: dict[str, object] = {
        "email": email,
        "password": PASSWORD,
        "full_name": email,
        "roles": roles,
    }
    if dept is not None:
        body["department_id"] = str(dept)
    resp = await client.post("/api/v1/users", headers=admin.headers, json=body)
    assert resp.status_code == 201, resp.text
    return Tenant(
        org_id=admin.org_id,
        user_id=uuid.UUID(resp.json()["id"]),
        email=email,
        token=await api.login(email),
    )


async def upload(
    client: AsyncClient,
    who: Tenant,
    *,
    name: str,
    data: bytes,
    department: uuid.UUID,
    classification: str = "CONFIDENTIAL",
    title: str | None = None,
):  # type: ignore[no-untyped-def]
    form = {
        "department_id": str(department),
        "classification": classification,
        "document_type": "policy",
    }
    if title:
        form["title"] = title
    return await client.post(
        "/api/v1/documents",
        headers=who.headers,
        files={"file": (name, data, "application/octet-stream")},
        data=form,
    )


def stored_files(settings: Settings) -> list[Path]:
    root = Path(settings.storage_root)
    if not root.exists():
        return []
    return [p for p in root.rglob("*") if p.is_file() and ".tmp" not in p.parts]


@pytest.fixture
async def world(client: AsyncClient, api: Api, session: AsyncSession, settings: Settings):  # type: ignore[no-untyped-def]
    """Org A (admin, HR and Finance departments, one dept_admin per department, one employee),
    and an unrelated org B with its own admin."""
    admin = await api.register("Acme Bank", "admin@acme.example.com")
    other = await api.register("Telco Co", "admin@telco.example.com")
    depts = await departments(session, admin.org_id, "HR", "Finance")
    hr_admin = await member(client, api, admin, "hr@acme.example.com", ["dept_admin"], depts["HR"])
    fin_admin = await member(
        client, api, admin, "fin@acme.example.com", ["dept_admin"], depts["Finance"]
    )
    employee = await member(
        client, api, admin, "emp@acme.example.com", ["employee"], depts["Finance"]
    )
    other_depts = await departments(session, other.org_id, "Ops")
    return {
        "admin": admin,
        "other": other,
        "other_dept": other_depts["Ops"],
        "hr": depts["HR"],
        "finance": depts["Finance"],
        "hr_admin": hr_admin,
        "fin_admin": fin_admin,
        "employee": employee,
    }


# ---- upload defaults and safety ------------------------------------------------
async def test_upload_creates_a_document_with_fail_closed_defaults(
    client: AsyncClient, world, session: AsyncSession, settings: Settings
) -> None:
    resp = await upload(
        client, world["admin"], name="policy.pdf", data=make_pdf(["Limits"]), department=world["hr"]
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["access_level"] == "NEEDS_REVIEW"
    assert body["lifecycle_status"] == "UNDETERMINED"
    assert body["external_id"].startswith("UPL-")
    assert body["latest_version"]["ingestion_status"] == "QUEUED"
    assert body["latest_version"]["is_current"] is False
    assert body["latest_version"]["filename"] == "policy.pdf"

    job = (await session.scalars(select(IngestionJob))).one()
    assert job.status == "QUEUED" and job.max_attempts == settings.ingestion_max_attempts
    assert len(stored_files(settings)) == 1


async def test_storage_keys_and_paths_are_not_exposed(
    client: AsyncClient, world, settings: Settings
) -> None:
    resp = await upload(
        client, world["admin"], name="a.pdf", data=make_pdf(["x"]), department=world["hr"]
    )
    text = resp.text
    assert "storage_key" not in text
    assert str(Path(settings.storage_root)) not in text
    assert "content_sha256" not in text


async def test_path_traversal_in_the_filename_is_reduced_to_a_base_name(
    client: AsyncClient, world, settings: Settings
) -> None:
    resp = await upload(
        client,
        world["admin"],
        name="../../etc/passwd.pdf",
        data=make_pdf(["x"]),
        department=world["hr"],
    )
    assert resp.status_code == 201
    assert resp.json()["latest_version"]["filename"] == "passwd.pdf"
    files = stored_files(settings)
    assert len(files) == 1 and str(Path(settings.storage_root)) in str(files[0])
    assert "etc" not in str(files[0].relative_to(Path(settings.storage_root)))


async def test_unsupported_extension_is_415(client: AsyncClient, world, settings: Settings) -> None:
    resp = await upload(
        client, world["admin"], name="legacy.doc", data=b"x", department=world["hr"]
    )
    assert resp.status_code == 415
    assert resp.json()["error"]["code"] == "unsupported_format"
    assert stored_files(settings) == []


async def test_content_that_does_not_match_its_extension_is_422_and_leaves_no_file(
    client: AsyncClient, world, settings: Settings
) -> None:
    resp = await upload(
        client, world["admin"], name="fake.pdf", data=b"just text", department=world["hr"]
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "malformed_document"
    assert stored_files(settings) == []


async def test_zip_bomb_docx_is_422_and_leaves_no_file(
    client: AsyncClient, world, settings: Settings
) -> None:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"\x00" * (20 * 1024 * 1024))
    resp = await upload(
        client, world["admin"], name="bomb.docx", data=buffer.getvalue(), department=world["hr"]
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "archive_limit_exceeded"
    assert stored_files(settings) == []


async def test_a_filename_empty_after_sanitization_is_422(client: AsyncClient, world) -> None:
    resp = await upload(
        client, world["admin"], name="...", data=make_pdf(["x"]), department=world["hr"]
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_filename"


async def test_declared_length_over_the_limit_is_413_before_storage(
    world, engine, settings: Settings
) -> None:
    small = settings.model_copy(update={"max_upload_bytes": 1000})
    app = create_app(small, engine=engine, readiness_checks={})
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        big = make_pdf(["x" * 200_000])
        resp = await upload(
            client, world["admin"], name="big.pdf", data=big, department=world["hr"]
        )
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "file_too_large"
    assert stored_files(settings) == []


async def test_a_failed_database_write_removes_the_stored_file(
    client: AsyncClient, world, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexusai.db.repositories.document import DocumentVersionRepository

    async def broken_add(self, entity):  # type: ignore[no-untyped-def]
        raise RuntimeError("simulated database outage")

    monkeypatch.setattr(DocumentVersionRepository, "add", broken_add)
    resp = await upload(
        client, world["admin"], name="x.pdf", data=make_pdf(["y"]), department=world["hr"]
    )
    assert resp.status_code == 500
    assert stored_files(settings) == []


# ---- duplicates and versions ---------------------------------------------------
async def test_identical_content_in_one_org_is_409_with_the_existing_id_for_an_authorized_caller(
    client: AsyncClient, world
) -> None:
    data = make_pdf(["Same bytes"])
    first = await upload(client, world["admin"], name="a.pdf", data=data, department=world["hr"])
    assert first.status_code == 201
    second = await upload(
        client, world["admin"], name="b.pdf", data=data, department=world["finance"]
    )
    assert second.status_code == 409
    assert second.json()["error"]["details"]["existing_document_id"] == first.json()["id"]


async def test_the_existing_id_is_hidden_from_a_caller_who_cannot_read_that_document(
    client: AsyncClient, world
) -> None:
    data = make_pdf(["HR only content"])
    first = await upload(client, world["admin"], name="hr.pdf", data=data, department=world["hr"])
    assert first.status_code == 201
    # fin_admin may upload to Finance but cannot read the HR document's metadata.
    second = await upload(
        client, world["fin_admin"], name="copy.pdf", data=data, department=world["finance"]
    )
    assert second.status_code == 409
    assert "details" not in second.json()["error"] or "existing_document_id" not in str(
        second.json()["error"].get("details")
    )
    assert first.json()["id"] not in second.text


async def test_identical_content_in_another_organization_is_accepted(
    client: AsyncClient, world, session
) -> None:  # type: ignore[no-untyped-def]
    data = make_pdf(["Shared bytes across tenants"])
    assert (
        await upload(client, world["admin"], name="a.pdf", data=data, department=world["hr"])
    ).status_code == 201
    other = await upload(
        client, world["other"], name="a.pdf", data=data, department=world["other_dept"]
    )
    assert other.status_code == 201


async def test_a_failed_version_does_not_block_reupload_of_the_same_bytes(
    client: AsyncClient, world, session: AsyncSession
) -> None:
    data = make_pdf(["Retry me"])
    first = await upload(client, world["admin"], name="a.pdf", data=data, department=world["hr"])
    assert first.status_code == 201
    version = (await session.scalars(select(DocumentVersion))).one()
    version.ingestion_status = "FAILED"
    await session.commit()
    again = await upload(client, world["admin"], name="a.pdf", data=data, department=world["hr"])
    assert again.status_code == 201


async def test_add_version_creates_version_two_and_keeps_classification(
    client: AsyncClient, world
) -> None:
    created = await upload(
        client, world["admin"], name="v1.pdf", data=make_pdf(["v1"]), department=world["hr"]
    )
    doc_id = created.json()["id"]
    resp = await client.post(
        f"/api/v1/documents/{doc_id}/versions",
        headers=world["admin"].headers,
        files={"file": ("v2.pdf", make_pdf(["v2 text"]), "application/octet-stream")},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert [v["version_number"] for v in body["versions"]] == [1, 2]
    assert body["versions"][1]["ingestion_status"] == "QUEUED"
    assert body["access_level"] == "NEEDS_REVIEW" and body["classification"] == "CONFIDENTIAL"


async def test_add_version_with_unchanged_content_is_a_noop(
    client: AsyncClient, world, session: AsyncSession, settings: Settings
) -> None:
    data = make_pdf(["unchanged"])
    created = await upload(client, world["admin"], name="a.pdf", data=data, department=world["hr"])
    document_id = created.json()["id"]
    resp = await client.post(
        f"/api/v1/documents/{document_id}/versions",
        headers=world["admin"].headers,
        files={"file": ("a.pdf", data, "application/octet-stream")},
    )
    assert resp.status_code == 201
    assert len(resp.json()["versions"]) == 1
    assert len(stored_files(settings)) == 1
    jobs = (await session.scalars(select(IngestionJob))).all()
    assert len(jobs) == 1


# ---- permissions and scope -----------------------------------------------------
async def test_employees_are_refused_on_every_document_endpoint(client: AsyncClient, world) -> None:
    emp = world["employee"]
    created = await upload(
        client, world["admin"], name="a.pdf", data=make_pdf(["x"]), department=world["hr"]
    )
    doc_id = created.json()["id"]
    assert (
        await upload(client, emp, name="b.pdf", data=make_pdf(["y"]), department=world["finance"])
    ).status_code == 403
    assert (await client.get("/api/v1/documents", headers=emp.headers)).status_code == 403
    assert (await client.get(f"/api/v1/documents/{doc_id}", headers=emp.headers)).status_code == 403
    cls = await client.post(
        f"/api/v1/documents/{doc_id}/classification",
        headers=emp.headers,
        json={"access_level": "ALL_EMPLOYEES", "lifecycle_status": "CURRENT", "reason": "try"},
    )
    assert cls.status_code == 403


async def test_dept_admin_may_upload_only_to_their_own_department(
    client: AsyncClient, world
) -> None:
    resp = await upload(
        client, world["hr_admin"], name="x.pdf", data=make_pdf(["x"]), department=world["finance"]
    )
    assert resp.status_code == 403
    own = await upload(
        client, world["hr_admin"], name="y.pdf", data=make_pdf(["y"]), department=world["hr"]
    )
    assert own.status_code == 201


async def test_dept_admin_lists_and_reads_only_their_department(client: AsyncClient, world) -> None:
    hr_doc = (
        await upload(
            client, world["admin"], name="hr.pdf", data=make_pdf(["hr"]), department=world["hr"]
        )
    ).json()
    fin_doc = (
        await upload(
            client,
            world["admin"],
            name="fin.pdf",
            data=make_pdf(["fin"]),
            department=world["finance"],
        )
    ).json()
    listed = (await client.get("/api/v1/documents", headers=world["fin_admin"].headers)).json()
    assert [item["id"] for item in listed["items"]] == [fin_doc["id"]]
    assert (
        await client.get(f"/api/v1/documents/{hr_doc['id']}", headers=world["fin_admin"].headers)
    ).status_code == 404
    other_dept = await client.get(
        "/api/v1/documents",
        params={"department_id": str(world["hr"])},
        headers=world["fin_admin"].headers,
    )
    assert other_dept.status_code == 403


async def test_org_admin_sees_the_whole_organization_and_nothing_else(
    client: AsyncClient, world
) -> None:
    mine = (
        await upload(
            client, world["admin"], name="m.pdf", data=make_pdf(["mine"]), department=world["hr"]
        )
    ).json()
    theirs = (
        await upload(
            client,
            world["other"],
            name="t.pdf",
            data=make_pdf(["theirs"]),
            department=world["other_dept"],
        )
    ).json()
    listed = (await client.get("/api/v1/documents", headers=world["admin"].headers)).json()
    ids = {item["id"] for item in listed["items"]}
    assert mine["id"] in ids and theirs["id"] not in ids
    assert (
        await client.get(f"/api/v1/documents/{theirs['id']}", headers=world["admin"].headers)
    ).status_code == 404


async def test_there_is_no_route_that_returns_document_content(client: AsyncClient, world) -> None:
    created = (
        await upload(
            client, world["admin"], name="c.pdf", data=make_pdf(["secret"]), department=world["hr"]
        )
    ).json()
    for path in (
        f"/api/v1/documents/{created['id']}/content",
        f"/api/v1/documents/{created['id']}/download",
    ):
        assert (await client.get(path, headers=world["admin"].headers)).status_code in (404, 405)


# ---- classification ------------------------------------------------------------
async def classify(
    client: AsyncClient,
    who: Tenant,
    doc_id: str,
    access: str,
    lifecycle: str,
    reason: str = "Reviewed",
):  # type: ignore[no-untyped-def]
    return await client.post(
        f"/api/v1/documents/{doc_id}/classification",
        headers=who.headers,
        json={"access_level": access, "lifecycle_status": lifecycle, "reason": reason},
    )


async def test_classification_is_org_admin_only_and_needs_a_reason(
    client: AsyncClient, world
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    assert (
        await classify(client, world["hr_admin"], doc["id"], "ALL_EMPLOYEES", "CURRENT")
    ).status_code == 403
    assert (
        await classify(client, world["admin"], doc["id"], "ALL_EMPLOYEES", "CURRENT", reason="   ")
    ).status_code == 400
    missing = await client.post(
        f"/api/v1/documents/{doc['id']}/classification",
        headers=world["admin"].headers,
        json={"access_level": "ALL_EMPLOYEES", "lifecycle_status": "CURRENT"},
    )
    assert missing.status_code == 422


async def test_a_successful_classification_writes_one_audit_record(
    client: AsyncClient, world, session: AsyncSession
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    resp = await classify(
        client,
        world["admin"],
        doc["id"],
        "ROLE_RESTRICTED",
        "UNDETERMINED",
        reason="Restricted to managers",
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["access_level"] == "ROLE_RESTRICTED"
    rows = (await session.scalars(select(AuditLog).where(AuditLog.resource_id == doc["id"]))).all()
    assert len(rows) == 1
    assert rows[0].action == "document.classification.changed"
    assert rows[0].detail["from_access_level"] == "NEEDS_REVIEW"
    assert rows[0].detail["to_access_level"] == "ROLE_RESTRICTED"
    assert rows[0].detail["reason"] == "Restricted to managers"
    assert rows[0].actor_user_id == world["admin"].user_id


async def test_needs_review_cannot_be_assigned_and_no_op_is_refused(
    client: AsyncClient, world
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    assert (
        await classify(client, world["admin"], doc["id"], "NEEDS_REVIEW", "UNDETERMINED")
    ).status_code == 400
    assert (
        await classify(client, world["admin"], doc["id"], "NEEDS_REVIEW", "UNDETERMINED")
    ).status_code == 400
    ok = await classify(client, world["admin"], doc["id"], "ROLE_RESTRICTED", "UNDETERMINED")
    assert ok.status_code == 200
    again = await classify(client, world["admin"], doc["id"], "ROLE_RESTRICTED", "UNDETERMINED")
    assert again.status_code == 400  # no change requested


async def test_classification_does_not_make_an_unindexed_document_searchable(
    client: AsyncClient, world, session: AsyncSession
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    resp = await classify(
        client, world["admin"], doc["id"], "ALL_EMPLOYEES", "CURRENT", reason="Public policy"
    )
    assert resp.status_code == 200
    assert resp.json()["access_level"] == "ALL_EMPLOYEES"
    readable = await readable_document_ids(
        session,
        org_id=world["admin"].org_id,
        user_id=world["employee"].user_id,
        lifecycles=[LifecycleStatus.CURRENT],
    )
    assert uuid.UUID(doc["id"]) not in readable  # its only version is queued, not current


async def test_superseded_needs_a_confirmed_successor_and_other_orgs_get_404(
    client: AsyncClient, world
) -> None:
    doc = (
        await upload(
            client, world["admin"], name="a.pdf", data=make_pdf(["a"]), department=world["hr"]
        )
    ).json()
    refused = await classify(client, world["admin"], doc["id"], "ROLE_RESTRICTED", "SUPERSEDED")
    assert refused.status_code == 409
    cross = await classify(client, world["other"], doc["id"], "ROLE_RESTRICTED", "CURRENT")
    assert cross.status_code == 404


async def test_a_non_duplicate_integrity_error_surfaces_as_a_server_error_not_a_409(
    client: AsyncClient, world, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """A NOT NULL or foreign-key failure is a bug, and must not be reported as a duplicate."""
    from sqlalchemy.exc import IntegrityError

    from nexusai.db.repositories.document import DocumentRepository

    async def not_null_failure(self, entity):  # type: ignore[no-untyped-def]
        raise IntegrityError("INSERT", {}, Exception("NOT NULL constraint failed: documents.title"))

    monkeypatch.setattr(DocumentRepository, "add", not_null_failure)
    resp = await upload(
        client, world["admin"], name="x.pdf", data=make_pdf(["z"]), department=world["hr"]
    )
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "internal_error"
    assert stored_files(settings) == []


def test_unique_violation_detection_is_specific() -> None:
    from sqlalchemy.exc import IntegrityError

    from nexusai.services.documents import is_unique_violation

    unique = IntegrityError(
        "INSERT", {}, Exception("UNIQUE constraint failed: document_versions.org_id")
    )
    not_null = IntegrityError("INSERT", {}, Exception("NOT NULL constraint failed: x.y"))
    fk = IntegrityError("INSERT", {}, Exception("FOREIGN KEY constraint failed"))
    assert is_unique_violation(unique)
    assert not is_unique_violation(not_null)
    assert not is_unique_violation(fk)
