"""Reimbursement requests, tenant-scoped (P6-02)."""

import uuid
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from sqlalchemy import update

from nexusai.db.models.audit import AuditLog
from nexusai.db.models.reimbursement import ReimbursementRequest, ReimbursementStatus
from nexusai.db.repositories.base import TenantRepository


class ReimbursementRepository(TenantRepository[ReimbursementRequest]):
    model = ReimbursementRequest

    async def compare_and_set(
        self,
        request_id: uuid.UUID,
        *,
        expected: ReimbursementStatus,
        target: ReimbursementStatus,
        values: Mapping[str, Any],
        expected_attempts: int | None = None,
    ) -> bool:
        """Change the status only if it is still `expected` (and, for the retry loop, the
        attempt count is still `expected_attempts`). False means someone else moved it."""
        conditions = [
            ReimbursementRequest.org_id == self.org_id,
            ReimbursementRequest.id == request_id,
            ReimbursementRequest.status == expected,
        ]
        if expected_attempts is not None:
            conditions.append(ReimbursementRequest.submission_attempts == expected_attempts)
        stmt = (
            update(ReimbursementRequest)
            .where(*conditions)
            .values(status=target, **values)
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def same_day_claims(
        self, user_id: uuid.UUID, expense_date: date, *, exclude: uuid.UUID | None = None
    ) -> Sequence[ReimbursementRequest]:
        """The person's other claims for that date that are still alive (not rejected): the
        input to the duplicate-claim rule."""
        stmt = self._select().where(
            ReimbursementRequest.user_id == user_id,
            ReimbursementRequest.expense_date == expense_date,
            ReimbursementRequest.status != ReimbursementStatus.REJECTED,
        )
        if exclude is not None:
            stmt = stmt.where(ReimbursementRequest.id != exclude)
        return (await self._session.scalars(stmt)).all()

    async def refresh(self, request: ReimbursementRequest) -> None:
        await self._session.refresh(request)

    def add_audit(self, entry: AuditLog) -> None:
        self._session.add(entry)
