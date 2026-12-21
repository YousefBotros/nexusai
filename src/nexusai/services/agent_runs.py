"""Agent runs: start, pause for approval, resume (ADR-0011 decisions 3 and 4).

Every operation loads the org-scoped `workflow_runs` or `approvals` row first; the checkpoint is
only ever addressed with that row's id as the thread id. A decision is recorded (and can only be
recorded once) before the graph resumes, so the audit trail never lags behind what ran.

Every run belongs to one of its owner's conversations (P4-08): history is loaded from it when the
run starts, and the message and final reply are appended to it when the run finishes.
"""

import logging
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphRecursionError
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import FAILURE_REPLY, STEP_LIMIT_REPLY
from nexusai.agents.memory import ConversationMemory
from nexusai.agents.state import AgentState
from nexusai.core.constants import Permission
from nexusai.core.exceptions import ConflictError, NotFoundError
from nexusai.core.logging import bind_log_context, log_context
from nexusai.db.models.agent import Approval, ApprovalStatus, RunStatus, WorkflowRun
from nexusai.db.models.conversation import Conversation, Message
from nexusai.db.models.user import User
from nexusai.db.repositories.agent import ApprovalRepository, WorkflowRunRepository
from nexusai.db.repositories.conversation import ConversationRepository, MessageRepository
from nexusai.db.repositories.unscoped import ExpiredApprovalLookup
from nexusai.db.repositories.user import UserRepository
from nexusai.observability.metrics import AGENT_RUNS, AGENT_SEGMENT_LATENCY
from nexusai.security.guardrails.pii import redact
from nexusai.services.audit import audit_entry
from nexusai.services.documents import Actor

logger = logging.getLogger(__name__)

DEFAULT_APPROVAL_TTL = timedelta(hours=24)
# LangGraph's own super-step cap, a backstop above AgentDeps.max_steps.
DEFAULT_RECURSION_LIMIT = 60
TITLE_CHARS = 80

AgentGraph = CompiledStateGraph[Any, Any, Any, Any]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def may_approve(approver: Actor, requester: User, level: str = "manager") -> bool:
    """Needs `workflow:approve` (manager, dept_admin, org_admin). Nobody approves their own
    request. An org admin may approve across the organization; anyone else only requests from
    their own department.

    `level` is the approval level the policy sets for a reimbursement's amount (P6-04): a
    `head_of_department` claim needs the department's dept_admin (or an org admin), and an
    `executive` claim needs an org admin."""
    if not approver.can(Permission.WORKFLOW_APPROVE):
        return False
    if approver.user_id == requester.id or approver.org_id != requester.org_id:
        return False
    if approver.is_org_admin:
        return True
    if level == "executive" or (level == "head_of_department" and not approver.is_dept_admin):
        return False
    return requester.department_id is not None and approver.department_id == requester.department_id


def approval_level(approval: Approval) -> str:
    """The level stored on the approval card; generic tool approvals are manager level."""
    args = approval.action.get("args") if isinstance(approval.action, dict) else None
    level = args.get("approval_level") if isinstance(args, dict) else None
    return level if level in ("manager", "head_of_department", "executive") else "manager"


