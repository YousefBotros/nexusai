"""Intent classification (ADR-0010 decision 3).

The model chooses from a closed set and reports a confidence. Anything else (a model error,
malformed JSON, an unknown intent, or low confidence) becomes `clarify`, so every graph edge reads a
validated value and a broken model can only ever cause a clarifying question.
"""

import json
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nexusai.llm.base import LLMClient, LLMError
from nexusai.llm.prompts import PromptTemplate, load_prompt

Intent = Literal["knowledge_question", "workflow_request", "chit_chat", "out_of_scope"]
Route = Literal["rag_answer", "workflow", "chit_chat", "refuse", "clarify"]

ROUTES: dict[Intent, Route] = {
    "knowledge_question": "rag_answer",
    "workflow_request": "workflow",
    "chit_chat": "chit_chat",
    "out_of_scope": "refuse",
}
DEFAULT_CONFIDENCE_THRESHOLD = 0.6
MAX_MESSAGE_CHARS = 2000


class _IntentOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Intent
    confidence: float = Field(ge=0.0, le=1.0)


@dataclass(frozen=True)
class Classification:
    route: Route
    intent: Intent | None
    confidence: float | None
    fallback_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class IntentClassifier:
    def __init__(
        self,
        llm: LLMClient,
        *,
        prompt: PromptTemplate | None = None,
        threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        timeout_s: float = 10.0,
    ) -> None:
        self._llm = llm
        self._prompt = prompt or load_prompt("intent_classify", "v1")
        self._threshold = threshold
        self._timeout = timeout_s

    def classify(self, message: str) -> Classification:
        user = self._prompt.render_user(message=message[:MAX_MESSAGE_CHARS])
        try:
            response = self._llm.complete(
                system=self._prompt.system, user=user, json_mode=True, timeout_s=self._timeout
            )
            parsed = _IntentOutput.model_validate(json.loads(response.text))
        except (LLMError, ValueError, ValidationError) as exc:
            return Classification("clarify", None, None, fallback_reason=type(exc).__name__)
        route = "clarify" if parsed.confidence < self._threshold else ROUTES[parsed.intent]
        return Classification(
            route,
            parsed.intent,
            parsed.confidence,
            fallback_reason="low_confidence" if route == "clarify" else None,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
        )
