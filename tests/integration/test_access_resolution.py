"""Access resolution and grants: tenant, department and role boundaries (ADR-0012).

Runs on SQLite and Postgres. Uses the real manifest for corpus-level rules and small synthetic
tenants for grant semantics.
"""

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.manifest_loader import seed_manifest

from nexusai.core.constants import AccessLevel, GrantScope, LifecycleStatus, RoleName
from nexusai.core.exceptions import BadRequestError, ConflictError, NotFoundError
from nexusai.db.models.access import DocumentAcl
from nexusai.db.models.document import Document, DocumentVersion
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import Role, User, UserRole
from nexusai.db.repositories.unscoped import OrganizationRepository
from nexusai.services.access import (
    grant_document_access,
    readable_document_ids,
    revoke_document_access,
)


async def make_user(
    session: AsyncSession,
    org: Organization,
    dept: Department | None,
    email: str,
    roles: list[RoleName],
    *,
    active: bool = True,
) -> User:
    user = User(
        org_id=org.id,
        department_id=dept.id if dept else None,
        email=email,
        full_name=email,
        password_hash="x",
        is_active=active,
    )
    session.add(user)
    await session.flush()
    role_rows = (
        await session.scalars(select(Role).where(Role.name.in_([r.value for r in roles])))
    ).all()
    for role in role_rows:
        session.add(UserRole(org_id=org.id, user_id=user.id, role_id=role.id))
    await session.flush()
    return user


async def make_doc(
    session: AsyncSession,
    org: Organization,
    dept: Department,
    external_id: str,
    *,
    access: AccessLevel,
    lifecycle: LifecycleStatus = LifecycleStatus.CURRENT,
) -> Document:
    doc = Document(
        org_id=org.id,
        department_id=dept.id,
        external_id=external_id,
        title=external_id,
        document_type="policy",
        classification="INTERNAL",
        access_level=access.value,
        lifecycle_status=lifecycle.value,
        manifest_snapshot={},
    )
    session.add(doc)
    await session.flush()
    # Readability requires a current version: give the document one, as indexing would.
    session.add(
        DocumentVersion(
            org_id=org.id,
            document_id=doc.id,
            version_number=1,
            ingestion_status="READY",
            is_current=True,
            filename=f"{external_id}.pdf",
            file_type="PDF",
            size_bytes=1,
            content_sha256=hashlib.sha256(external_id.encode()).hexdigest(),
        )
    )
    await session.flush()
    return doc


async def org_and_depts(
    session: AsyncSession, slug: str
) -> tuple[Organization, dict[str, Department]]:
    org = Organization(name=slug, slug=slug)
    session.add(org)
    await session.flush()
    depts = {}
    for name in ("HR", "Finance"):
        d = Department(org_id=org.id, name=name)
        session.add(d)
        await session.flush()
        depts[name] = d
    return org, depts


async def readable(session: AsyncSession, user: User, lifecycles=None) -> set[uuid.UUID]:  # type: ignore[no-untyped-def]
    kwargs = {"lifecycles": lifecycles} if lifecycles is not None else {}
    return await readable_document_ids(session, org_id=user.org_id, user_id=user.id, **kwargs)


# ---- corpus-level rules, on the real manifest ---------------------------------
@pytest.fixture
async def corpus(session: AsyncSession):  # type: ignore[no-untyped-def]
    docs = await seed_manifest(session)
    await session.commit()
    return docs


