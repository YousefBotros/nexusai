"""RAG answer endpoint: one authenticated request runs the whole answer pipeline (Phase 3).

The caller's organization and user come only from verified token claims. The request body
contains the question and nothing else that could influence authorization.
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from nexusai.api.deps import PrincipalDep, SessionDep, SettingsDep
from nexusai.core.exceptions import ServiceUnavailableError
from nexusai.services.answers import (
    AnswerResult,
    AnswerService,
    AnswerUnavailableError,
    build_answer_service,
)
from nexusai.services.conversations import answer_in_conversation

router = APIRouter(prefix="/answers", tags=["answers"])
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


class AnswerOut(BaseModel):
    status: Literal["answered", "abstained"]
    reason: str | None
    answer: str | None
    claims: list[ClaimOut]
    citations: list[CitationOut]
    conversation_id: str
    rewritten_query: str | None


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
    )


@router.post("", response_model=AnswerOut, summary="Answer a question from documents you may read")
async def create_answer(
    body: AnswerRequest,
    principal: PrincipalDep,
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
