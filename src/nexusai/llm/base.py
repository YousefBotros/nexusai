"""Provider-neutral LLM interface and error taxonomy.

Errors are classified so callers can decide what is safe to retry. Messages never contain
credentials or request bodies.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class LLMError(RuntimeError):
    """Base class. Carries no provider payload."""

    retryable = False


class LLMTimeout(LLMError):
    retryable = True


class LLMRateLimited(LLMError):
    retryable = True


class LLMUnavailable(LLMError):
    """The provider returned a server error."""

    retryable = True


class LLMRejected(LLMError):
    """The provider refused the request (bad input, safety block, or bad key). Not retried."""


class LLMMalformedOutput(LLMError):
    """The response could not be parsed or failed validation."""


class LLMConfigurationError(LLMError):
    """A required setting is missing. Raised before any request is made."""


@dataclass(frozen=True)
class LLMResponse:
    text: str
    model: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class LLMClient(Protocol):
    model: str

    def complete(
        self,
        *,
        system: str,
        user: str,
        json_mode: bool,
        timeout_s: float,
    ) -> LLMResponse: ...