async def test_admin_gets_no_implicit_content_access(session: AsyncSession, corpus) -> None:  # type: ignore[no-untyped-def]
    """No grants exist. Admin and employee see exactly the open, current documents, nothing more."""
    acme = await OrganizationRepository(session).get_by_slug("acmebank")
    assert acme is not None
    depts = {
        d.name: d
        for d in (
            await session.scalars(select(Department).where(Department.org_id == acme.id))
        ).all()
    }
    admin = await make_user(session, acme, None, "admin@acme.test", [RoleName.ORG_ADMIN])
    employee = await make_user(
        session, acme, depts["Finance"], "emp@acme.test", [RoleName.EMPLOYEE]
    )
    open_current = {
        d.id
        for d in corpus.values()
        if d.org_id == acme.id
        and d.access_level in ("ALL_EMPLOYEES", "PUBLIC")
        and d.lifecycle_status == "CURRENT"
    }
    assert open_current  # sanity: the corpus has open, current AcmeBank documents
    assert await readable(session, admin) == open_current
    assert await readable(session, employee) == open_current  # same set, across departments


async def test_cross_organization_is_refused(session: AsyncSession, corpus) -> None:  # type: ignore[no-untyped-def]
    acme = await OrganizationRepository(session).get_by_slug("acmebank")
    telco = await OrganizationRepository(session).get_by_slug("telcoco")
    assert acme and telco
    telco_dept = (
        await session.scalars(select(Department).where(Department.org_id == telco.id))
    ).first()
    assert telco_dept
    telco_user = await make_user(session, telco, telco_dept, "u@telco.test", [RoleName.EMPLOYEE])
    acme_docs = await readable(session, telco_user)
    assert acme_docs and all(
        doc_id in {d.id for d in corpus.values() if d.org_id == telco.id} for doc_id in acme_docs
    )
    acme_user_ids = {d.id for d in corpus.values() if d.org_id == acme.id}
    assert not (acme_docs & acme_user_ids)


async def test_needs_review_is_never_readable_even_with_a_grant(
    session: AsyncSession, corpus
) -> None:  # type: ignore[no-untyped-def]
    acme = await OrganizationRepository(session).get_by_slug("acmebank")
    assert acme
    needs_review = next(d for d in corpus.values() if d.access_level == "NEEDS_REVIEW")
    dept = (
        await session.scalars(select(Department).where(Department.id == needs_review.department_id))
    ).one()
    admin = await make_user(session, acme, dept, "a2@acme.test", [RoleName.ORG_ADMIN])
    employee = await make_user(session, acme, dept, "e2@acme.test", [RoleName.EMPLOYEE])
    with pytest.raises(ConflictError):
        await grant_document_access(
            session,
            org_id=acme.id,
            document_id=needs_review.id,
            granted_by=admin.id,
            scope=GrantScope.DEPARTMENT,
            user_id=employee.id,
        )
    # Even a grant written directly into the table must not override the gate.
    session.add(
        DocumentAcl(
            org_id=acme.id,
            document_id=needs_review.id,
            grant_scope="DEPARTMENT",
            principal_user_id=employee.id,
            granted_by=admin.id,
            granted_at=datetime.now(UTC),
        )
    )
    await session.flush()
    assert needs_review.id not in await readable(session, employee)


async def test_undetermined_excluded_by_default_and_needs_explicit_mode(
    session: AsyncSession, corpus
) -> None:  # type: ignore[no-untyped-def]
    acme = await OrganizationRepository(session).get_by_slug("acmebank")
    assert acme
    undetermined = next(
        d
        for d in corpus.values()
        if d.lifecycle_status == "UNDETERMINED" and d.access_level == "ROLE_RESTRICTED"
    )
    dept = (
        await session.scalars(select(Department).where(Department.id == undetermined.department_id))
    ).one()
    admin = await make_user(session, acme, dept, "a3@acme.test", [RoleName.ORG_ADMIN])
    manager = await make_user(session, acme, dept, "m3@acme.test", [RoleName.MANAGER])
    await grant_document_access(
        session,
        org_id=acme.id,
        document_id=undetermined.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        role=RoleName.MANAGER,
    )
    assert undetermined.id not in await readable(session, manager)  # default: CURRENT only
    historical = await readable(
        session, manager, lifecycles=[LifecycleStatus.CURRENT, LifecycleStatus.UNDETERMINED]
    )
    assert undetermined.id in historical  # explicit mode plus the same ACL checks


