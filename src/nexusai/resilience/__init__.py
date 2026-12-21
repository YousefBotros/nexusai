"""Timeouts, retries and circuit breakers for calls to dependencies (P9-01).

Each dependency (Gemini, Jina embeddings, Jina reranker, Qdrant, the ERP) has one circuit breaker
per process. A call goes: breaker check → attempt → on a transient failure, jittered backoff and
another attempt, up to the policy's limit. Only transient failures count against the breaker: a
4xx means the dependency is up and answering. When the breaker is open the call fails at once
with `CircuitOpenError`, so a dead dependency costs no timeouts; after `reset_after` seconds one
probe call is let through and its outcome closes or reopens the breaker.

The timeout itself is set on each client (httpx, Qdrant); this module decides what happens after.
"""

from __future__ import annotations

from nexusai.core.config import Settings
from nexusai.resilience.breaker import (
    BreakerState,
    CircuitBreaker,
    CircuitOpenError,
    breaker,
    configure_breakers,
    reset_breakers,
)
from nexusai.resilience.retry import RetryPolicy, acall, call

__all__ = [
    "BreakerState",
    "CircuitBreaker",
    "CircuitOpenError",
    "RetryPolicy",
    "acall",
    "breaker",
    "call",
    "configure_breakers",
    "configure_resilience",
    "default_policy",
    "reset_breakers",
]


_policy = RetryPolicy()


def default_policy() -> RetryPolicy:
    """The retry policy for dependency calls in this process (see `configure_resilience`)."""
    return _policy


def configure_resilience(settings: Settings) -> None:
    """Install this process's retry policy and breaker thresholds (API, worker, CLIs)."""
    global _policy
    _policy = RetryPolicy(attempts=settings.dependency_retry_attempts)
    configure_breakers(
        failure_threshold=settings.circuit_failure_threshold,
        reset_after=settings.circuit_reset_seconds,
    )
