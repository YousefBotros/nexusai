"""Repositories for data that is *not* tenant-scoped, by necessity.

Everything here is a deliberate, documented exception to tenant scoping:
  * organizations are the tenant itself,
  * roles are global reference data,
  * login must find a user by email before the tenant is known,
  * a refresh token is presented before the tenant is known,
  * the approval expiry sweep looks across organizations, then handles each approval through a
    repository scoped to that approval's own org_id,
  * the stalled-submission sweep does the same for reimbursements (ids and status only).
Keep this file small. Anything tenant-owned belongs in a `TenantRepository`.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.db.models.agent import Approval, ApprovalStatus
from nexusai.db.models.auth import RefreshToken
from nexusai.db.models.organization import Organization
from nexusai.db.models.reimbursement import ReimbursementRequest, ReimbursementStatus
from nexusai.db.models.user import Role, User


class OrganizationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, org_id: uuid.UUID) -> Organization | None:
        return await self._session.get(Organization, org_id)

    async def get_by_slug(self, slug: str) -> Organization | None:
        result = await self._session.execute(select(Organization).where(Organization.slug == slug))
        return result.scalar_one_or_none()

    async def add(self, org: Organization) -> Organization:
        self._session.add(org)
        await self._session.flush()
        return org


class RoleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_names(self, names: Sequence[str]) -> list[Role]:
        result = await self._session.execute(select(Role).where(Role.name.in_(names)))
        return list(result.scalars().all())


class LoginLookupRepository:
    """Cross-tenant user lookup used only by authentication."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_user_by_email(self, email: str) -> User | None:
        result = await self._session.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()

    async def get_active_user(self, user_id: uuid.UUID, org_id: uuid.UUID) -> User | None:
        """User must exist in the claimed org, be active, and the org must be active."""
        stmt = (
            select(User)
            .join(Organization, Organization.id == User.org_id)
            .where(
                User.id == user_id,
                User.org_id == org_id,
                User.is_active.is_(True),
                Organization.is_active.is_(True),
            )
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()


class RefreshTokenLookupRepository:
    """Finds a refresh token by its hash; everything after that goes through the token's org."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_hash(self, token_hash: str) -> RefreshToken | None:
        stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        return (await self._session.scalars(stmt)).one_or_none()


class ExpiredApprovalLookup:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def due(self, now: datetime, *, limit: int) -> Sequence[Approval]:
        """Pending approvals past their deadline, oldest first, in every organization."""
        stmt = (
            select(Approval)
            .where(Approval.status == ApprovalStatus.PENDING, Approval.expires_at <= now)
            .order_by(Approval.expires_at)
            .limit(limit)
        )
        return (await self._session.scalars(stmt)).all()


class StalledSubmissionLookup:
    """Submissions whose worker stopped (P6-05 recovery sweep), in every organization. Returns
    only ids and status: the sweep then works on each row through a scoped repository."""

    IN_FLIGHT = (
        ReimbursementStatus.APPROVED,
        ReimbursementStatus.SUBMISSION_RETRYING,
        ReimbursementStatus.SUBMITTED,
    )

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def due(
        self, untouched_since: datetime, *, limit: int
    ) -> Sequence[tuple[uuid.UUID, uuid.UUID, str]]:
        stmt = (
            select(
                ReimbursementRequest.org_id,
                ReimbursementRequest.id,
                ReimbursementRequest.status,
            )
            .where(
                ReimbursementRequest.status.in_(self.IN_FLIGHT),
                ReimbursementRequest.updated_at <= untouched_since,
            )
            .order_by(ReimbursementRequest.updated_at)
            .limit(limit)
        )
        rows = (await self._session.execute(stmt)).all()
        return [(r[0], r[1], r[2]) for r in rows]
