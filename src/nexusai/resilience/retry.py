"""Retry with full-jitter exponential backoff, behind a circuit breaker.

`call` is for the synchronous provider clients (run in worker threads), `acall` for async code
(the ERP client). Both retry only exceptions `is_transient` accepts; anything else, including
`CircuitOpenError`, propagates at once.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from nexusai.resilience.breaker import CircuitBreaker

T = TypeVar("T")


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 2  # total tries, including the first
    base_delay: float = 0.2
    max_delay: float = 2.0

    def __post_init__(self) -> None:
        if self.attempts < 1 or self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("attempts must be >= 1 and delays non-negative")

    def delay(self, retry: int, rand: Callable[[], float] = random.random) -> float:
        """Full jitter (AWS architecture blog): uniform in [0, min(max, base * 2**retry)], so
        clients that failed together do not retry together."""
        return float(rand() * min(self.max_delay, self.base_delay * 2**retry))


def retryable(exc: BaseException) -> bool:
    """The default test: the project's error types carry `retryable`."""
    return bool(getattr(exc, "retryable", False))


def call(
    fn: Callable[[], T],
    *,
    breaker: CircuitBreaker,
    policy: RetryPolicy,
    is_transient: Callable[[BaseException], bool] = retryable,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    for attempt in range(policy.attempts):
        breaker.before_call()
        try:
            result = fn()
        except Exception as exc:
            if not is_transient(exc):
                breaker.record_success()  # it answered; the request was the problem
                raise
            breaker.record_failure()
            if attempt + 1 >= policy.attempts:
                raise
            sleep(policy.delay(attempt))
        else:
            breaker.record_success()
            return result
    raise AssertionError("unreachable")  # pragma: no cover


async def acall(
    fn: Callable[[], Awaitable[T]],
    *,
    breaker: CircuitBreaker,
    policy: RetryPolicy,
    is_transient: Callable[[BaseException], bool] = retryable,
) -> T:
    for attempt in range(policy.attempts):
        breaker.before_call()
        try:
            result = await fn()
        except Exception as exc:
            if not is_transient(exc):
                breaker.record_success()
                raise
            breaker.record_failure()
            if attempt + 1 >= policy.attempts:
                raise
            await asyncio.sleep(policy.delay(attempt))
        else:
            breaker.record_success()
            return result
    raise AssertionError("unreachable")  # pragma: no cover
