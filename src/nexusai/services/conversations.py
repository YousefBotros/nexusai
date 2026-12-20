"""Conversation-aware answering: load history, answer, and persist the exchange atomically.

Nothing is stored unless the answer pipeline succeeds, so an outage never leaves an empty
conversation or a dangling question behind.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.exceptions import NotFoundError
from nexusai.db.models.conversation import Conversation, Message
from nexusai.db.repositories.conversation import ConversationRepository, MessageRepository
from nexusai.rag.rewrite import MAX_HISTORY_TURNS, Turn
from nexusai.services.answers import (
    AnswerResult,
    AnswerService,
    AnswerUnavailableError,
    StageCallback,
)

TITLE_CHARS = 80


@dataclass(frozen=True)
class ConversationAnswer:
    conversation_id: uuid.UUID
    result: AnswerResult


def _assistant_content(result: AnswerResult) -> str:
    if result.status == "abstained":
        return f"[abstained: {result.reason}]"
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

    conversation: Conversation | None = None
    history: list[Turn] = []
    if conversation_id is not None:
        conversation = await conversations.get_for_user(conversation_id, user_id)
        if conversation is None:
            raise NotFoundError("Conversation not found")
        rows = await messages.recent_turns(conversation.id, limit=MAX_HISTORY_TURNS)
        history = _to_turns(rows)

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

    if conversation is None:
        conversation = await conversations.add(
            Conversation(user_id=user_id, title=question.strip()[:TITLE_CHARS])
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
