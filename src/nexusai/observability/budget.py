"""Daily provider token caps, so free-tier credit cannot drain (cost control).

Every Gemini and Jina call is checked here just before its HTTP request and charged afterwards from
`record_usage`, so one counter per provider per UTC day covers answers, agents, ingestion and
evaluation alike. Past the cap the call raises `ProviderBudgetExceeded`, an `LLMUnavailable`: the
answer path already turns that into "temporarily unavailable" and the reranker into hybrid order,
so nothing new is shown to users.

The count lives in Redis so the API and the Celery workers share it. If Redis cannot be reached
the cap fails open with a warning: losing the cap for a moment is better than losing answers.
A cap of 0 means no cap. Until `configure_provider_budget` runs, nothing is capped.
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from datetime import UTC, datetime
from typing import Protocol

import redis
from redis.exceptions import RedisError

from nexusai.core.config import Settings
from nexusai.llm.base import LLMUnavailable

logger = logging.getLogger(__name__)

KEY_TTL_SECONDS = 2 * 24 * 3600


class ProviderBudgetExceeded(LLMUnavailable):
    """Today's token cap for a provider is used up. Not retried: it resets at 00:00 UTC."""

    retryable = False


class TokenCounter(Protocol):
    def used(self, key: str) -> int: ...

    def add(self, key: str, tokens: int) -> None: ...


class MemoryCounter:
    def __init__(self) -> None:
        self._counts: defaultdict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def used(self, key: str) -> int:
        with self._lock:
            return self._counts[key]

    def add(self, key: str, tokens: int) -> None:
        with self._lock:
            self._counts[key] += tokens


class RedisCounter:
    def __init__(self, client: redis.Redis) -> None:
        self._client = client

    @classmethod
    def from_url(cls, url: str) -> RedisCounter:
        return cls(redis.Redis.from_url(url, socket_timeout=1.0, socket_connect_timeout=1.0))

    def used(self, key: str) -> int:
        value = self._client.get(key)
        return int(value) if value is not None else 0

    def add(self, key: str, tokens: int) -> None:
        pipe = self._client.pipeline()
        pipe.incrby(key, tokens)
        pipe.expire(key, KEY_TTL_SECONDS)
        pipe.execute()


class ProviderBudget:
    def __init__(self, counter: TokenCounter, caps: dict[str, int]) -> None:
        self._counter = counter
        self._caps = {provider: cap for provider, cap in caps.items() if cap > 0}

    @staticmethod
    def key(provider: str, day: str | None = None) -> str:
        day = day or datetime.now(UTC).date().isoformat()
        return f"nexusai:provider_tokens:{provider}:{day}"

    def check(self, provider: str) -> None:
        cap = self._caps.get(provider)
        if cap is None:
            return
        try:
            used = self._counter.used(self.key(provider))
        except RedisError as exc:
            logger.warning("provider budget unreadable, not enforced (%s)", type(exc).__name__)
            return
        if used >= cap:
            logger.warning(
                "provider daily token cap reached", extra={"provider": provider, "cap": cap}
            )
            raise ProviderBudgetExceeded(f"daily {provider} token cap reached")

    def charge(self, provider: str, tokens: int) -> None:
        if provider not in self._caps or tokens <= 0:
            return
        try:
            self._counter.add(self.key(provider), tokens)
        except RedisError as exc:
            logger.warning("provider budget not updated (%s)", type(exc).__name__)

    def used_today(self, provider: str) -> int:
        return self._counter.used(self.key(provider))


_budget: ProviderBudget | None = None


def configure_provider_budget(settings: Settings) -> ProviderBudget:
    """Install the caps for this process (API, worker, evaluation CLI)."""
    global _budget
    counter: TokenCounter = (
        MemoryCounter()
        if settings.security_state_backend == "memory"
        else RedisCounter.from_url(settings.redis_url)
    )
    _budget = ProviderBudget(
        counter,
        {"gemini": settings.gemini_daily_token_cap, "jina": settings.jina_daily_token_cap},
    )
    return _budget


def reset_provider_budget() -> None:
    global _budget
    _budget = None


def check_provider_budget(provider: str) -> None:
    if _budget is not None:
        _budget.check(provider)


def charge_provider_budget(provider: str, tokens: int) -> None:
    if _budget is not None:
        _budget.charge(provider, tokens)
