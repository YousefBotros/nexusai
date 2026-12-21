"""Shared doubles and seed helpers for agent tests."""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.constants import RoleName
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import User
from nexusai.db.repositories.unscoped import RoleRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.services.answers import AnswerResult, Citation


class FakeAnswerService:
    """Stands in for the Phase 3 pipeline, which has its own tests; records what it was asked."""

    def __init__(self, result: AnswerResult | Exception) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def answer(self, session: AsyncSession, **kwargs: Any) -> AnswerResult:
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


ANSWERED = AnswerResult(
    status="answered",
    reason=None,
    answer="Hotels are capped at $260 per night.",
    citations=(
        Citation(
            chunk_id="c-1",
            document_id=uuid.UUID(int=7),
            title="Expense Reimbursement Policy",
            page=2,
            rendered="[Expense Reimbursement Policy, p.2]",
        ),
    ),
)


@dataclass(frozen=True)
class Member:
    org_id: uuid.UUID
    user_id: uuid.UUID
    department_id: uuid.UUID | None


async def seed_org(factory: async_sessionmaker[AsyncSession], slug: str) -> uuid.UUID:
    async with factory() as s:
        org = Organization(name=slug.title(), slug=slug)
        s.add(org)
        await s.commit()
        return org.id


async def seed_member(
    factory: async_sessionmaker[AsyncSession],
    org_id: uuid.UUID,
    *,
    email: str,
    roles: tuple[RoleName, ...] = (RoleName.EMPLOYEE,),
    department: str | None = None,
) -> Member:
    """A user with real role rows, so roles are loaded from Postgres like in production."""
    async with factory() as s:
        dept_id = None
        if department is not None:
            dept = Department(org_id=org_id, name=department)
            s.add(dept)
            await s.flush()
            dept_id = dept.id
        user = User(
            org_id=org_id,
            department_id=dept_id,
            email=email,
            full_name="Ada Lovelace",
            password_hash="x",
        )
        s.add(user)
        await s.flush()
        role_rows = await RoleRepository(s).get_by_names([r.value for r in roles])
        await UserRepository(s, org_id).set_roles(user, role_rows)
        await s.commit()
        return Member(org_id=org_id, user_id=user.id, department_id=dept_id)
