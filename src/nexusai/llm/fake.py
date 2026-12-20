"""Deterministic LLM for tests. Scripts responses and records every prompt it receives."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from nexusai.llm.base import LLMError, LLMResponse


class FakeLLM:
    def __init__(
        self,
        responses: Sequence[str | BaseException] | Callable[[str, str], str],
        *,
        model: str = "fake-model",
    ) -> None:
        self.model = model
        self._responses = responses
        self._index = 0
        self.calls: list[tuple[str, str, bool]] = []

    def complete(self, *, system: str, user: str, json_mode: bool, timeout_s: float) -> LLMResponse:
        self.calls.append((system, user, json_mode))
        if callable(self._responses):
            return LLMResponse(text=self._responses(system, user), model=self.model)
        if self._index >= len(self._responses):
            raise LLMError("FakeLLM script exhausted")
        item = self._responses[self._index]
        self._index += 1
        if isinstance(item, BaseException):
            raise item
        return LLMResponse(text=item, model=self.model)
