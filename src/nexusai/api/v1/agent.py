"""Agent runs and approvals (P4-07; ADR-0010, ADR-0011).

Identity comes from the token; roles are re-read from Postgres on every request (D2). Every route
first loads an org-scoped run or approval row; a run or approval the caller may not see is 404.
`POST /agent/runs` runs the graph until it finishes or pauses for approval. `/events` streams the
run's recorded steps and then its final state, following a run that is still in progress.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.checkpoint import open_checkpointer
from nexusai.agents.factory import build_agent_run_service
from nexusai.api.deps import PrincipalDep, SessionDep
from nexusai.api.v1.answers import get_answer_service
from nexusai.core.constants import Permission
from nexusai.core.exceptions import PermissionDeniedError, ServiceUnavailableError
from nexusai.db.models.agent import Approval, RunStatus, WorkflowRun, WorkflowStep
from nexusai.db.repositories.agent import (
    ApprovalRepository,
    WorkflowRunRepository,
    WorkflowStepRepository,
)
from nexusai.db.session import release_connection
from nexusai.ingestion.errors import FileTooLargeError
from nexusai.services.agent_runs import (
    AgentRunService,
    decidable_approvals,
    get_visible_run,
)
from nexusai.services.documents import Actor, load_actor
from nexusai.workflows.extraction import receipt_text

runs_router = APIRouter(prefix="/agent/runs", tags=["agent"])
approvals_router = APIRouter(prefix="/approvals", tags=["agent"])

EVENT_POLL_INTERVAL_S = 0.5
EVENT_MAX_WAIT_S = 120.0


# -- schemas -------------------------------------------------------------------------------------


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=2000)
    # Continue one of your conversations; omitted, the run starts a new one.
    conversation_id: uuid.UUID | None = None


class ApprovalOut(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID
    step_id: str
    tool: str
    action: dict[str, Any]
    status: str
    expires_at: datetime
    decided_at: datetime | None
    reason: str | None
    created_at: datetime

    @classmethod
    def of(cls, a: Approval) -> "ApprovalOut":
        return cls(
            id=a.id,
            run_id=a.run_id,
            step_id=a.step_id,
            tool=a.tool,
            action=a.action,
            status=a.status,
            expires_at=a.expires_at,
            decided_at=a.decided_at,
            reason=a.reason,
            created_at=a.created_at,
        )


class RunOut(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID | None
    status: str
    intent: str | None
    message: str
    reply: str | None
    citations: list[dict[str, Any]]
    approvals: list[ApprovalOut]
    created_at: datetime
    updated_at: datetime


class StepOut(BaseModel):
    seq: int
    node: str
    tool: str | None
    status: str
    summary: dict[str, Any]
    duration_ms: int

    @classmethod
    def of(cls, s: WorkflowStep) -> "StepOut":
        return cls(
            seq=s.seq,
            node=s.node,
            tool=s.tool,
            status=s.status,
            summary=s.summary,
            duration_ms=s.duration_ms,
        )


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=500)


# -- dependencies --------------------------------------------------------------------------------


async def get_actor(principal: PrincipalDep, session: SessionDep) -> Actor:
    actor = await load_actor(session, principal)
    # The run itself uses its own sessions: free this one's connection for the run's duration.
    await release_connection(session)
    return actor


def _actor_with(permission: Permission) -> Callable[..., Coroutine[Any, Any, Actor]]:
    async def dependency(actor: ActorDep) -> Actor:
        if not actor.can(permission.value):
            raise PermissionDeniedError()
        return actor

    return dependency


ActorDep = Annotated[Actor, Depends(get_actor)]
Starter = Annotated[Actor, Depends(_actor_with(Permission.WORKFLOW_START))]
Approver = Annotated[Actor, Depends(_actor_with(Permission.WORKFLOW_APPROVE))]


async def get_agent_runs(request: Request) -> AgentRunService:
    """Built on first use, like the answer service. The checkpointer's connection is entered into
    the app's exit stack, so it is closed when the app shuts down."""
    state = request.app.state
    if state.agent_runs is not None:
        service: AgentRunService = state.agent_runs
        return service
    async with state.agent_lock:
        if state.agent_runs is None:
            settings = state.settings
            answer_service = get_answer_service(request, settings)
            if not settings.gemini_api_key:
                raise ServiceUnavailableError("The agent is not configured on this server.")
            checkpointer = await state.exit_stack.enter_async_context(open_checkpointer(settings))
            state.agent_runs = build_agent_run_service(
                settings,
                answer_service=answer_service,
                session_factory=state.session_factory,
                checkpointer=checkpointer,
            )
    built: AgentRunService = state.agent_runs
    return built


