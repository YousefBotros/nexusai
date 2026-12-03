"""Database-level guarantees for the Phase 2 schema. Postgres only (partial unique indexes)."""

import datetime as dt
import uuid

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.conftest import IS_POSTGRES

from nexusai.core.constants import AccessLevel, Classification, LifecycleStatus
from nexusai.db.models.access import DocumentAcl
from nexusai.db.models.document import (
    Document,
    DocumentSupersession,
    DocumentVersion,
    IngestionJob,
)
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import User

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL (Postgres)")

SHA_A = "a" * 64
SHA_B = "b" * 64


class World:
    """Two orgs, each with a department, an admin user and a document."""

    def __init__(self) -> None:
        self.org = {}
        self.dept = {}
        self.user = {}
        self.doc = {}


async def build_world(session: AsyncSession) -> World:
    w = World()
    for key in ("A", "B"):
        org = Organization(name=f"Org {key}", slug=f"org-{key.lower()}")
        session.add(org)
        await session.flush()
        w.org[key] = org.id
        dept = Department(org_id=org.id, name="HR")
        session.add(dept)
        await session.flush()
        w.dept[key] = dept.id
        user = User(
            org_id=org.id,
            department_id=dept.id,
            email=f"u@{key.lower()}.example",
            full_name="U",
            password_hash="x",
        )
        session.add(user)
        await session.flush()
        w.user[key] = user.id
        doc = make_document(w, key, "ORG-HR-001")
        session.add(doc)
        await session.flush()
        w.doc[key] = doc.id
    await session.flush()
    return w


def make_document(w: World, key: str, external_id: str) -> Document:
    return Document(
        org_id=w.org[key],
        department_id=w.dept[key],
        external_id=external_id,
        title="t",
        document_type="policy",
        classification=Classification.INTERNAL.value,
        access_level=AccessLevel.ALL_EMPLOYEES.value,
        lifecycle_status=LifecycleStatus.CURRENT.value,
        manifest_snapshot={},
    )


def make_version(
    w: World,
    key: str,
    doc_id: uuid.UUID,
    n: int,
    *,
    status: str = "READY",
    current: bool = False,
    sha: str = SHA_A,
) -> DocumentVersion:
    return DocumentVersion(
        org_id=w.org[key],
        document_id=doc_id,
        version_number=n,
        ingestion_status=status,
        is_current=current,
        filename="f.pdf",
        file_type="PDF",
        size_bytes=10,
        content_sha256=sha,
    )


async def expect_integrity_error(session: AsyncSession, *objs: object) -> None:
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add_all(list(objs))
            await session.flush()


# ---- identity -----------------------------------------------------------------
async def test_department_is_required(session: AsyncSession) -> None:
    w = await build_world(session)
    doc = make_document(w, "A", "ORG-HR-002")
    doc.department_id = None  # type: ignore[assignment]
    await expect_integrity_error(session, doc)


async def test_external_id_unique_per_org_only(session: AsyncSession) -> None:
    # build_world creates ORG-HR-001 in BOTH orgs: that is allowed (different tenants).
    w = await build_world(session)
    assert w.doc["A"] != w.doc["B"]
    await expect_integrity_error(session, make_document(w, "A", "ORG-HR-001"))  # same org: refused


async def test_document_cannot_use_another_orgs_department(session: AsyncSession) -> None:
    w = await build_world(session)
    doc = make_document(w, "A", "ORG-HR-003")
    doc.department_id = w.dept["B"]
    await expect_integrity_error(session, doc)


async def test_invalid_enum_values_rejected(session: AsyncSession) -> None:
    w = await build_world(session)
    bad_class = make_document(w, "A", "ORG-HR-004")
    bad_class.classification = "SECRET"
    await expect_integrity_error(session, bad_class)
    bad_access = make_document(w, "A", "ORG-HR-005")
    bad_access.access_level = "EVERYONE"
    await expect_integrity_error(session, bad_access)


# ---- versions -----------------------------------------------------------------
async def test_only_one_current_version_per_document(session: AsyncSession) -> None:
    w = await build_world(session)
    session.add(make_version(w, "A", w.doc["A"], 1, current=True))
    await session.flush()
    await expect_integrity_error(session, make_version(w, "A", w.doc["A"], 2, current=True))


async def test_current_version_must_be_ready(session: AsyncSession) -> None:
    w = await build_world(session)
    await expect_integrity_error(
        session, make_version(w, "A", w.doc["A"], 1, status="QUEUED", current=True)
    )


async def test_same_content_cannot_be_current_twice_in_one_org(session: AsyncSession) -> None:
    w = await build_world(session)
    other = make_document(w, "A", "ORG-HR-010")
    session.add(other)
    await session.flush()
    session.add(make_version(w, "A", w.doc["A"], 1, current=True, sha=SHA_B))
    await session.flush()
    await expect_integrity_error(
        session, make_version(w, "A", other.id, 1, current=True, sha=SHA_B)
    )


async def test_same_content_allowed_across_orgs(session: AsyncSession) -> None:
    w = await build_world(session)
    session.add(make_version(w, "A", w.doc["A"], 1, current=True, sha=SHA_B))
    session.add(make_version(w, "B", w.doc["B"], 1, current=True, sha=SHA_B))
    await session.flush()  # tenant-scoped duplicate detection


