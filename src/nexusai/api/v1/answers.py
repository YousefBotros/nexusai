"""RAG answer endpoint: one authenticated request runs the whole answer pipeline (Phase 3).

The caller's organization and user come only from verified token claims. The request body
contains the question and nothing else that could influence authorization.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.api.deps import SessionDep, SettingsDep, require
from nexusai.core.constants import Permission
from nexusai.core.exceptions import NotFoundError, ServiceUnavailableError
from nexusai.db.repositories.conversation import ConversationRepository
from nexusai.security.guardrails.screen import screen_input
from nexusai.security.principal import Principal
from nexusai.services.answers import (
    ABSTAIN_MESSAGE,
    PASSAGES_MESSAGE,
    AnswerResult,
    AnswerService,
    AnswerUnavailableError,
    build_answer_service,
)
from nexusai.services.conversations import answer_in_conversation
from nexusai.services.guardrails import Guardrails

router = APIRouter(prefix="/answers", tags=["answers"])
ChatUser = Annotated[Principal, Depends(require(Permission.CHAT_USE))]
logger = logging.getLogger(__name__)


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=1000)
    conversation_id: uuid.UUID | None = None


class CitationOut(BaseModel):
    chunk_id: str
    document_id: str
    title: str
    page: int | None
    rendered: str


class ClaimOut(BaseModel):
    text: str
    chunk_ids: list[str]


class PassageOut(BaseModel):
    chunk_id: str
    document_id: str
    title: str
    page: int | None
    excerpt: str


class AnswerOut(BaseModel):
    # "passages": the model is unreachable; `passages` holds the most relevant excerpts instead.
    status: Literal["answered", "abstained", "passages"]
    reason: str | None
    answer: str | None
    # Set when the answer is withheld: what to tell the user, including who to ask instead.
    message: str | None
    claims: list[ClaimOut]
    citations: list[CitationOut]
    conversation_id: str
    rewritten_query: str | None
    passages: list[PassageOut] = []


_MESSAGES = {"abstained": ABSTAIN_MESSAGE, "passages": PASSAGES_MESSAGE}


def get_answer_service(request: Request, settings: SettingsDep) -> AnswerService:
    service: AnswerService | None = request.app.state.answer_service
    if service is None:
        service = build_answer_service(settings)
        if service is None:
            raise ServiceUnavailableError("Answer generation is not configured on this server.")
        request.app.state.answer_service = service
    return service


AnswerServiceDep = Annotated[AnswerService, Depends(get_answer_service)]


def _to_out(result: AnswerResult, conversation_id: uuid.UUID) -> AnswerOut:
    return AnswerOut(
        status=result.status,
        reason=result.reason,
        answer=result.answer,
        message=_MESSAGES.get(result.status),
        claims=[ClaimOut(text=c.text, chunk_ids=list(c.chunk_ids)) for c in result.claims],
        citations=[
            CitationOut(
                chunk_id=c.chunk_id,
                document_id=str(c.document_id),
                title=c.title,
                page=c.page,
                rendered=c.rendered,
            )
            for c in result.citations
        ],
        conversation_id=str(conversation_id),
        rewritten_query=result.rewritten_query,
        passages=[
            PassageOut(
                chunk_id=p.chunk_id,
                document_id=str(p.document_id),
                title=p.title,
                page=p.page,
                excerpt=p.excerpt,
            )
            for p in result.passages
        ],
    )


@router.post("", response_model=AnswerOut, summary="Answer a question from documents you may read")
async def create_answer(
    body: AnswerRequest,
    principal: ChatUser,
    session: SessionDep,
    service: AnswerServiceDep,
) -> AnswerOut:
    try:
        outcome = await answer_in_conversation(
            session,
            service,
            org_id=principal.org_id,
            user_id=principal.user_id,
            question=body.question,
            conversation_id=body.conversation_id,
        )
    except AnswerUnavailableError as exc:
        # Log the type only; the message and any provider detail stay out of the response.
        logger.warning("answer pipeline unavailable: %s", type(exc.__cause__).__name__)
        raise ServiceUnavailableError() from exc
    return _to_out(outcome.result, outcome.conversation_id)


def _sse(event: str, data: str) -> str:
    """One server-sent event. `data` is single-line JSON, so it never contains a bare newline."""
    return f"event: {event}\ndata: {data}\n\n"


def _error_event(status: int, detail: str) -> str:
    return _sse("error", json.dumps({"status": status, "detail": detail}))


def _stage_event(stage: str) -> str:
    return _sse("stage", json.dumps({"stage": stage}))


async def _run_pipeline(
    session_factory: async_sessionmaker[AsyncSession],
    service: AnswerService,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    body: AnswerRequest,
    queue: asyncio.Queue[str | None],
) -> None:
    """Run the answer and put every wire event on the queue; `None` marks the end."""
    try:
        async with session_factory() as session:
            outcome = await answer_in_conversation(
                session,
                service,
                org_id=org_id,
                user_id=user_id,
                question=body.question,
                conversation_id=body.conversation_id,
                on_stage=lambda stage: queue.put_nowait(_stage_event(stage)),
            )
        out = _to_out(outcome.result, outcome.conversation_id)
        queue.put_nowait(_sse("answer", out.model_dump_json()))
    except AnswerUnavailableError as exc:
        logger.warning("answer pipeline unavailable: %s", type(exc.__cause__).__name__)
        queue.put_nowait(_error_event(503, ServiceUnavailableError.default_message))
    except Exception as exc:  # the stream is already open: report, never crash the response
        logger.error("answer stream failed: %s", type(exc).__name__)
        queue.put_nowait(_error_event(500, "An unexpected error occurred."))
    finally:
        queue.put_nowait(None)


async def _event_stream(
    session_factory: async_sessionmaker[AsyncSession],
    service: AnswerService,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    body: AnswerRequest,
) -> AsyncIterator[str]:
    # The pipeline gets its own session: the request's session has no reliable lifetime here.
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    task = asyncio.create_task(
        _run_pipeline(
            session_factory, service, org_id=org_id, user_id=user_id, body=body, queue=queue
        )
    )
    try:
        while (event := await queue.get()) is not None:
            yield event
    finally:
        # Client gone (cancellation/GeneratorExit) or done: leave no stray task, session closed.
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@router.post(
    "/stream",
    summary="Answer a question, streaming progress stages and then the verified answer (SSE)",
    response_class=StreamingResponse,
)
async def stream_answer(
    body: AnswerRequest,
    request: Request,
    principal: ChatUser,
    session: SessionDep,
    service: AnswerServiceDep,
) -> StreamingResponse:
    """Raw model tokens are never streamed: the answer is verified first, then sent once."""
    if body.conversation_id is not None:
        # Fail with a real status code before the stream starts.
        found = await ConversationRepository(session, principal.org_id).get_for_user(
            body.conversation_id, principal.user_id
        )
        if found is None:
            raise NotFoundError("Conversation not found")
    if not screen_input(body.question).allowed:
        # Refuse with a real status code before the stream starts (and record why).
        await Guardrails.for_session(session).check_input(
            body.question,
            org_id=principal.org_id,
            user_id=principal.user_id,
            source="answers.input",
        )
    return StreamingResponse(
        _event_stream(
            request.app.state.session_factory,
            service,
            org_id=principal.org_id,
            user_id=principal.user_id,
            body=body,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
