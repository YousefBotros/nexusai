"""Security-event access (P5-06): append and read; the model's guards refuse changes.

Not a `TenantRepository` (`org_id` may be NULL), so the organization filter is applied here.
Events without an organization are never readable through it.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.pagination import PageParams
from nexusai.db.models.security import SecurityEvent


class SecurityEventRepository:
    def __init__(self, session: AsyncSession, org_id: uuid.UUID) -> None:
        self._session = session
        self.org_id = org_id

    async def list_page(
        self,
        params: PageParams,
        *,
        event_type: str | None = None,
        severity: str | None = None,
        user_id: uuid.UUID | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[Sequence[SecurityEvent], int]:
        stmt: Select[Any] = select(SecurityEvent).where(SecurityEvent.org_id == self.org_id)
        if event_type:
            stmt = stmt.where(SecurityEvent.event_type == event_type)
        if severity:
            stmt = stmt.where(SecurityEvent.severity == severity)
        if user_id is not None:
            stmt = stmt.where(SecurityEvent.user_id == user_id)
        if since is not None:
            stmt = stmt.where(SecurityEvent.created_at >= since)
        if until is not None:
            stmt = stmt.where(SecurityEvent.created_at < until)
        total = (
            await self._session.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()
        rows = (
            await self._session.scalars(
                stmt.order_by(SecurityEvent.created_at.desc(), SecurityEvent.id.desc())
                .limit(params.size)
                .offset(params.offset)
            )
        ).all()
        return rows, total
