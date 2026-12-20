"""Conversation and message repositories. Tenant-scoped; conversations are also per-user."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select

from nexusai.core.pagination import PageParams
from nexusai.db.models.conversation import Conversation, Message
from nexusai.db.repositories.base import TenantRepository


class ConversationRepository(TenantRepository[Conversation]):
    model = Conversation

    async def get_for_user(
        self, conversation_id: uuid.UUID, user_id: uuid.UUID
    ) -> Conversation | None:
        """A conversation is private to its creator: another user's looks like a missing one."""
        stmt = self._select().where(
            Conversation.id == conversation_id, Conversation.user_id == user_id
        )
        return (await self._session.scalars(stmt)).one_or_none()

    async def list_for_user(
        self, user_id: uuid.UUID, params: PageParams
    ) -> tuple[Sequence[Conversation], int]:
        stmt = (
            self._select()
            .where(Conversation.user_id == user_id)
            .order_by(Conversation.created_at.desc(), Conversation.id)
            .limit(params.size)
            .offset(params.offset)
        )
        count_stmt = (
            select(func.count())
            .select_from(Conversation)
            .where(Conversation.org_id == self.org_id, Conversation.user_id == user_id)
        )
        rows = (await self._session.scalars(stmt)).all()
        total = (await self._session.execute(count_stmt)).scalar_one()
        return rows, total


class MessageRepository(TenantRepository[Message]):
    model = Message

    async def list_for_conversation(self, conversation_id: uuid.UUID) -> list[Message]:
        stmt = (
            self._select()
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.asc(), Message.id)
        )
        return list((await self._session.scalars(stmt)).all())

    async def recent_turns(self, conversation_id: uuid.UUID, limit: int) -> list[Message]:
        """The last `limit` messages, oldest first."""
        stmt = (
            self._select()
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limit)
        )
        rows = (await self._session.scalars(stmt)).all()
        return list(reversed(rows))