class AgentRunService:
    def __init__(
        self,
        graph: AgentGraph,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        approval_ttl: timedelta = DEFAULT_APPROVAL_TTL,
        recursion_limit: int = DEFAULT_RECURSION_LIMIT,
        clock: Callable[[], datetime] = _utcnow,
        memory: ConversationMemory | None = None,
    ) -> None:
        self._graph = graph
        self._sessions = session_factory
        self._memory = memory
        self._approval_ttl = approval_ttl
        self._recursion_limit = recursion_limit
        self._clock = clock

    async def start(
        self,
        actor: Actor,
        message: str,
        *,
        request_id: str | None = None,
        conversation_id: uuid.UUID | None = None,
        receipt_text: str | None = None,
    ) -> WorkflowRun:
        """Start a run in one of the caller's conversations (a new one when none is given).
        Another user's conversation is reported as missing.

        Only a PII-redacted copy of the message is stored (run, conversation title, and the
        history later runs send to the model). The graph gets the original, so `guard_input`
        makes the screening decision and records it (P5-06)."""
        stored = redact(message).text
        async with self._sessions() as session:
            conversations = ConversationRepository(session, actor.org_id)
            if conversation_id is None:
                conversation = await conversations.add(
                    Conversation(user_id=actor.user_id, title=stored.strip()[:TITLE_CHARS])
                )
            else:
                found = await conversations.get_for_user(conversation_id, actor.user_id)
                if found is None:
                    raise NotFoundError("Conversation not found")
                conversation = found
            run = WorkflowRun(
                org_id=actor.org_id,
                user_id=actor.user_id,
                conversation_id=conversation.id,
                status=RunStatus.RUNNING,
                message=stored,
                request_id=request_id,
            )
            session.add(run)
            await session.commit()
            run_id, conv_id = run.id, conversation.id
            bind_log_context(conversation_id=conv_id)
            history = (
                await self._memory.load(session, actor.org_id, conv_id)
                if self._memory is not None
                else None
            )
        state: AgentState = {
            "run_id": str(run_id),
            "org_id": str(actor.org_id),
            "user_id": str(actor.user_id),
            "request_id": request_id,
            "message": message,
            "history": history.to_state() if history is not None else [],
            "receipt_text": receipt_text,
        }
        await self._advance(actor.org_id, run_id, state)
        return await self._load(actor.org_id, run_id)

    async def decide(
        self, actor: Actor, approval_id: uuid.UUID, *, approve: bool, reason: str | None
    ) -> WorkflowRun:
        """Record a decision on a pending approval, then resume the run.

        An approval the caller may not decide is reported as missing (404), like any resource
        that is not theirs. An expired approval is settled as expired and the run is resumed as
        rejected, so the sensitive step never runs late."""
        now = self._clock()
        async with self._sessions() as session:
            approval = await ApprovalRepository(session, actor.org_id).get(approval_id)
            if approval is None:
                raise NotFoundError("Approval not found")
            run = await WorkflowRunRepository(session, actor.org_id).require(approval.run_id)
            requester = await UserRepository(session, actor.org_id).get(run.user_id)
            if requester is None or not may_approve(actor, requester, approval_level(approval)):
                raise NotFoundError("Approval not found")
            expired = now >= _aware(approval.expires_at)
            status = (
                ApprovalStatus.EXPIRED
                if expired
                else ApprovalStatus.APPROVED
                if approve
                else ApprovalStatus.REJECTED
            )
            settled = await ApprovalRepository(session, actor.org_id).settle(
                approval_id,
                status=status,
                decided_by=None if expired else actor.user_id,
                decided_at=now,
                reason=None if expired else reason,
            )
            if not settled:
                raise ConflictError("This approval has already been decided")
            run.status = RunStatus.RUNNING
            session.add(
                audit_entry(
                    org_id=actor.org_id,
                    actor_user_id=actor.user_id,
                    action="approval.decided",
                    resource_type="approval",
                    resource_id=approval_id,
                    detail={"run_id": str(run.id), "tool": approval.tool, "status": status.value},
                )
            )
            await session.commit()
            run_id = run.id
        resume = {
            "decision": "approved" if status is ApprovalStatus.APPROVED else "rejected",
            "decided_by": None if expired else str(actor.user_id),
            "expired": expired,
        }
        await self._advance(actor.org_id, run_id, Command(resume=resume))
        return await self._load(actor.org_id, run_id)

    async def expire_stale(self, *, limit: int = 100) -> int:
        """Settle pending approvals past their deadline as expired and resume their runs as
        rejected, so nothing waits forever (run periodically by the worker). Returns how many."""
        now = self._clock()
        async with self._sessions() as session:
            stale = await ExpiredApprovalLookup(session).due(now, limit=limit)
            batch = [(a.org_id, a.id, a.run_id, a.tool) for a in stale]
        done = 0
        for org_id, approval_id, run_id, tool in batch:
            async with self._sessions() as session:
                settled = await ApprovalRepository(session, org_id).settle(
                    approval_id,
                    status=ApprovalStatus.EXPIRED,
                    decided_by=None,
                    decided_at=now,
                    reason=None,
                )
                if not settled:
                    continue  # decided in the meantime
                run = await WorkflowRunRepository(session, org_id).require(run_id)
                run.status = RunStatus.RUNNING
                session.add(
                    audit_entry(
                        org_id=org_id,
                        actor_user_id=None,
                        action="approval.decided",
                        resource_type="approval",
                        resource_id=approval_id,
                        detail={"run_id": str(run_id), "tool": tool, "status": "expired"},
                    )
                )
                await session.commit()
            resume = {"decision": "rejected", "decided_by": None, "expired": True}
            await self._advance(org_id, run_id, Command(resume=resume))
            done += 1
        return done

    # -- internals -------------------------------------------------------------------------

    def _config(self, run_id: uuid.UUID) -> RunnableConfig:
        return {
            "configurable": {"thread_id": str(run_id)},
            "recursion_limit": self._recursion_limit,
        }

    async def _advance(
        self, org_id: uuid.UUID, run_id: uuid.UUID, graph_input: AgentState | Command[Any]
    ) -> None:
        # Scoped, not bound: the approval sweep advances runs of many orgs in one task.
        with log_context(org_id=org_id, run_id=run_id):
            started = time.perf_counter()
            outcome = await self._advance_logged(org_id, run_id, graph_input)
            AGENT_SEGMENT_LATENCY.labels(outcome).observe(time.perf_counter() - started)

    async def _advance_logged(
        self, org_id: uuid.UUID, run_id: uuid.UUID, graph_input: AgentState | Command[Any]
    ) -> str:
        """Runs the graph until it finishes or pauses; returns the outcome for the metrics."""
        try:
            out = await self._graph.ainvoke(graph_input, self._config(run_id))
        except GraphRecursionError:
            await self._finish(org_id, run_id, RunStatus.FAILED, STEP_LIMIT_REPLY)
            return RunStatus.FAILED.value
        except Exception as exc:
            # Type and ids only: exception text may carry user or document content.
            logger.error(
                "agent run failed",
                extra={"run_id": str(run_id), "error_type": type(exc).__name__},
            )
            await self._finish(org_id, run_id, RunStatus.FAILED, FAILURE_REPLY)
            return RunStatus.FAILED.value
        interrupts = out.get("__interrupt__")
        if interrupts:
            await self._pause(org_id, run_id, interrupts[0].value)
            return "paused"
        status = RunStatus(out["status"])
        await self._finish(
            org_id,
            run_id,
            status,
            out["reply"],
            citations=out.get("citations", []),
            intent=out.get("intent"),
        )
        return status.value

    async def _pause(self, org_id: uuid.UUID, run_id: uuid.UUID, pending: dict[str, Any]) -> None:
        async with self._sessions() as session:
            run = await WorkflowRunRepository(session, org_id).require(run_id)
            approval_id = uuid.uuid4()
            session.add(
                Approval(
                    id=approval_id,
                    org_id=org_id,
                    run_id=run_id,
                    step_id=pending["step_id"],
                    tool=pending["tool"],
                    action={"tool": pending["tool"], "args": pending["args"]},
                    status=ApprovalStatus.PENDING,
                    expires_at=self._clock() + self._approval_ttl,
                )
            )
            run.status = RunStatus.AWAITING_APPROVAL
            run.intent = "workflow_request"
            # The reimbursement path explains what it is waiting for (a fixed template).
            if isinstance(pending.get("reply"), str):
                run.reply = pending["reply"]
            session.add(
                audit_entry(
                    org_id=org_id,
                    actor_user_id=run.user_id,
                    action="approval.requested",
                    resource_type="approval",
                    resource_id=approval_id,
                    detail={"run_id": str(run_id), "tool": pending["tool"]},
                )
            )
            await session.commit()

    async def _finish(
        self,
        org_id: uuid.UUID,
        run_id: uuid.UUID,
        status: RunStatus,
        reply: str,
        *,
        citations: list[dict[str, Any]] | None = None,
        intent: str | None = None,
    ) -> None:
        async with self._sessions() as session:
            run = await WorkflowRunRepository(session, org_id).require(run_id)
            run.status = status
            run.reply = reply
            run.citations = citations or []
            if intent is not None:
                run.intent = intent
            if run.conversation_id is not None:
                await _append_exchange(session, run)
            await session.commit()
        AGENT_RUNS.labels(status.value).inc()

    async def _load(self, org_id: uuid.UUID, run_id: uuid.UUID) -> WorkflowRun:
        async with self._sessions() as session:
            return await WorkflowRunRepository(session, org_id).require(run_id)