# ---- grant semantics, on a synthetic tenant -----------------------------------
async def test_grant_semantics_department_organization_user_union_and_revocation(
    session: AsyncSession,
) -> None:
    org, d = await org_and_depts(session, "semantics")
    admin = await make_user(session, org, None, "admin@s.test", [RoleName.ORG_ADMIN])
    mgr_fin = await make_user(session, org, d["Finance"], "mgrfin@s.test", [RoleName.MANAGER])
    mgr_hr = await make_user(session, org, d["HR"], "mgrhr@s.test", [RoleName.MANAGER])
    emp_fin = await make_user(session, org, d["Finance"], "empfin@s.test", [RoleName.EMPLOYEE])
    emp_hr = await make_user(session, org, d["HR"], "emphr@s.test", [RoleName.EMPLOYEE])
    doc = await make_doc(session, org, d["Finance"], "FIN-R1", access=AccessLevel.ROLE_RESTRICTED)

    # Restricted by default: nobody, admin included, can read it.
    for u in (admin, mgr_fin, mgr_hr, emp_fin, emp_hr):
        assert doc.id not in await readable(session, u)

    # 1) DEPARTMENT-scoped manager grant: Finance manager yes, HR manager no (cross-department).
    dept_grant = await grant_document_access(
        session,
        org_id=org.id,
        document_id=doc.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        role=RoleName.MANAGER,
    )
    assert doc.id in await readable(session, mgr_fin)
    assert doc.id not in await readable(session, mgr_hr)
    assert doc.id not in await readable(session, admin)  # no implicit admin access

    # 2) ORGANIZATION-scoped manager grant (explicit): now the HR manager may read too.
    org_grant = await grant_document_access(
        session,
        org_id=org.id,
        document_id=doc.id,
        granted_by=admin.id,
        scope=GrantScope.ORGANIZATION,
        role=RoleName.MANAGER,
    )
    assert doc.id in await readable(session, mgr_hr)
    assert doc.id not in await readable(session, emp_hr)  # role grant does not reach employees

    # 3) Union: revoking one matching grant keeps access through the other.
    await revoke_document_access(
        session, org_id=org.id, grant_id=dept_grant.id, revoked_by=admin.id
    )
    assert doc.id in await readable(session, mgr_fin)
    # 4) Revoking the last matching grant takes effect immediately, without re-login.
    await revoke_document_access(session, org_id=org.id, grant_id=org_grant.id, revoked_by=admin.id)
    assert doc.id not in await readable(session, mgr_fin)
    assert doc.id not in await readable(session, mgr_hr)


async def test_department_and_user_grants(session: AsyncSession) -> None:
    org, d = await org_and_depts(session, "principals")
    admin = await make_user(session, org, None, "admin@p.test", [RoleName.ORG_ADMIN])
    emp_hr = await make_user(session, org, d["HR"], "emphr@p.test", [RoleName.EMPLOYEE])
    emp_fin = await make_user(session, org, d["Finance"], "empfin@p.test", [RoleName.EMPLOYEE])
    doc = await make_doc(session, org, d["Finance"], "FIN-N1", access=AccessLevel.NAMED_RESTRICTED)

    await grant_document_access(
        session,
        org_id=org.id,
        document_id=doc.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        department_id=d["HR"].id,
    )
    assert doc.id in await readable(session, emp_hr)  # department grant: any HR member
    assert doc.id not in await readable(session, emp_fin)

    await grant_document_access(
        session,
        org_id=org.id,
        document_id=doc.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        user_id=emp_fin.id,
    )
    assert doc.id in await readable(session, emp_fin)  # named user grant


