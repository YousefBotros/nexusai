"""Conversation-aware query rewriting (Task 5). Returns a standalone query string, nothing else.

The rewriter has no access to RetrievalScope and returns only text, so a model cannot change
authorization. Any failure falls back to the original question, so retrieval never depends on the
model being available or correct.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nexusai.llm.base import LLMClient, LLMError
from nexusai.llm.prompts import PromptTemplate, load_prompt

MAX_QUESTION_CHARS = 500
MAX_HISTORY_TURNS = 4
MAX_TURN_CHARS = 600


@dataclass(frozen=True)
class Turn:
    role: Literal["user", "assistant"]
    content: str


class _RewriteOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    standalone_question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


@dataclass(frozen=True)
class RewriteResult:
    query: str
    rewritten: bool
    fallback_reason: str | None = None


def _format_history(history: Sequence[Turn]) -> str:
    recent = list(history)[-MAX_HISTORY_TURNS:]
    lines = [f"{t.role}: {t.content[:MAX_TURN_CHARS]}" for t in recent]
    return "\n".join(lines) if lines else "(none)"


class QueryRewriter:
    def __init__(
        self,
        llm: LLMClient,
        *,
        prompt: PromptTemplate | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self._llm = llm
        self._prompt = prompt or load_prompt("query_rewrite", "v1")
        self._timeout = timeout_s

    def rewrite(self, question: str, history: Sequence[Turn] = ()) -> RewriteResult:
        cleaned = question.strip()
        if not cleaned:
            return RewriteResult(query="", rewritten=False, fallback_reason="empty_question")
        if not history:
            # Nothing to resolve, so no model call is made.
            return RewriteResult(query=cleaned, rewritten=False)
        user = self._prompt.render_user(
            history=_format_history(history), question=cleaned[:MAX_QUESTION_CHARS]
        )
        try:
            response = self._llm.complete(
                system=self._prompt.system, user=user, json_mode=True, timeout_s=self._timeout
            )
            parsed = _RewriteOutput.model_validate(json.loads(response.text))
        except (LLMError, ValueError, ValidationError) as exc:
            return RewriteResult(query=cleaned, rewritten=False, fallback_reason=type(exc).__name__)
        return RewriteResult(query=parsed.standalone_question.strip(), rewritten=True)