async def test_version_number_unique_per_document(session: AsyncSession) -> None:
    w = await build_world(session)
    session.add(make_version(w, "A", w.doc["A"], 1))
    await session.flush()
    await expect_integrity_error(session, make_version(w, "A", w.doc["A"], 1))


async def test_retired_version_cannot_be_current(session: AsyncSession) -> None:
    w = await build_world(session)
    await expect_integrity_error(
        session, make_version(w, "A", w.doc["A"], 1, status="RETIRED", current=True)
    )


async def test_content_hash_must_be_64_chars(session: AsyncSession) -> None:
    w = await build_world(session)
    await expect_integrity_error(session, make_version(w, "A", w.doc["A"], 1, sha="short"))


# ---- jobs ---------------------------------------------------------------------
async def test_one_active_job_per_version(session: AsyncSession) -> None:
    w = await build_world(session)
    version = make_version(w, "A", w.doc["A"], 1, status="QUEUED")
    session.add(version)
    await session.flush()

    def job(status: str) -> IngestionJob:
        return IngestionJob(
            org_id=w.org["A"],
            document_version_id=version.id,
            status=status,
            max_attempts=5,
            attempts=0,
        )

    first = job("QUEUED")
    session.add(first)
    await session.flush()
    await expect_integrity_error(session, job("RUNNING"))  # a second active job is refused
    first.status = "SUCCEEDED"
    await session.flush()
    session.add(job("QUEUED"))  # allowed once the earlier job has finished
    await session.flush()


async def test_job_must_belong_to_same_org_as_version(session: AsyncSession) -> None:
    w = await build_world(session)
    version = make_version(w, "A", w.doc["A"], 1, status="QUEUED")
    session.add(version)
    await session.flush()
    bad = IngestionJob(
        org_id=w.org["B"], document_version_id=version.id, status="QUEUED", max_attempts=5
    )
    await expect_integrity_error(session, bad)


# ---- supersession -------------------------------------------------------------
def edge(
    w: World, older: uuid.UUID, newer: uuid.UUID, status: str = "CONFIRMED"
) -> DocumentSupersession:
    return DocumentSupersession(
        org_id=w.org["A"],
        older_document_id=older,
        newer_document_id=newer,
        relationship_status=status,
        basis="test",
    )


async def test_supersession_cannot_be_self_referential(session: AsyncSession) -> None:
    w = await build_world(session)
    await expect_integrity_error(session, edge(w, w.doc["A"], w.doc["A"]))


async def test_only_one_confirmed_successor_per_document(session: AsyncSession) -> None:
    w = await build_world(session)
    d2 = make_document(w, "A", "ORG-HR-011")
    d3 = make_document(w, "A", "ORG-HR-012")
    session.add_all([d2, d3])
    await session.flush()
    session.add(edge(w, w.doc["A"], d2.id))
    await session.flush()
    await expect_integrity_error(session, edge(w, w.doc["A"], d3.id))


async def test_proposed_edge_does_not_conflict_with_confirmed(session: AsyncSession) -> None:
    w = await build_world(session)
    d2 = make_document(w, "A", "ORG-HR-013")
    d3 = make_document(w, "A", "ORG-HR-014")
    session.add_all([d2, d3])
    await session.flush()
    session.add(edge(w, w.doc["A"], d2.id, "CONFIRMED"))
    await session.flush()
    session.add(edge(w, w.doc["A"], d3.id, "PROPOSED"))  # a proposal is not a second successor
    await session.flush()


async def test_supersession_cannot_cross_orgs(session: AsyncSession) -> None:
    w = await build_world(session)
    await expect_integrity_error(session, edge(w, w.doc["A"], w.doc["B"]))


# ---- grants -------------------------------------------------------------------
def grant(w: World, **kw: object) -> DocumentAcl:
    base: dict[str, object] = {
        "org_id": w.org["A"],
        "document_id": w.doc["A"],
        "grant_scope": "DEPARTMENT",
        "granted_by": w.user["A"],
        "granted_at": dt.datetime.now(dt.UTC),
    }
    base.update(kw)
    return DocumentAcl(**base)  # type: ignore[arg-type]


async def test_grant_needs_exactly_one_principal(session: AsyncSession) -> None:
    w = await build_world(session)
    await expect_integrity_error(session, grant(w))  # zero principals
    await expect_integrity_error(
        session, grant(w, principal_role="manager", principal_user_id=w.user["A"])
    )


async def test_organization_scope_only_for_role_grants(session: AsyncSession) -> None:
    w = await build_world(session)
    await expect_integrity_error(
        session, grant(w, grant_scope="ORGANIZATION", principal_user_id=w.user["A"])
    )
    await session.flush()


async def test_grant_principal_must_be_same_org(session: AsyncSession) -> None:
    w = await build_world(session)
    await expect_integrity_error(session, grant(w, principal_user_id=w.user["B"]))


async def test_duplicate_active_grant_rejected_but_revoked_can_be_regranted(
    session: AsyncSession,
) -> None:
    w = await build_world(session)
    first = grant(w, principal_role="manager")
    session.add(first)
    await session.flush()
    await expect_integrity_error(session, grant(w, principal_role="manager"))
    first.revoked_at = dt.datetime.now(dt.UTC)
    await session.flush()
    session.add(grant(w, principal_role="manager"))  # allowed after revocation
    await session.flush()
