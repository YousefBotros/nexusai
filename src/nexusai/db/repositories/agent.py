"""Agent run, step and approval repositories. Tenant-scoped like every other repository."""

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import update

from nexusai.db.models.agent import Approval, ApprovalStatus, WorkflowRun, WorkflowStep
from nexusai.db.repositories.base import TenantRepository


class WorkflowRunRepository(TenantRepository[WorkflowRun]):
    model = WorkflowRun


class WorkflowStepRepository(TenantRepository[WorkflowStep]):
    model = WorkflowStep

    async def for_run(self, run_id: uuid.UUID) -> Sequence[WorkflowStep]:
        stmt = self._select().where(WorkflowStep.run_id == run_id).order_by(WorkflowStep.seq)
        return (await self._session.scalars(stmt)).all()


class ApprovalRepository(TenantRepository[Approval]):
    model = Approval

    async def for_run(self, run_id: uuid.UUID) -> Sequence[Approval]:
        stmt = self._select().where(Approval.run_id == run_id).order_by(Approval.created_at)
        return (await self._session.scalars(stmt)).all()

    async def pending(self) -> Sequence[Approval]:
        stmt = (
            self._select()
            .where(Approval.status == ApprovalStatus.PENDING)
            .order_by(Approval.created_at, Approval.id)
        )
        return (await self._session.scalars(stmt)).all()

    async def settle(
        self,
        approval_id: uuid.UUID,
        *,
        status: ApprovalStatus,
        decided_by: uuid.UUID | None,
        decided_at: datetime,
        reason: str | None,
    ) -> bool:
        """Move a pending approval to its final status. Returns False if it was no longer pending,
        so two concurrent decisions can never both resume the run."""
        stmt = (
            update(Approval)
            .where(
                Approval.org_id == self.org_id,
                Approval.id == approval_id,
                Approval.status == ApprovalStatus.PENDING,
            )
            .values(status=status, decided_by=decided_by, decided_at=decided_at, reason=reason)
        )
        result = await self._session.execute(stmt)
        return bool(result.rowcount)  # type: ignore[attr-defined]