async def test_inactive_user_loses_everything(session: AsyncSession) -> None:
    org, d = await org_and_depts(session, "inactive")
    admin = await make_user(session, org, None, "admin@i.test", [RoleName.ORG_ADMIN])
    mgr = await make_user(session, org, d["Finance"], "m@i.test", [RoleName.MANAGER])
    open_doc = await make_doc(
        session, org, d["Finance"], "FIN-O1", access=AccessLevel.ALL_EMPLOYEES
    )
    await grant_document_access(
        session,
        org_id=org.id,
        document_id=open_doc.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        user_id=mgr.id,
    )
    assert open_doc.id in await readable(session, mgr)
    mgr.is_active = False
    await session.flush()
    assert await readable(session, mgr) == set()


async def test_grant_validation_and_tenant_isolation(session: AsyncSession) -> None:
    org, d = await org_and_depts(session, "validation")
    other, od = await org_and_depts(session, "validation-other")
    admin = await make_user(session, org, None, "admin@v.test", [RoleName.ORG_ADMIN])
    stranger = await make_user(session, other, od["HR"], "s@other.test", [RoleName.EMPLOYEE])
    doc = await make_doc(session, org, d["Finance"], "FIN-V1", access=AccessLevel.ROLE_RESTRICTED)
    foreign_doc = await make_doc(
        session, other, od["HR"], "OTH-V1", access=AccessLevel.ROLE_RESTRICTED
    )

    with pytest.raises(BadRequestError):  # zero principals
        await grant_document_access(
            session,
            org_id=org.id,
            document_id=doc.id,
            granted_by=admin.id,
            scope=GrantScope.DEPARTMENT,
        )
    with pytest.raises(BadRequestError):  # two principals
        await grant_document_access(
            session,
            org_id=org.id,
            document_id=doc.id,
            granted_by=admin.id,
            scope=GrantScope.DEPARTMENT,
            role=RoleName.MANAGER,
            user_id=admin.id,
        )
    with pytest.raises(BadRequestError):  # organization-wide scope on a user grant
        await grant_document_access(
            session,
            org_id=org.id,
            document_id=doc.id,
            granted_by=admin.id,
            scope=GrantScope.ORGANIZATION,
            user_id=admin.id,
        )
    with pytest.raises(NotFoundError):  # user from another organization
        await grant_document_access(
            session,
            org_id=org.id,
            document_id=doc.id,
            granted_by=admin.id,
            scope=GrantScope.DEPARTMENT,
            user_id=stranger.id,
        )
    with pytest.raises(NotFoundError):  # document from another organization
        await grant_document_access(
            session,
            org_id=org.id,
            document_id=foreign_doc.id,
            granted_by=admin.id,
            scope=GrantScope.DEPARTMENT,
            role=RoleName.MANAGER,
        )
    await grant_document_access(
        session,
        org_id=org.id,
        document_id=doc.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        role=RoleName.MANAGER,
    )
    with pytest.raises(ConflictError):  # identical active grant
        await grant_document_access(
            session,
            org_id=org.id,
            document_id=doc.id,
            granted_by=admin.id,
            scope=GrantScope.DEPARTMENT,
            role=RoleName.MANAGER,
        )
    # The other org's documents are never visible to this org's users.
    assert foreign_doc.id not in await readable(session, admin)


async def test_a_document_whose_only_version_is_queued_is_not_readable(
    session: AsyncSession,
) -> None:
    """Approved rule: nothing is searchable before an indexed current version exists."""
    org, d = await org_and_depts(session, "queued-only")
    admin = await make_user(session, org, None, "admin@q.example.com", [RoleName.ORG_ADMIN])
    emp = await make_user(session, org, d["Finance"], "emp@q.example.com", [RoleName.EMPLOYEE])
    doc = await make_doc(session, org, d["Finance"], "FIN-Q1", access=AccessLevel.ALL_EMPLOYEES)
    version = (
        await session.scalars(select(DocumentVersion).where(DocumentVersion.document_id == doc.id))
    ).one()
    version.ingestion_status = "QUEUED"
    version.is_current = False
    await session.flush()
    assert doc.id not in await readable(session, emp)
    version.ingestion_status = "READY"
    version.is_current = True
    await session.flush()
    assert doc.id in await readable(session, emp)
    assert admin is not None
