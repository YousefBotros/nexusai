"""P9-01: retry with jittered backoff (transient errors only) and circuit breakers."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from prometheus_client import REGISTRY
from qdrant_client import QdrantClient

from nexusai.integrations.erp import ErpSubmission, ErpUnavailable, HttpErpClient
from nexusai.llm.base import LLMRejected, LLMUnavailable
from nexusai.llm.gemini import GeminiClient
from nexusai.rag.hybrid import HybridRetriever
from nexusai.rag.scope import RetrievalScope
from nexusai.resilience import (
    BreakerState,
    CircuitBreaker,
    CircuitOpenError,
    RetryPolicy,
    acall,
    breaker,
    call,
    configure_breakers,
)
from nexusai.resilience.qdrant import qdrant_call


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Transient(RuntimeError):
    retryable = True


class Permanent(RuntimeError):
    retryable = False


def failing(times: int, exc: Exception, then: str = "ok"):  # type: ignore[no-untyped-def]
    calls = []

    def fn() -> str:
        calls.append(1)
        if len(calls) <= times:
            raise exc
        return then

    return fn, calls


def no_sleep(_: float) -> None:
    pass


def test_the_backoff_is_jittered_and_capped() -> None:
    policy = RetryPolicy(attempts=5, base_delay=1.0, max_delay=4.0)

    assert policy.delay(0, rand=lambda: 1.0) == 1.0
    assert policy.delay(10, rand=lambda: 1.0) == 4.0
    assert policy.delay(3, rand=lambda: 0.0) == 0.0


def test_a_transient_failure_is_retried_until_it_succeeds() -> None:
    fn, calls = failing(2, Transient())

    result = call(fn, breaker=CircuitBreaker("t"), policy=RetryPolicy(attempts=3), sleep=no_sleep)

    assert (result, len(calls)) == ("ok", 3)


def test_a_permanent_failure_is_not_retried() -> None:
    fn, calls = failing(1, Permanent())

    with pytest.raises(Permanent):
        call(fn, breaker=CircuitBreaker("t"), policy=RetryPolicy(attempts=3), sleep=no_sleep)
    assert len(calls) == 1


def test_retries_stop_at_the_policy_limit() -> None:
    fn, calls = failing(9, Transient())

    with pytest.raises(Transient):
        call(fn, breaker=CircuitBreaker("t"), policy=RetryPolicy(attempts=2), sleep=no_sleep)
    assert len(calls) == 2


def test_the_breaker_opens_after_consecutive_failures_and_then_fails_fast() -> None:
    cb = CircuitBreaker("t", failure_threshold=3, reset_after=30, clock=Clock())
    fn, calls = failing(99, Transient())
    for _ in range(3):
        with pytest.raises(Transient):
            call(fn, breaker=cb, policy=RetryPolicy(attempts=1))

    with pytest.raises(CircuitOpenError) as opened:
        call(fn, breaker=cb, policy=RetryPolicy(attempts=1))

    assert cb.state is BreakerState.OPEN
    assert len(calls) == 3  # the fourth call never reached the dependency
    assert opened.value.retry_after == 30


def test_rejections_do_not_count_against_the_breaker() -> None:
    cb = CircuitBreaker("t", failure_threshold=2, clock=Clock())
    fn, _ = failing(99, Permanent())
    for _ in range(5):
        with pytest.raises(Permanent):
            call(fn, breaker=cb, policy=RetryPolicy(attempts=1))

    assert cb.state is BreakerState.CLOSED


def test_after_the_reset_time_one_probe_closes_a_recovered_breaker() -> None:
    clock = Clock()
    cb = CircuitBreaker("t", failure_threshold=1, reset_after=30, clock=clock)
    cb.record_failure()
    clock.now = 31

    assert call(lambda: "ok", breaker=cb, policy=RetryPolicy(attempts=1)) == "ok"
    assert cb.state is BreakerState.CLOSED


def test_a_failed_probe_reopens_the_breaker() -> None:
    clock = Clock()
    cb = CircuitBreaker("t", failure_threshold=1, reset_after=30, clock=clock)
    cb.record_failure()
    clock.now = 31
    fn, _ = failing(1, Transient())

    with pytest.raises(Transient):
        call(fn, breaker=cb, policy=RetryPolicy(attempts=1))

    assert cb.state is BreakerState.OPEN
    with pytest.raises(CircuitOpenError):
        cb.before_call()


def test_only_one_probe_is_let_through_while_half_open() -> None:
    clock = Clock()
    cb = CircuitBreaker("t", failure_threshold=1, reset_after=30, clock=clock)
    cb.record_failure()
    clock.now = 31

    cb.before_call()  # the probe
    with pytest.raises(CircuitOpenError):
        cb.before_call()


def test_the_breaker_state_is_exported_as_a_metric() -> None:
    cb = CircuitBreaker("metric_probe", failure_threshold=1, clock=Clock())
    cb.record_failure()

    value = REGISTRY.get_sample_value("nexusai_circuit_state", {"dependency": "metric_probe"})
    assert value == 2


def test_async_calls_retry_the_same_way() -> None:
    attempts: list[int] = []

    async def fn() -> str:
        attempts.append(1)
        if len(attempts) == 1:
            raise Transient()
        return "ok"

    policy = RetryPolicy(attempts=2, base_delay=0)
    assert asyncio.run(acall(fn, breaker=CircuitBreaker("t"), policy=policy)) == "ok"
    assert len(attempts) == 2


# --- applied to the clients -------------------------------------------------------------------


def gemini(handler) -> GeminiClient:  # type: ignore[no-untyped-def]
    return GeminiClient(
        api_key="k",
        model="m",
        transport=httpx.MockTransport(handler),
        retry=RetryPolicy(attempts=2, base_delay=0),
    )


OK = {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}


def test_gemini_retries_a_server_error() -> None:
    statuses = iter([503, 200])
    seen: list[int] = []

    def handler(_: httpx.Request) -> httpx.Response:
        status = next(statuses)
        seen.append(status)
        return httpx.Response(status, json=OK)

    assert gemini(handler).complete(system="s", user="u", json_mode=False, timeout_s=1).text == "hi"
    assert seen == [503, 200]


def test_gemini_does_not_retry_a_rejection() -> None:
    seen: list[int] = []

    def handler(_: httpx.Request) -> httpx.Response:
        seen.append(400)
        return httpx.Response(400)

    with pytest.raises(LLMRejected):
        gemini(handler).complete(system="s", user="u", json_mode=False, timeout_s=1)
    assert len(seen) == 1


def test_an_open_gemini_circuit_fails_as_unavailable_without_a_request() -> None:
    configure_breakers(failure_threshold=1, reset_after=60)
    breaker("gemini").record_failure()
    seen: list[httpx.Request] = []

    with pytest.raises(LLMUnavailable, match="circuit is open"):
        gemini(lambda r: seen.append(r) or httpx.Response(200, json=OK)).complete(
            system="s", user="u", json_mode=False, timeout_s=1
        )
    assert seen == []


def test_an_unreachable_qdrant_opens_its_breaker() -> None:
    configure_breakers(failure_threshold=2, reset_after=60)
    client = QdrantClient(url="http://127.0.0.1:9", timeout=1)  # nothing listens on port 9
    for _ in range(2):
        with pytest.raises(Exception) as err:
            qdrant_call(lambda: client.get_collections(), RetryPolicy(attempts=1))
        assert not isinstance(err.value, CircuitOpenError)

    with pytest.raises(CircuitOpenError):
        qdrant_call(lambda: client.get_collections(), RetryPolicy(attempts=1))


def test_retrieval_fails_fast_while_the_qdrant_circuit_is_open() -> None:
    configure_breakers(failure_threshold=1, reset_after=60)
    breaker("qdrant").record_failure()

    class Embedder:
        def embed_query(self, text: str) -> list[float]:
            return [0.1, 0.2]

    retriever = HybridRetriever(
        QdrantClient(url="http://127.0.0.1:9", timeout=1), Embedder(), collection_name="c"
    )
    scope = RetrievalScope(
        org_id=uuid.uuid4(), user_id=uuid.uuid4(), document_ids=frozenset({uuid.uuid4()})
    )
    with pytest.raises(CircuitOpenError):
        retriever.search("hotel limit", scope, top_k=3)


def test_an_open_erp_circuit_says_how_long_to_wait() -> None:
    configure_breakers(failure_threshold=1, reset_after=45)
    breaker("erp").record_failure()
    client = HttpErpClient("http://erp.invalid", "k")
    submission = ErpSubmission("r", "e", None, "c", 1, "USD", None, "d")  # type: ignore[arg-type]

    with pytest.raises(ErpUnavailable) as err:
        asyncio.run(client.create_reimbursement(submission, idempotency_key="k1"))

    assert str(err.value) == "circuit_open"
    assert err.value.retry_after is not None and 44 < err.value.retry_after <= 45
