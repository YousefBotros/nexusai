"""RetrievalScope enforces every applicable access rule, not just the organization filter.

Scopes are built by resolve_scope from PostgreSQL. These tests exercise the real grant, revocation,
NEEDS_REVIEW and active-user rules through the scope object that retrieval consumes.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.test_access_resolution import make_doc, make_user, org_and_depts

from nexusai.core.constants import AccessLevel, GrantScope, LifecycleStatus, RoleName
from nexusai.rag.scope import resolve_scope
from nexusai.services.access import grant_document_access, revoke_document_access

CURRENT = [LifecycleStatus.CURRENT]


async def test_a_department_role_grant_admits_only_its_department(session: AsyncSession) -> None:
    org, depts = await org_and_depts(session, "scope-role")
    admin = await make_user(
        session, org, depts["HR"], "adm@scope-role.example.com", [RoleName.ORG_ADMIN]
    )
    manager_hr = await make_user(
        session, org, depts["HR"], "mgr@scope-role.example.com", [RoleName.MANAGER]
    )
    manager_fin = await make_user(
        session, org, depts["Finance"], "fin@scope-role.example.com", [RoleName.MANAGER]
    )
    hr_doc = await make_doc(session, org, depts["HR"], "HR-R1", access=AccessLevel.ROLE_RESTRICTED)
    await grant_document_access(
        session,
        org_id=org.id,
        document_id=hr_doc.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        role=RoleName.MANAGER,
    )
    await session.commit()
    assert (
        hr_doc.id
        in (
            await resolve_scope(session, org_id=org.id, user_id=manager_hr.id, lifecycles=CURRENT)
        ).document_ids
    )
    assert (
        hr_doc.id
        not in (
            await resolve_scope(session, org_id=org.id, user_id=manager_fin.id, lifecycles=CURRENT)
        ).document_ids
    )


async def test_a_revoked_grant_removes_the_document_from_the_scope(session: AsyncSession) -> None:
    org, depts = await org_and_depts(session, "scope-revoke")
    admin = await make_user(
        session, org, depts["HR"], "adm@scope-revoke.example.com", [RoleName.ORG_ADMIN]
    )
    user = await make_user(
        session, org, depts["HR"], "usr@scope-revoke.example.com", [RoleName.EMPLOYEE]
    )
    doc = await make_doc(session, org, depts["HR"], "HR-R2", access=AccessLevel.NAMED_RESTRICTED)
    grant = await grant_document_access(
        session,
        org_id=org.id,
        document_id=doc.id,
        granted_by=admin.id,
        scope=GrantScope.DEPARTMENT,
        user_id=user.id,
    )
    await session.commit()
    assert (
        doc.id
        in (
            await resolve_scope(session, org_id=org.id, user_id=user.id, lifecycles=CURRENT)
        ).document_ids
    )
    await revoke_document_access(session, org_id=org.id, grant_id=grant.id, revoked_by=admin.id)
    await session.commit()
    assert (
        doc.id
        not in (
            await resolve_scope(session, org_id=org.id, user_id=user.id, lifecycles=CURRENT)
        ).document_ids
    )


async def test_needs_review_stays_out_of_scope_even_with_a_grant_written_directly(
    session: AsyncSession,
) -> None:
    from datetime import UTC, datetime

    from nexusai.core.exceptions import ConflictError
    from nexusai.db.models.access import DocumentAcl

    org, depts = await org_and_depts(session, "scope-review")
    admin = await make_user(
        session, org, depts["HR"], "adm@scope-review.example.com", [RoleName.ORG_ADMIN]
    )
    user = await make_user(
        session, org, depts["HR"], "usr@scope-review.example.com", [RoleName.EMPLOYEE]
    )
    doc = await make_doc(session, org, depts["HR"], "HR-R3", access=AccessLevel.NEEDS_REVIEW)
    await session.commit()
    # The service refuses the grant at creation time (fail closed).
    with pytest.raises(ConflictError):
        await grant_document_access(
            session,
            org_id=org.id,
            document_id=doc.id,
            granted_by=admin.id,
            scope=GrantScope.DEPARTMENT,
            user_id=user.id,
        )
    # A grant written around the service must still not open the gate.
    session.add(
        DocumentAcl(
            org_id=org.id,
            document_id=doc.id,
            grant_scope="DEPARTMENT",
            principal_user_id=user.id,
            granted_by=admin.id,
            granted_at=datetime.now(UTC),
        )
    )
    await session.commit()
    assert (
        doc.id
        not in (
            await resolve_scope(session, org_id=org.id, user_id=user.id, lifecycles=CURRENT)
        ).document_ids
    )


async def test_an_inactive_user_gets_an_empty_scope(session: AsyncSession) -> None:
    org, depts = await org_and_depts(session, "scope-inactive")
    user = await make_user(
        session,
        org,
        depts["HR"],
        "gone@scope-inactive.example.com",
        [RoleName.EMPLOYEE],
        active=False,
    )
    await make_doc(session, org, depts["HR"], "HR-R4", access=AccessLevel.ALL_EMPLOYEES)
    await session.commit()
    assert (
        await resolve_scope(session, org_id=org.id, user_id=user.id, lifecycles=CURRENT)
    ).is_empty


async def test_an_admin_is_not_given_implicit_access_to_restricted_content(
    session: AsyncSession,
) -> None:
    org, depts = await org_and_depts(session, "scope-admin")
    admin = await make_user(
        session, org, depts["HR"], "adm@scope-admin.example.com", [RoleName.ORG_ADMIN]
    )
    restricted = await make_doc(
        session, org, depts["Finance"], "FIN-R1", access=AccessLevel.NAMED_RESTRICTED
    )
    await session.commit()
    scope = await resolve_scope(session, org_id=org.id, user_id=admin.id, lifecycles=CURRENT)
    assert restricted.id not in scope.document_ids


async def test_superseded_documents_are_excluded_by_default_lifecycle_rules(
    session: AsyncSession,
) -> None:
    org, depts = await org_and_depts(session, "scope-life")
    user = await make_user(
        session, org, depts["HR"], "usr@scope-life.example.com", [RoleName.EMPLOYEE]
    )
    retired = await make_doc(
        session,
        org,
        depts["HR"],
        "HR-OLD",
        access=AccessLevel.ALL_EMPLOYEES,
        lifecycle=LifecycleStatus.SUPERSEDED,
    )
    await session.commit()
    assert (
        retired.id
        not in (
            await resolve_scope(session, org_id=org.id, user_id=user.id, lifecycles=CURRENT)
        ).document_ids
    )
