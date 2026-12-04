"""Document content access (ADR-0012).

Rules, in evaluation order. Any failure denies; there is no implicit access:
  1. The user must be an active member of the document's organization (tenant gate).
  2. `NEEDS_REVIEW` documents are never readable. No grant overrides this gate.
  3. Lifecycle must be in the requested set. Default: CURRENT only.
     The document must also have a current version (`is_current`). A document whose only
     version is queued or failed is not readable, so nothing is searchable before it is indexed.
  4. Readable if access_level is ALL_EMPLOYEES or PUBLIC (any active member of the same
     organization, across departments), OR an active (not revoked) grant matches:
       - user grant:        the grant names this user
       - department grant:  the grant names the user's department
       - role grant, DEPARTMENT scope:   the user has the role AND is in the document's department
       - role grant, ORGANIZATION scope: the user has the role, in any department of the org
     Grants are additive (union). There are no deny grants.
  Administrator roles never grant content access by themselves.

Authoritative in Postgres. Qdrant payloads are never consulted for permissions.
"""

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from nexusai.core.constants import AccessLevel, GrantScope, LifecycleStatus, RoleName
from nexusai.core.exceptions import BadRequestError, ConflictError
from nexusai.db.models.access import DocumentAcl
from nexusai.db.models.document import Document, DocumentVersion
from nexusai.db.repositories.access import DocumentAclRepository
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.db.repositories.document import DocumentRepository
from nexusai.db.repositories.unscoped import LoginLookupRepository
from nexusai.db.repositories.user import UserRepository

OPEN_ACCESS_LEVELS = frozenset({AccessLevel.ALL_EMPLOYEES, AccessLevel.PUBLIC})
DEFAULT_LIFECYCLES = frozenset({LifecycleStatus.CURRENT})


async def readable_document_ids(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    lifecycles: Iterable[LifecycleStatus] = DEFAULT_LIFECYCLES,
) -> set[uuid.UUID]:
    """Document IDs whose content this user may read, resolved from Postgres right now."""
    lifecycle_values = [lc.value for lc in lifecycles]
    if not lifecycle_values:
        return set()

    user = await LoginLookupRepository(session).get_active_user(user_id, org_id)
    if user is None:
        return set()
    roles = (await UserRepository(session, org_id).roles_by_user_ids([user.id])).get(user.id, [])

    acl = aliased(DocumentAcl)
    grant_match = [acl.principal_user_id == user.id]
    if user.department_id is not None:
        grant_match.append(acl.principal_department_id == user.department_id)
    if roles:
        role_scope = [acl.grant_scope == GrantScope.ORGANIZATION.value]
        if user.department_id is not None:
            role_scope.append(
                and_(
                    acl.grant_scope == GrantScope.DEPARTMENT.value,
                    Document.department_id == user.department_id,
                )
            )
        grant_match.append(and_(acl.principal_role.in_(roles), or_(*role_scope)))

    grant_exists = exists().where(
        acl.org_id == org_id,
        acl.document_id == Document.id,
        acl.revoked_at.is_(None),
        or_(*grant_match),
    )
    has_current_version = exists().where(
        DocumentVersion.document_id == Document.id,
        DocumentVersion.org_id == org_id,
        DocumentVersion.is_current.is_(True),
    )
    stmt = select(Document.id).where(
        Document.org_id == org_id,
        Document.lifecycle_status.in_(lifecycle_values),
        Document.access_level != AccessLevel.NEEDS_REVIEW.value,  # hard gate, checked first
        has_current_version,
        or_(
            Document.access_level.in_([level.value for level in OPEN_ACCESS_LEVELS]),
            grant_exists,
        ),
    )
    return set((await session.scalars(stmt)).all())


async def grant_document_access(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    document_id: uuid.UUID,
    granted_by: uuid.UUID,
    scope: GrantScope,
    role: RoleName | None = None,
    department_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    reason: str | None = None,
) -> DocumentAcl:
    """Create one explicit grant. Caller owns the transaction (commit happens in the caller)."""
    if sum(x is not None for x in (role, department_id, user_id)) != 1:
        raise BadRequestError("Exactly one principal (role, department or user) is required")
    if scope is GrantScope.ORGANIZATION and role is None:
        raise BadRequestError("Organization-wide scope applies only to role grants")

    document = await DocumentRepository(session, org_id).require(document_id)
    if document.access_level == AccessLevel.NEEDS_REVIEW.value:
        raise ConflictError("Resolve the document's access classification before granting access")
    if department_id is not None:
        await DepartmentRepository(session, org_id).require(department_id)
    if user_id is not None:
        await UserRepository(session, org_id).require(user_id)

    grant = DocumentAcl(
        document_id=document_id,
        grant_scope=scope.value,
        principal_role=role.value if role else None,
        principal_department_id=department_id,
        principal_user_id=user_id,
        granted_by=granted_by,
        granted_at=datetime.now(UTC),
        reason=reason,
    )
    try:
        async with session.begin_nested():  # savepoint: a duplicate must not poison the session
            added = await DocumentAclRepository(session, org_id).add(grant)
    except IntegrityError as exc:
        raise ConflictError("An identical active grant already exists") from exc
    return added


async def revoke_document_access(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    grant_id: uuid.UUID,
    revoked_by: uuid.UUID,
    reason: str | None = None,
) -> DocumentAcl:
    """Revoke a grant. Takes effect for the next resolution; the row is kept for audit."""
    grant = await DocumentAclRepository(session, org_id).require(grant_id)
    if grant.revoked_at is None:
        grant.revoked_at = datetime.now(UTC)
        grant.revoked_by = revoked_by
        grant.revoke_reason = reason
        await session.flush()
    return grant