AgentRunsDep = Annotated[AgentRunService, Depends(get_agent_runs)]


async def _run_out(session: AsyncSession, run: WorkflowRun) -> RunOut:
    approvals = await ApprovalRepository(session, run.org_id).for_run(run.id)
    return RunOut(
        id=run.id,
        conversation_id=run.conversation_id,
        status=run.status,
        intent=run.intent,
        message=run.message,
        reply=run.reply,
        citations=run.citations,
        approvals=[ApprovalOut.of(a) for a in approvals],
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


# -- runs ----------------------------------------------------------------------------------------


@runs_router.post(
    "", response_model=RunOut, status_code=status.HTTP_201_CREATED, summary="Start an agent run"
)
async def start_run(
    body: RunCreate,
    request: Request,
    actor: Starter,
    session: SessionDep,
    service: AgentRunsDep,
) -> RunOut:
    run = await service.start(
        actor,
        body.message,
        request_id=_request_id(request),
        conversation_id=body.conversation_id,
    )
    return await _run_out(session, run)


@runs_router.post(
    "/with-receipt",
    response_model=RunOut,
    status_code=status.HTTP_201_CREATED,
    summary="Start an agent run with a receipt attached",
)
async def start_run_with_receipt(
    request: Request,
    actor: Starter,
    session: SessionDep,
    service: AgentRunsDep,
    message: Annotated[str, Form(min_length=1, max_length=2000)],
    file: Annotated[UploadFile, File()],
    conversation_id: Annotated[uuid.UUID | None, Form()] = None,
) -> RunOut:
    """The receipt is parsed to text here, by code, and travels with the run as untrusted data.
    Only its facts (merchant, date, total, currency) are extracted, and the total must appear in
    the text (P6-03)."""
    limit = request.app.state.settings.max_upload_bytes
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise FileTooLargeError(f"file exceeds {limit} bytes")
    # An unreadable or unsupported file raises ParseError, answered as a 4xx by the app.
    text = receipt_text(file.filename or "receipt", content)
    run = await service.start(
        actor,
        message,
        request_id=_request_id(request),
        conversation_id=conversation_id,
        receipt_text=text,
    )
    return await _run_out(session, run)


@runs_router.get("/{run_id}", response_model=RunOut, summary="Get one of your agent runs")
async def get_run(run_id: uuid.UUID, actor: ActorDep, session: SessionDep) -> RunOut:
    return await _run_out(session, await get_visible_run(session, actor, run_id))


@runs_router.get("/{run_id}/events", summary="Stream an agent run's steps and final state (SSE)")
async def run_events(
    run_id: uuid.UUID, request: Request, actor: ActorDep, session: SessionDep
) -> StreamingResponse:
    await get_visible_run(session, actor, run_id)  # 404 before the stream opens
    factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    return StreamingResponse(
        _event_stream(factory, actor.org_id, run_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


async def _event_stream(
    factory: async_sessionmaker[AsyncSession], org_id: uuid.UUID, run_id: uuid.UUID
) -> AsyncIterator[str]:
    """Steps not yet sent, then the run once it stops running (or when the wait runs out)."""
    sent = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + EVENT_MAX_WAIT_S
    while True:
        async with factory() as session:
            run = await WorkflowRunRepository(session, org_id).require(run_id)
            steps = await WorkflowStepRepository(session, org_id).for_run(run_id)
            for step in steps:
                if step.seq > sent:
                    sent = step.seq
                    yield _sse("step", StepOut.of(step).model_dump_json())
            if run.status != RunStatus.RUNNING or loop.time() >= deadline:
                out = await _run_out(session, run)
                yield _sse("run", out.model_dump_json())
                return
        await asyncio.sleep(EVENT_POLL_INTERVAL_S)


def _request_id(request: Request) -> str | None:
    value = getattr(request.state, "request_id", None)
    return str(value)[:64] if value else None


# -- approvals -----------------------------------------------------------------------------------


@approvals_router.get(
    "", response_model=list[ApprovalOut], summary="Pending approvals you may decide"
)
async def list_approvals(actor: Approver, session: SessionDep) -> list[ApprovalOut]:
    return [ApprovalOut.of(a) for a in await decidable_approvals(session, actor)]


@approvals_router.post(
    "/{approval_id}/decision", response_model=RunOut, summary="Approve or reject a paused step"
)
async def decide(
    approval_id: uuid.UUID,
    body: DecisionIn,
    actor: Approver,
    session: SessionDep,
    service: AgentRunsDep,
) -> RunOut:
    run = await service.decide(
        actor, approval_id, approve=body.decision == "approve", reason=body.reason
    )
    return await _run_out(session, run)
