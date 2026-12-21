"""Refresh-token repository (P5-03). Tenant-scoped like every other repository."""

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import update

from nexusai.db.models.auth import RefreshToken
from nexusai.db.repositories.base import TenantRepository


class RefreshTokenRepository(TenantRepository[RefreshToken]):
    model = RefreshToken

    async def mark_used(self, token_id: uuid.UUID, now: datetime) -> bool:
        """Spend the token once. A conditional update, so two concurrent refreshes with the same
        token cannot both succeed: the loser sees False and is treated as reuse."""
        stmt = (
            update(RefreshToken)
            .where(
                RefreshToken.org_id == self.org_id,
                RefreshToken.id == token_id,
                RefreshToken.used_at.is_(None),
                RefreshToken.revoked_at.is_(None),
            )
            .values(used_at=now)
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        return bool(getattr(result, "rowcount", 0))

    async def revoke_family(self, family_id: uuid.UUID, now: datetime) -> Sequence[RefreshToken]:
        """Revoke every token of the family; return them all so live access tokens can be
        revoked too."""
        await self._session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.org_id == self.org_id,
                RefreshToken.family_id == family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=now)
            .execution_options(synchronize_session=False)
        )
        stmt = self._select().where(RefreshToken.family_id == family_id)
        return (await self._session.scalars(stmt)).all()
