"""Conversation memory for agent runs (P4-08, reusing P3-01's conversations and messages).

History is the latest stored summary plus the turns after it, capped by a message and character
budget. When the turns outgrow the budget, the older ones are folded into a new summary, stored as
a `system` message so later runs reuse it instead of summarising again.

Which turns a summary covers follows from its timestamp alone: when a summary is written at time T,
it covers every turn before T except the `KEEP_TURNS` most recent ones, which stay verbatim.
If the model is unavailable or returns garbage, older turns are simply dropped and nothing is
stored, so memory can degrade but never block a run.
"""

import asyncio
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.db.models.conversation import Message
from nexusai.db.repositories.conversation import MessageRepository
from nexusai.llm.base import LLMClient, LLMError
from nexusai.llm.prompts import PromptTemplate, load_prompt
from nexusai.rag.rewrite import MAX_HISTORY_TURNS, MAX_TURN_CHARS, Turn

# The rewriter reads only its last MAX_HISTORY_TURNS entries, and the summary travels as one of
# them: keeping one turn fewer verbatim is what lets the summary reach it.
KEEP_TURNS = MAX_HISTORY_TURNS - 1
MAX_HISTORY_CHARS = 4000
MAX_SUMMARY_CHARS = 1500
SUMMARY_ROLE = "system"


class _SummaryOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=1, max_length=MAX_SUMMARY_CHARS)


@dataclass(frozen=True)
class History:
    summary: str | None
    turns: tuple[Turn, ...]

    def to_state(self) -> list[dict[str, str]]:
        head = [{"role": "summary", "content": self.summary}] if self.summary else []
        return head + [{"role": t.role, "content": t.content} for t in self.turns]


def _turn(role: str, content: str) -> Turn:
    return Turn("user" if role == "user" else "assistant", content)


def turns_from_state(history: Sequence[dict[str, str]]) -> list[Turn]:
    """The rewriter only knows user and assistant turns; the summary becomes a leading note."""
    turns: list[Turn] = []
    for item in history:
        if item["role"] == "summary":
            note = f"(Summary of the earlier conversation) {item['content']}"
            turns.append(Turn("assistant", note))
        elif item["role"] in ("user", "assistant"):
            turns.append(_turn(item["role"], item["content"]))
    return turns


def _over_budget(turns: Sequence[Turn]) -> bool:
    return len(turns) > KEEP_TURNS or sum(len(t.content) for t in turns) > MAX_HISTORY_CHARS


def _split(rows: Sequence[Message]) -> tuple[Message | None, list[Turn]]:
    """The latest summary and the turns it does not cover."""
    summaries = [m for m in rows if m.role == SUMMARY_ROLE]
    turns = [m for m in rows if m.role in ("user", "assistant")]
    latest = summaries[-1] if summaries else None
    if latest is not None:
        before = [m for m in turns if m.created_at < latest.created_at]
        after = [m for m in turns if m.created_at >= latest.created_at]
        turns = before[-KEEP_TURNS:] + after
    return latest, [_turn(m.role, m.content) for m in turns]


class ConversationMemory:
    def __init__(
        self,
        llm: LLMClient,
        *,
        prompt: PromptTemplate | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self._llm = llm
        self._prompt = prompt or load_prompt("conversation_summary", "v1")
        self._timeout = timeout_s

    async def load(
        self, session: AsyncSession, org_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> History:
        """History for a new run. May write one summary message (and commits it if so)."""
        messages = MessageRepository(session, org_id)
        latest, turns = _split(await messages.list_for_conversation(conversation_id))
        summary = latest.content if latest is not None else None
        if not _over_budget(turns):
            return History(summary, tuple(turns))
        older, keep = turns[:-KEEP_TURNS], turns[-KEEP_TURNS:]
        # A model call: off the event loop, like every other provider call.
        new_summary = await asyncio.to_thread(self._summarise, summary, older) if older else None
        if new_summary is None:
            # Degrade: drop what does not fit, store nothing.
            return History(summary, tuple(_fit(keep)))
        await messages.add(
            Message(
                conversation_id=conversation_id,
                role=SUMMARY_ROLE,
                content=new_summary,
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()
        return History(new_summary, tuple(_fit(keep)))

    def _summarise(self, previous: str | None, older: Sequence[Turn]) -> str | None:
        user = self._prompt.render_user(
            previous_summary=previous or "(none)",
            turns="\n".join(f"{t.role}: {t.content[:MAX_TURN_CHARS]}" for t in older),
        )
        try:
            response = self._llm.complete(
                system=self._prompt.system, user=user, json_mode=True, timeout_s=self._timeout
            )
            return _SummaryOutput.model_validate(json.loads(response.text)).summary.strip()
        except (LLMError, ValueError, ValidationError):
            return None


def _fit(turns: Sequence[Turn]) -> list[Turn]:
    """The most recent turns whose total length fits the character budget."""
    kept: list[Turn] = []
    used = 0
    for turn in reversed(turns):
        used += len(turn.content)
        if used > MAX_HISTORY_CHARS:
            break
        kept.append(turn)
    return list(reversed(kept))