async def _append_exchange(session: AsyncSession, run: WorkflowRun) -> None:
    """The run's message and final reply, with strictly increasing timestamps so the question
    always reads back before its answer."""
    assert run.conversation_id is not None
    messages = MessageRepository(session, run.org_id)
    asked_at = datetime.now(UTC)
    await messages.add(
        Message(
            conversation_id=run.conversation_id,
            role="user",
            content=run.message,
            created_at=asked_at,
        )
    )
    await messages.add(
        Message(
            conversation_id=run.conversation_id,
            role="assistant",
            content=run.reply or "",
            citations=run.citations,
            created_at=asked_at + timedelta(microseconds=1),
        )
    )


def _aware(moment: datetime) -> datetime:
    """SQLite returns naive datetimes; they are stored in UTC."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


# -- read side (no graph needed) -----------------------------------------------------------------


async def _requester(session: AsyncSession, run: WorkflowRun) -> User | None:
    return await UserRepository(session, run.org_id).get(run.user_id)


async def get_visible_run(session: AsyncSession, actor: Actor, run_id: uuid.UUID) -> WorkflowRun:
    """A run is visible to its owner, and to anyone who may decide its approvals once it has
    one. Everyone else, including other organizations, gets 404."""
    run = await WorkflowRunRepository(session, actor.org_id).get(run_id)
    if run is None:
        raise NotFoundError("Run not found")
    if run.user_id == actor.user_id:
        return run
    approvals = await ApprovalRepository(session, actor.org_id).for_run(run.id)
    requester = await _requester(session, run)
    if requester is not None and any(
        may_approve(actor, requester, approval_level(a)) for a in approvals
    ):
        return run
    raise NotFoundError("Run not found")


async def decidable_approvals(session: AsyncSession, actor: Actor) -> list[Approval]:
    """Pending approvals in the caller's organization that the caller may decide."""
    pending = await ApprovalRepository(session, actor.org_id).pending()
    if not pending:
        return []
    runs = WorkflowRunRepository(session, actor.org_id)
    users = UserRepository(session, actor.org_id)
    visible: list[Approval] = []
    for approval in pending:
        run = await runs.require(approval.run_id)
        requester = await users.get(run.user_id)
        if requester is not None and may_approve(actor, requester, approval_level(approval)):
            visible.append(approval)
    return visible
