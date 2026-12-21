import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import CHIT_CHAT_REPLY, STEP_LIMIT_REPLY, build_agent_graph
from nexusai.agents.workflow import REJECTED_REPLY
from nexusai.core.constants import RoleName
from nexusai.core.exceptions import ConflictError, NotFoundError
from nexusai.db.models.agent import Approval, WorkflowRun
from nexusai.db.models.audit import AuditLog
from nexusai.db.repositories.agent import ApprovalRepository, WorkflowStepRepository
from nexusai.db.repositories.conversation import MessageRepository
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.documents import Actor, find_actor
from tests.agents.fakes import Member, make_deps, seed_member, seed_org

SECRET = "distinctive-request-text-8812"
WORKFLOW = json.dumps({"intent": "workflow_request", "confidence": 0.9})
CHIT_CHAT = json.dumps({"intent": "chit_chat", "confidence": 0.9})
SUBMIT_PLAN = json.dumps(
    {
        "steps": [
            {"id": "me", "tool": "get_employee_profile", "args": {}, "depends_on": []},
            {
                "id": "submit",
                "tool": "create_reimbursement_request",
                "args": {
                    "category": "Hotel (domestic)",
                    "amount": "180.00",
                    "currency": "USD",
                    "expense_date": "2026-11-03",
                    "description": "Client visit",
                },
                "depends_on": ["me"],
            },
        ]
    }
)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class World:
    """One org with a Finance requester, approvers in various positions, and a second org."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self.factory = factory
        self.checkpointer = InMemorySaver()
        self.clock = Clock()

    async def seed(self) -> None:
        org = await seed_org(self.factory, "acmebank")
        self.requester = await seed_member(
            self.factory, org, email="req@a.com", department="Finance"
        )
        fin = self.requester.department_id
        self.manager = await self._member(org, "mgr@a.com", (RoleName.MANAGER,), dept_id=fin)
        self.peer = await self._member(org, "peer@a.com", (RoleName.EMPLOYEE,), dept_id=fin)
        self.dept_admin = await self._member(
            org, "dadmin@a.com", (RoleName.DEPT_ADMIN,), dept_id=fin
        )
        self.other_dept_admin = await seed_member(
            self.factory, org, email="dadmin@hr.com", roles=(RoleName.DEPT_ADMIN,), department="IT"
        )
        self.other_manager = await seed_member(
            self.factory, org, email="mgr@hr.com", roles=(RoleName.MANAGER,), department="HR"
        )
        self.org_admin = await seed_member(
            self.factory, org, email="admin@a.com", roles=(RoleName.ORG_ADMIN,)
        )
        other_org = await seed_org(self.factory, "telcoco")
        self.foreign_manager = await seed_member(
            self.factory,
            other_org,
            email="mgr@t.com",
            roles=(RoleName.MANAGER,),
            department="Finance",
        )

    async def _member(
        self, org: Any, email: str, roles: tuple[RoleName, ...], *, dept_id: Any
    ) -> Member:
        m = await seed_member(self.factory, org, email=email, roles=roles)
        async with self.factory() as s:
            from nexusai.db.models.user import User

            user = await s.get(User, m.user_id)
            assert user is not None
            user.department_id = dept_id
            await s.commit()
        return Member(org_id=m.org_id, user_id=m.user_id, department_id=dept_id)

    async def actor(self, member: Member) -> Actor:
        async with self.factory() as s:
            actor = await find_actor(s, org_id=member.org_id, user_id=member.user_id)
        assert actor is not None
        return actor

    def service(self, script: list[str | BaseException], **kwargs: Any) -> AgentRunService:
        """A fresh graph over the shared checkpointer, as a restarted process would build."""
        graph = build_agent_graph(make_deps(self.factory, script), checkpointer=self.checkpointer)
        return AgentRunService(graph, self.factory, clock=self.clock, **kwargs)

    async def submit(self) -> WorkflowRun:
        return await self.service([WORKFLOW, SUBMIT_PLAN]).start(
            await self.actor(self.requester), SECRET, request_id="req-1"
        )

    async def approval(self, run: WorkflowRun) -> Approval:
        async with self.factory() as s:
            (approval,) = await ApprovalRepository(s, run.org_id).for_run(run.id)
        return approval

    async def tool_calls(self) -> list[str]:
        async with self.factory() as s:
            rows = await s.scalars(select(AuditLog).where(AuditLog.action == "tool.call"))
            return sorted(r.resource_id for r in rows.all())


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> World:
    w = World(session_factory)
    await w.seed()
    return w


async def test_a_completed_run_stores_its_reply_and_one_step_row_per_node(world: World) -> None:
    run = await world.service([CHIT_CHAT]).start(await world.actor(world.requester), SECRET)

    assert (run.status, run.reply, run.intent) == ("completed", CHIT_CHAT_REPLY, "chit_chat")
    async with world.factory() as s:
        steps = await WorkflowStepRepository(s, run.org_id).for_run(run.id)
    assert [(st.seq, st.node) for st in steps] == [
        (1, "guard_input"),
        (2, "contextualize"),
        (3, "classify_intent"),
        (4, "chit_chat"),
        (5, "validate_output"),
    ]
    assert steps[1].summary == {"rewritten": False}
    assert steps[2].summary == {"route": "chit_chat", "intent": "chit_chat"}
    assert all(SECRET not in json.dumps(st.summary) for st in steps)


async def test_a_sensitive_step_pauses_the_run_before_it_executes(world: World) -> None:
    run = await world.submit()

    assert run.status == "awaiting_approval"
    approval = await world.approval(run)
    assert (approval.status, approval.step_id, approval.tool) == (
        "pending",
        "submit",
        "create_reimbursement_request",
    )
    assert approval.action["args"]["amount"] == "180.00"
    assert await world.tool_calls() == ["get_employee_profile"]


async def test_an_approved_run_resumes_runs_the_step_once_and_completes(world: World) -> None:
    run = await world.submit()
    approval = await world.approval(run)

    done = await world.service([]).decide(
        await world.actor(world.manager), approval.id, approve=True, reason="ok"
    )

    assert done.status == "completed"
    assert "no request was created" in (done.reply or "")
    assert await world.tool_calls() == ["create_reimbursement_request", "get_employee_profile"]
    settled = await world.approval(run)
    assert (settled.status, settled.decided_by, settled.reason) == (
        "approved",
        world.manager.user_id,
        "ok",
    )


async def test_a_rejected_run_ends_without_running_the_step(world: World) -> None:
    run = await world.submit()
    approval = await world.approval(run)

    done = await world.service([]).decide(
        await world.actor(world.manager), approval.id, approve=False, reason="no receipt"
    )

    assert (done.status, done.reply) == ("rejected", REJECTED_REPLY)
    assert "create_reimbursement_request" not in await world.tool_calls()


@pytest.mark.parametrize("who", ["org_admin", "manager", "dept_admin"])
async def test_an_authorized_approver_may_decide(world: World, who: str) -> None:
    run = await world.submit()
    approval = await world.approval(run)

    done = await world.service([]).decide(
        await world.actor(getattr(world, who)), approval.id, approve=True, reason=None
    )

    assert done.status == "completed"


@pytest.mark.parametrize(
    "who", ["requester", "peer", "other_manager", "other_dept_admin", "foreign_manager"]
)
async def test_anyone_else_sees_the_approval_as_missing(world: World, who: str) -> None:
    run = await world.submit()
    approval = await world.approval(run)

    with pytest.raises(NotFoundError):
        await world.service([]).decide(
            await world.actor(getattr(world, who)), approval.id, approve=True, reason=None
        )

    assert (await world.approval(run)).status == "pending"
    assert "create_reimbursement_request" not in await world.tool_calls()


async def test_a_second_decision_is_a_conflict_and_does_not_resume_again(world: World) -> None:
    run = await world.submit()
    approval = await world.approval(run)
    manager = await world.actor(world.manager)
    await world.service([]).decide(manager, approval.id, approve=True, reason=None)

    with pytest.raises(ConflictError):
        await world.service([]).decide(manager, approval.id, approve=False, reason=None)

    assert (await world.tool_calls()).count("create_reimbursement_request") == 1


async def test_an_expired_approval_ends_the_run_as_rejected(world: World) -> None:
    run = await world.submit()
    approval = await world.approval(run)
    world.clock.now += timedelta(hours=25)

    done = await world.service([]).decide(
        await world.actor(world.manager), approval.id, approve=True, reason="late"
    )

    assert done.status == "rejected"
    settled = await world.approval(run)
    assert (settled.status, settled.decided_by) == ("expired", None)
    assert "create_reimbursement_request" not in await world.tool_calls()


async def test_hitting_the_recursion_limit_fails_the_run_gracefully(world: World) -> None:
    # The chit-chat path takes six graph steps.
    service = world.service([CHIT_CHAT], recursion_limit=3)

    run = await service.start(await world.actor(world.requester), "hi")

    assert (run.status, run.reply) == ("failed", STEP_LIMIT_REPLY)


async def test_a_paused_run_writes_to_its_conversation_only_once_decided(world: World) -> None:
    run = await world.submit()
    assert run.conversation_id is not None
    async with world.factory() as s:
        before = await MessageRepository(s, run.org_id).list_for_conversation(run.conversation_id)
    approval = await world.approval(run)

    done = await world.service([]).decide(
        await world.actor(world.manager), approval.id, approve=True, reason=None
    )

    async with world.factory() as s:
        after = await MessageRepository(s, run.org_id).list_for_conversation(run.conversation_id)
    assert before == []
    assert [(m.role, m.content) for m in after] == [("user", SECRET), ("assistant", done.reply)]
