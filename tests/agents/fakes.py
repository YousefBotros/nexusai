"""Shared doubles and seed helpers for agent tests."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import AgentDeps
from nexusai.agents.intent import IntentClassifier
from nexusai.agents.planner import WorkflowPlanner
from nexusai.agents.tools.builtin import build_tool_registry
from nexusai.agents.tools.registry import ToolRegistry
from nexusai.core.constants import RoleName
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import User
from nexusai.db.repositories.unscoped import RoleRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.llm.fake import FakeLLM
from nexusai.services.answers import AnswerResult, AnswerService, Citation


class FakeAnswerService:
    """Stands in for the Phase 3 pipeline, which has its own tests; records what it was asked.

    Given a list, it plays the results in order and then repeats the last one."""

    def __init__(self, result: AnswerResult | Exception | list[AnswerResult | Exception]) -> None:
        self.results = result if isinstance(result, list) else [result]
        self.calls: list[dict[str, Any]] = []

    async def answer(self, session: AsyncSession, **kwargs: Any) -> AnswerResult:
        self.calls.append(kwargs)
        item = self.results[min(len(self.calls), len(self.results)) - 1]
        if isinstance(item, Exception):
            raise item
        return item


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
        org_id: uuid.UUID = org.id
        return org_id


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


def make_deps(
    factory: async_sessionmaker[AsyncSession],
    llm_script: list[str | BaseException] | Callable[[str, str], str],
    *,
    answers: FakeAnswerService | None = None,
    registry: ToolRegistry | None = None,
    **overrides: Any,
) -> AgentDeps:
    """Deps whose classifier and planner share one scripted model, consumed in call order."""
    llm = FakeLLM(llm_script)
    service = answers or FakeAnswerService(ANSWERED)
    return AgentDeps(
        registry=registry or build_tool_registry(answer_service=cast(AnswerService, service)),
        classifier=IntentClassifier(llm),
        planner=WorkflowPlanner(llm),
        session_factory=factory,
        tool_retry_backoff_s=0.0,
        **overrides,
    )
