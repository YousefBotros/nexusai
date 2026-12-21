"""Audit-log access (P5-05): append and read, nothing else; the model's guards refuse changes.

`audit_logs` is not a `TenantModel` (its `org_id` may be NULL for events with no known tenant),
so this repository applies the organization filter itself. Rows without an organization are
never readable through it.
"""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.pagination import PageParams
from nexusai.db.models.audit import AuditLog


class AuditLogRepository:
    def __init__(self, session: AsyncSession, org_id: uuid.UUID) -> None:
        self._session = session
        self.org_id = org_id

    def add(self, entry: AuditLog) -> None:
        if entry.org_id != self.org_id:
            raise ValueError("audit entry belongs to a different organization")
        self._session.add(entry)

    async def list_page(
        self,
        params: PageParams,
        *,
        action: str | None = None,
        actor_user_id: uuid.UUID | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[Sequence[AuditLog], int]:
        """Newest first. `action` ending in `.` or `*` matches a prefix, e.g. `auth.`."""
        stmt: Select[Any] = select(AuditLog).where(AuditLog.org_id == self.org_id)
        if action:
            prefix = action.rstrip("*")
            stmt = stmt.where(
                AuditLog.action.startswith(prefix, autoescape=True)
                if action.endswith((".", "*"))
                else AuditLog.action == action
            )
        if actor_user_id is not None:
            stmt = stmt.where(AuditLog.actor_user_id == actor_user_id)
        if resource_type:
            stmt = stmt.where(AuditLog.resource_type == resource_type)
        if resource_id:
            stmt = stmt.where(AuditLog.resource_id == resource_id)
        if since is not None:
            stmt = stmt.where(AuditLog.created_at >= since)
        if until is not None:
            stmt = stmt.where(AuditLog.created_at < until)
        total = (
            await self._session.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()
        rows = (
            await self._session.scalars(
                stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                .limit(params.size)
                .offset(params.offset)
            )
        ).all()
        return rows, total
