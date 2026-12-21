"""P6-05: a reimbursement through the agent: extract, validate, approve, submit, resume.

The ERP is the real mock ERP app, reached through the real HTTP client over ASGI, so its
idempotency and failure modes are the ones under test. The model is scripted per prompt.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from apps.mock_erp.app import ErpSettings, create_app
from fastapi import FastAPI
from httpx import ASGITransport
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import build_agent_graph
from nexusai.core.constants import RoleName
from nexusai.core.exceptions import NotFoundError
from nexusai.db.models.agent import Approval, WorkflowRun
from nexusai.db.models.audit import AuditLog
from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.models.user import User
from nexusai.db.repositories.agent import ApprovalRepository
from nexusai.integrations.erp import HttpErpClient
from nexusai.llm.fake import FakeLLM
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.documents import Actor, find_actor
from nexusai.workflows.extraction import ExpenseExtractor
from nexusai.workflows.intake import ReimbursementDeps
from nexusai.workflows.reimbursement import IllegalTransitionError
from nexusai.workflows.submission import SubmissionPolicy, resume
from tests.agents.fakes import Member, make_deps, seed_member, seed_org
from tests.conftest import IS_POSTGRES

TODAY = date(2026, 11, 10)
ERP_KEY = "test-erp-key"
MESSAGE = "Please file my hotel: 1 night at 180 USD on 2026-11-03 for a client visit."


def plan(tool: str, **args: Any) -> str:
    return json.dumps({"steps": [{"id": "s1", "tool": tool, "args": args, "depends_on": []}]})


def extraction(**values: Any) -> str:
    return json.dumps({"fields": {k: {"value": v, "confidence": 0.95} for k, v in values.items()}})


HOTEL = extraction(
    category="Hotel (domestic)",
    amount="180.00",
    currency="USD",
    expense_date="2026-11-03",
    quantity="1",
    description="Hotel, client visit",
)


def receipt_reply(total: str) -> str:
    return json.dumps(
        {
            "fields": {
                "merchant": {"value": "Hilton Cairo", "confidence": 0.95},
                "receipt_date": {"value": "2026-11-03", "confidence": 0.95},
                "total": {"value": total, "confidence": 0.95},
                "currency": {"value": "USD", "confidence": 0.95},
            }
        }
    )


def receipt(total: str) -> str:
    return f"Hilton Cairo\nDate: 2026-11-03\nTotal: {total} USD"


class Model:
    """Answers each prompt by its system text; the replies can be changed per test."""

    def __init__(self) -> None:
        self.plan = plan("create_reimbursement_request")
        self.extract = HOTEL
        self.receipt = receipt_reply("180.00")

    def __call__(self, system: str, user: str) -> str:
        if "You classify one message" in system:
            return json.dumps({"intent": "workflow_request", "confidence": 0.95})
        if "You plan how NexusAI" in system:
            return self.plan
        if "You extract the details of one expense" in system:
            return self.extract
        if "You read the text of one receipt" in system:
            return self.receipt
        raise AssertionError("unexpected prompt")


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


async def _no_sleep(_: float) -> None:
    return None


class World:
    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self.factory = factory
        self.model = Model()
        self.erp_app: FastAPI = create_app(ErpSettings(api_keys=ERP_KEY))
        self.erp = HttpErpClient("http://erp", ERP_KEY, transport=ASGITransport(app=self.erp_app))
        self.policy = SubmissionPolicy(max_attempts=3, retry_base_s=0)
        self.clock = Clock()
        self.checkpointer = InMemorySaver()

    async def seed(self) -> None:
        org = await seed_org(self.factory, "acmebank")
        self.requester = await seed_member(
            self.factory, org, email="req@a.com", department="Finance"
        )
        fin = self.requester.department_id
        self.manager = await self._in(fin, org, "mgr@a.com", RoleName.MANAGER)
        self.dept_admin = await self._in(fin, org, "dadmin@a.com", RoleName.DEPT_ADMIN)
        self.org_admin = await seed_member(
            self.factory, org, email="admin@a.com", roles=(RoleName.ORG_ADMIN,)
        )
        self.org_id = org

    async def _in(self, dept: Any, org: Any, email: str, role: RoleName) -> Member:
        m = await seed_member(self.factory, org, email=email, roles=(role,))
        async with self.factory() as s:
            user = await s.get(User, m.user_id)
            assert user is not None
            user.department_id = dept
            await s.commit()
        return Member(m.org_id, m.user_id, dept)

    def service(self) -> AgentRunService:
        deps = make_deps(
            self.factory,
            self.model,
            reimbursements=ReimbursementDeps(
                extractor_for=lambda cats: ExpenseExtractor(FakeLLM(self.model), categories=cats),
                erp=self.erp,
                submission=self.policy,
                today=lambda: TODAY,
                sleep=_no_sleep,
            ),
        )
        graph = build_agent_graph(deps, checkpointer=self.checkpointer)
        return AgentRunService(graph, self.factory, clock=self.clock)

    async def actor(self, member: Member) -> Actor:
        async with self.factory() as s:
            actor = await find_actor(s, org_id=member.org_id, user_id=member.user_id)
        assert actor is not None
        return actor

    async def start(
        self, message: str = MESSAGE, *, receipt_text: str | None = receipt("180.00")
    ) -> WorkflowRun:
        return await self.service().start(
            await self.actor(self.requester), message, receipt_text=receipt_text
        )

    async def approval(self, run: WorkflowRun) -> Approval:
        async with self.factory() as s:
            (approval,) = await ApprovalRepository(s, run.org_id).for_run(run.id)
        return approval

    async def decide(self, run: WorkflowRun, who: Member, *, approve: bool = True) -> WorkflowRun:
        approval = await self.approval(run)
        return await self.service().decide(
            await self.actor(who), approval.id, approve=approve, reason=None
        )

    async def requests(self) -> list[ReimbursementRequest]:
        async with self.factory() as s:
            return list((await s.scalars(select(ReimbursementRequest))).all())

    async def transitions(self) -> list[tuple[str, str]]:
        async with self.factory() as s:
            rows = await s.scalars(
                select(AuditLog)
                .where(AuditLog.action == "reimbursement.transition")
                .order_by(AuditLog.created_at)
            )
            return [(r.detail["to"], r.detail["reason"]) for r in rows.all()]

    def erp_records(self) -> list[Any]:
        return [r for c in self.erp_app.state.store.clients.values() for r in c.records.values()]

    async def resume(self, request_id: uuid.UUID) -> Any:
        return await resume(
            self.factory,
            self.erp,
            org_id=self.org_id,
            request_id=request_id,
            actor_user_id=self.requester.user_id,
            policy=self.policy,
            sleep=_no_sleep,
        )


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> World:
    w = World(session_factory)
    await w.seed()
    return w


# --- intake -------------------------------------------------------------------------------


async def test_a_valid_claim_waits_for_the_manager_with_the_stored_values(world: World) -> None:
    run = await world.start()

    assert run.status == "awaiting_approval"
    assert run.reply is not None and "waiting for approval from your manager" in run.reply
    (request,) = await world.requests()
    assert request.status == "pending_approval"
    card = (await world.approval(run)).action["args"]
    assert card["request_id"] == str(request.id)
    assert (card["amount"], card["category"]) == ("180.00", "Hotel (domestic)")
    assert card["approval_level"] == "manager"
    assert world.erp_records() == []


async def test_the_planners_arguments_never_reach_the_request(world: World) -> None:
    world.model.plan = plan(
        "create_reimbursement_request", category="Mileage", amount="99999.00", currency="USD"
    )

    await world.start()

    (request,) = await world.requests()
    assert (request.category, str(request.amount)) == ("Hotel (domestic)", "180.00")


async def test_missing_details_are_asked_for_and_nothing_is_stored(world: World) -> None:
    world.model.extract = extraction(category="Hotel (domestic)", amount="180")

    run = await world.start("Hotel, 180", receipt_text=None)

    assert run.status == "clarification_needed"
    assert run.reply is not None and "the currency" in run.reply
    assert await world.requests() == []


async def test_a_claim_that_breaks_a_rule_is_rejected_with_the_reason(world: World) -> None:
    world.model.extract = extraction(
        category="Hotel (domestic)",
        amount="400.00",
        currency="USD",
        expense_date="2026-11-03",
        quantity="1",
        description="Hotel",
    )

    world.model.receipt = receipt_reply("400.00")
    run = await world.start(
        "One night at the hotel, 400.00 USD on 2026-11-03", receipt_text=receipt("400.00")
    )

    assert run.status == "rejected"
    assert run.reply is not None and "over the Hotel (domestic) limit of $260.00" in run.reply
    (request,) = await world.requests()
    assert request.status == "rejected"
    assert request.validation["passed"] is False
    async with world.factory() as s:
        assert (await s.scalars(select(Approval))).all() == []


async def test_check_mode_reports_and_stores_nothing(world: World) -> None:
    world.model.plan = plan("validate_expense", category="x", amount="1", currency="USD")

    run = await world.start()

    assert run.status == "completed"
    assert run.reply is not None and "meets policy ACB-FIN-POL-011 v2.0" in run.reply
    assert await world.requests() == []


async def test_details_from_an_earlier_message_in_the_conversation_count(world: World) -> None:
    world.model.extract = extraction(category="Hotel (domestic)", amount="180")
    first = await world.start("Hotel, 180")
    world.model.extract = HOTEL

    run = await world.service().start(
        await world.actor(world.requester),
        "USD, on 2026-11-03, 1 night, client visit",
        conversation_id=first.conversation_id,
        receipt_text=receipt("180.00"),
    )

    assert run.status == "awaiting_approval"


# --- approval -----------------------------------------------------------------------------


async def test_an_approved_claim_is_submitted_once_and_completed(world: World) -> None:
    run = await world.decide(await world.start(), world.manager)

    assert run.status == "completed"
    (record,) = world.erp_records()
    assert run.reply is not None and record.id in run.reply
    (request,) = await world.requests()
    assert (request.status, request.erp_id) == ("completed", record.id)
    assert request.approved_by == world.manager.user_id
    assert record.external_ref == str(request.id)
    assert await world.transitions() == [
        ("validated", "rules_passed"),
        ("pending_approval", "approval_requested"),
        ("approved", "approved"),
        ("submitted", "erp_accepted"),
        ("completed", "requester_notified"),
    ]


async def test_a_rejected_claim_is_never_submitted(world: World) -> None:
    run = await world.decide(await world.start(), world.manager, approve=False)

    assert run.status == "rejected"
    (request,) = await world.requests()
    assert request.status == "rejected"
    assert world.erp_records() == []


async def test_the_requester_cannot_approve_their_own_claim(world: World) -> None:
    run = await world.start()

    with pytest.raises(NotFoundError):
        await world.decide(run, world.requester)


BIG_HOTEL = extraction(
    category="Hotel (domestic)",
    amount="900.00",
    currency="USD",
    expense_date="2026-11-03",
    quantity="3",
    description="Hotel, three nights",
)


async def test_a_claim_above_the_manager_tier_needs_the_head_of_department(world: World) -> None:
    world.model.extract = BIG_HOTEL
    world.model.receipt = receipt_reply("900.00")
    run = await world.start(
        "Three nights at the hotel, 900.00 USD from 2026-11-03", receipt_text=receipt("900.00")
    )
    assert (await world.approval(run)).action["args"]["approval_level"] == "head_of_department"

    with pytest.raises(NotFoundError):
        await world.decide(run, world.manager)
    done = await world.decide(run, world.dept_admin)

    assert done.status == "completed"


async def test_an_org_admin_may_approve_any_tier(world: World) -> None:
    world.model.extract = BIG_HOTEL
    world.model.receipt = receipt_reply("900.00")
    run = await world.start(
        "Three nights at the hotel, 900.00 USD from 2026-11-03", receipt_text=receipt("900.00")
    )

    assert (await world.decide(run, world.org_admin)).status == "completed"


async def test_a_late_decision_expires_the_claim_instead_of_submitting_it(world: World) -> None:
    run = await world.start()
    world.clock.now += timedelta(hours=25)

    done = await world.decide(run, world.manager)

    assert done.status == "rejected"
    (request,) = await world.requests()
    assert request.status == "rejected"
    assert ("rejected", "approval_expired") in await world.transitions()
    assert world.erp_records() == []


async def test_the_expiry_sweep_settles_approvals_nobody_decided(world: World) -> None:
    run = await world.start()
    world.clock.now += timedelta(hours=25)

    assert await world.service().expire_stale() == 1

    (request,) = await world.requests()
    assert request.status == "rejected"
    assert (await world.approval(run)).status == "expired"
    assert await world.service().expire_stale() == 0


# --- submission failures ------------------------------------------------------------------


async def test_clean_failures_are_retried_until_the_erp_accepts(world: World) -> None:
    world.erp_app.state.behaviour.fail_next = 2

    run = await world.decide(await world.start(), world.manager)

    assert run.status == "completed"
    (request,) = await world.requests()
    assert request.submission_attempts == 3
    assert len(world.erp_records()) == 1


async def test_a_lost_reply_is_retried_with_the_same_key_and_not_duplicated(
    world: World,
) -> None:
    world.erp_app.state.behaviour.lose_next = 1

    run = await world.decide(await world.start(), world.manager)

    assert run.status == "completed"
    (record,) = world.erp_records()
    (request,) = await world.requests()
    assert request.erp_id == record.id


async def test_exhausted_attempts_park_the_claim_and_a_resume_finishes_it_once(
    world: World,
) -> None:
    world.erp_app.state.behaviour.lose_next = 1  # stored by the ERP, reply lost
    world.erp_app.state.behaviour.fail_next = 5  # then unreachable

    run = await world.decide(await world.start(), world.manager)

    assert run.status == "failed"
    assert run.reply is not None and "never be submitted twice" in run.reply
    (request,) = await world.requests()
    assert (request.status, request.last_error) == ("failed", "http_503")
    world.erp_app.state.behaviour.fail_next = 0

    result = await world.resume(request.id)

    assert result.outcome == "completed"
    (record,) = world.erp_records()  # the record from the lost reply, not a second one
    assert result.erp_id == record.id


async def test_only_a_failed_claim_can_be_resumed(world: World) -> None:
    await world.decide(await world.start(), world.manager)
    (request,) = await world.requests()

    with pytest.raises(IllegalTransitionError):
        await world.resume(request.id)


# The SQLite test engine shares one connection between sessions, so concurrent sessions are not
# isolated there; the race only means something on Postgres.
@pytest.mark.skipif(not IS_POSTGRES, reason="needs TEST_DATABASE_URL (Postgres)")
async def test_two_resumes_at_once_submit_once(world: World) -> None:
    world.erp_app.state.behaviour.fail_next = 3
    await world.decide(await world.start(), world.manager)
    (request,) = await world.requests()

    outcomes = await asyncio.gather(
        world.resume(request.id), world.resume(request.id), return_exceptions=True
    )

    completed = [o for o in outcomes if not isinstance(o, BaseException)]
    assert [o.outcome for o in completed].count("completed") == 1
    assert all(
        isinstance(o, IllegalTransitionError) or o.outcome in ("completed", "superseded")
        for o in outcomes
    )
    assert len(world.erp_records()) == 1


async def test_a_rejected_erp_request_fails_without_retrying(world: World) -> None:
    world.erp = HttpErpClient("http://erp", "wrong-key", transport=ASGITransport(app=world.erp_app))

    run = await world.decide(await world.start(), world.manager)

    assert run.status == "failed"
    (request,) = await world.requests()
    assert request.submission_attempts == 1
    assert request.last_error is not None and request.last_error.startswith("http_401")
    assert ("failed", "erp_rejected") in await world.transitions()


# --- receipts -----------------------------------------------------------------------------


async def test_without_a_receipt_a_claim_over_the_threshold_is_rejected(world: World) -> None:
    run = await world.start(receipt_text=None)

    assert run.status == "rejected"
    assert run.reply is not None and "A receipt is required for expenses over $25.00" in run.reply


async def test_the_receipt_fills_in_what_the_message_left_out(world: World) -> None:
    world.model.extract = extraction(
        category="Hotel (domestic)", quantity="1", description="Hotel, client visit"
    )

    run = await world.start("File this hotel receipt, one night, client visit")

    assert run.status == "awaiting_approval"
    (request,) = await world.requests()
    assert (str(request.amount), request.currency) == ("180.00", "USD")
    assert request.receipt is not None and request.receipt["merchant"] == "Hilton Cairo"


async def test_a_claim_larger_than_its_receipt_is_rejected(world: World) -> None:
    world.model.receipt = receipt_reply("150.00")

    run = await world.start(receipt_text=receipt("150.00"))

    assert run.status == "rejected"
    assert run.reply is not None and "more than the receipt total of $150.00" in run.reply


# --- expiry sweep wiring ------------------------------------------------------------------


def test_the_expiry_sweep_is_scheduled() -> None:
    import nexusai.workers.tasks  # noqa: F401  (registers the tasks, as the worker does)
    from nexusai.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["expire-stale-approvals"]

    assert entry["task"] == "nexusai.expire_stale_approvals"
    assert "nexusai.expire_stale_approvals" in celery_app.tasks


async def test_the_sweep_does_nothing_when_the_agent_is_not_configured(settings: Any) -> None:
    from nexusai.agents.factory import expire_stale_approvals

    unconfigured = settings.model_copy(update={"gemini_api_key": "", "jina_api_key": ""})

    assert await expire_stale_approvals(unconfigured) == 0
