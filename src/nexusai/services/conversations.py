"""Conversation-aware answering: load history, answer, and persist the exchange atomically.

Nothing is stored unless the answer pipeline succeeds, so an outage never leaves an empty
conversation or a dangling question behind.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.exceptions import NotFoundError
from nexusai.core.logging import bind_log_context
from nexusai.db.models.conversation import Conversation, Message
from nexusai.db.repositories.conversation import ConversationRepository, MessageRepository
from nexusai.rag.rewrite import MAX_HISTORY_TURNS, Turn
from nexusai.security.guardrails.screen import clean_output
from nexusai.services.answers import (
    AnswerResult,
    AnswerService,
    AnswerUnavailableError,
    StageCallback,
)
from nexusai.services.guardrails import Guardrails

TITLE_CHARS = 80


@dataclass(frozen=True)
class ConversationAnswer:
    conversation_id: uuid.UUID
    result: AnswerResult


def _assistant_content(result: AnswerResult) -> str:
    if result.status in ("abstained", "passages"):
        return f"[{result.status}: {result.reason}]"
    return result.answer or ""


def _citations_json(result: AnswerResult) -> list[dict[str, Any]]:
    return [
        {
            "chunk_id": c.chunk_id,
            "document_id": str(c.document_id),
            "title": c.title,
            "page": c.page,
            "rendered": c.rendered,
        }
        for c in result.citations
    ]


def _to_turns(rows: list[Message]) -> list[Turn]:
    turns: list[Turn] = []
    for m in rows:
        if m.role == "user":
            turns.append(Turn(role="user", content=m.content))
        elif m.role == "assistant":
            turns.append(Turn(role="assistant", content=m.content))
    return turns


async def answer_in_conversation(
    session: AsyncSession,
    service: AnswerService,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    question: str,
    conversation_id: uuid.UUID | None = None,
    on_stage: StageCallback | None = None,
) -> ConversationAnswer:
    conversations = ConversationRepository(session, org_id)
    messages = MessageRepository(session, org_id)
    guard = Guardrails.for_session(session)
    # P5-06: a refused question raises InputRejectedError (400); an allowed one continues with
    # PII redacted, and only the redacted form is sent to the model or stored.
    question = await guard.check_input(
        question, org_id=org_id, user_id=user_id, source="answers.input"
    )

    conversation: Conversation | None = None
    history: list[Turn] = []
    if conversation_id is not None:
        conversation = await conversations.get_for_user(conversation_id, user_id)
        if conversation is None:
            raise NotFoundError("Conversation not found")
        bind_log_context(conversation_id=conversation.id)
        rows = await messages.recent_turns(conversation.id, limit=MAX_HISTORY_TURNS)
        history = _to_turns(rows)
    # A new conversation is only stored if the answer succeeds, but its id is chosen now, so the
    # log lines and usage rows of this very call already name it (P8-01, P8-02).
    new_conversation_id = uuid.uuid4() if conversation is None else None
    if new_conversation_id is not None:
        bind_log_context(conversation_id=new_conversation_id)

    try:
        result = await service.answer(
            session,
            org_id=org_id,
            user_id=user_id,
            question=question,
            history=history,
            on_stage=on_stage,
        )
    except AnswerUnavailableError:
        await session.rollback()
        raise
    result = await _screened(guard, result, org_id=org_id, user_id=user_id)

    if conversation is None:
        conversation = await conversations.add(
            Conversation(
                id=new_conversation_id, user_id=user_id, title=question.strip()[:TITLE_CHARS]
            )
        )
    # Postgres now() is constant within a transaction, so explicit, strictly increasing timestamps
    # keep the question before its reply when history is read back in order.
    asked_at = datetime.now(UTC)
    await messages.add(
        Message(conversation_id=conversation.id, role="user", content=question, created_at=asked_at)
    )
    await messages.add(
        Message(
            conversation_id=conversation.id,
            role="assistant",
            content=_assistant_content(result),
            citations=_citations_json(result),
            created_at=asked_at + timedelta(microseconds=1),
        )
    )
    await session.commit()
    return ConversationAnswer(conversation_id=conversation.id, result=result)


async def _screened(
    guard: Guardrails, result: AnswerResult, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> AnswerResult:
    """Screen the answer before it is stored or returned: withhold it if it carries prompt
    delimiters or injection text, otherwise redact high-risk identifiers in it and its claims."""
    if result.status == "passages":
        return await _screened_passages(guard, result, org_id=org_id, user_id=user_id)
    if result.answer is None:
        return result
    checked = await guard.check_output(
        result.answer, org_id=org_id, user_id=user_id, source="answers.output"
    )
    if checked is None:
        return AnswerResult(
            status="abstained",
            reason="output_blocked",
            answer=None,
            rewritten_query=result.rewritten_query,
        )
    if checked == result.answer:
        return result
    claims = tuple(replace(c, text=clean_output(c.text)) for c in result.claims)
    return replace(result, answer=checked, claims=claims)


async def _screened_passages(
    guard: Guardrails, result: AnswerResult, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> AnswerResult:
    """The same output screen per excerpt: a blocked one is dropped, the rest are redacted."""
    kept = []
    for passage in result.passages:
        checked = await guard.check_output(
            passage.excerpt, org_id=org_id, user_id=user_id, source="answers.passages"
        )
        if checked is not None:
            kept.append(replace(passage, excerpt=checked))
    if not kept:
        return AnswerResult(
            status="abstained",
            reason="output_blocked",
            answer=None,
            rewritten_query=result.rewritten_query,
        )
    return replace(result, passages=tuple(kept))
