"""Conversation history endpoints. A caller only ever sees their own conversations."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from nexusai.api.deps import SessionDep
from nexusai.api.v1.answers import ChatUser
from nexusai.core.exceptions import NotFoundError
from nexusai.core.pagination import Page, PageParams, page_params
from nexusai.db.repositories.conversation import ConversationRepository, MessageRepository

router = APIRouter(prefix="/conversations", tags=["conversations"])


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str | None
    created_at: datetime


class MessageOut(BaseModel):
    role: str
    content: str
    citations: list[Any]
    created_at: datetime


class ConversationDetailOut(ConversationOut):
    messages: list[MessageOut]


@router.get("", response_model=Page[ConversationOut], summary="List your conversations")
async def list_conversations(
    principal: ChatUser,
    session: SessionDep,
    params: Annotated[PageParams, Depends(page_params)],
) -> Page[ConversationOut]:
    rows, total = await ConversationRepository(session, principal.org_id).list_for_user(
        principal.user_id, params
    )
    items = [ConversationOut(id=r.id, title=r.title, created_at=r.created_at) for r in rows]
    return Page.build(items, total, params)


@router.get(
    "/{conversation_id}", response_model=ConversationDetailOut, summary="Read one conversation"
)
async def get_conversation(
    conversation_id: uuid.UUID, principal: ChatUser, session: SessionDep
) -> ConversationDetailOut:
    conversation = await ConversationRepository(session, principal.org_id).get_for_user(
        conversation_id, principal.user_id
    )
    if conversation is None:
        raise NotFoundError("Conversation not found")
    rows = await MessageRepository(session, principal.org_id).list_for_conversation(conversation.id)
    return ConversationDetailOut(
        id=conversation.id,
        title=conversation.title,
        created_at=conversation.created_at,
        messages=[
            MessageOut(
                role=m.role, content=m.content, citations=list(m.citations), created_at=m.created_at
            )
            for m in rows
        ],
    )
