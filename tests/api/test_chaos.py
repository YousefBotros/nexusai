"""Chaos scenarios through the HTTP API (P9-07): each dependency is made unreachable at the
socket, refused or black-holed, and the real client for it takes the production path: its
timeout, retries, circuit breaker and error mapping. The outcome must be what the degradation
matrix promises (README, "Reliability"), within a bounded time.

The ERP scenario is in tests/workflows/test_erp_chaos.py. Run them all with `make chaos`.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from qdrant_client import QdrantClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.api.test_answers import ask
from tests.api.test_answers import make_app as make_app  # noqa: F401  (fixture)
from tests.api.test_degradation_matrix import setup
from tests.chaos_support import FAILURES, dead_endpoint
from tests.integration.test_answer_service import answer_json

from nexusai.api.app import create_app
from nexusai.cache import cache_from_settings
from nexusai.core.config import Settings
from nexusai.core.health import build_default_checks
from nexusai.db.models.security import SecurityEvent
from nexusai.llm.fake import FakeLLM
from nexusai.llm.gemini import GeminiClient
from nexusai.rag.hybrid import HybridRetriever
from nexusai.rag.rerank import JinaReranker
from nexusai.resilience import RetryPolicy, breaker, configure_breakers
from nexusai.resilience.breaker import BreakerState
from nexusai.services.answers import AnswerService

pytestmark = pytest.mark.chaos

TIMEOUT_S = 0.5  # every client below gets this; a blackholed call must end near it
BOUND_S = 5.0  # one request, retries included, must finish well inside this
FAST_S = 0.5  # with the circuit open, no network wait at all
NO_RETRY_DELAY = RetryPolicy(attempts=2, base_delay=0)


@pytest.fixture(params=FAILURES)
def dead(request: pytest.FixtureRequest) -> Iterator[tuple[str, int]]:
    with dead_endpoint(request.param) as endpoint:
        yield endpoint


async def timed_ask(app, token: str):  # type: ignore[no-untyped-def]
    start = time.monotonic()
    resp = await ask(app, token)
    return resp, time.monotonic() - start


def open_after_one_failure() -> None:
    """After create_app, which applies the configured thresholds: open on the first failure
    and stay open, so the second request shows the fast path."""
    configure_breakers(failure_threshold=1, reset_after=60)


class Outage(httpx.BaseTransport):
    """While `down`, requests go to the real dead socket; then to the healthy transport."""

    def __init__(self, healthy: httpx.BaseTransport) -> None:
        self.down = True
        self._dead = httpx.HTTPTransport()
        self._healthy = healthy

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return (self._dead if self.down else self._healthy).handle_request(request)


def gemini_body(*answer: tuple[str, list[str]]) -> dict[str, object]:
    return {"candidates": [{"content": {"parts": [{"text": answer_json(*answer)}]}}]}


class Embedder:
    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]


# ---- Qdrant down: 503 with a plain message, then the circuit answers at once -----------------
async def test_qdrant_down_is_a_503_and_then_fails_fast(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, dead: tuple[str, int]
) -> None:
    host, port = dead
    employee, _, _ = await setup(client, session, "chaos-qdrant", "The hotel limit is 5000 EGP.")
    qdrant = QdrantClient(url=f"http://{host}:{port}", timeout=1)
    service = AnswerService(
        retriever=HybridRetriever(qdrant, Embedder(), collection_name="v2"),
        llm=FakeLLM([]),  # never reached
    )
    app = make_app(service)
    open_after_one_failure()

    first, first_s = await timed_ask(app, employee.token)
    second, second_s = await timed_ask(app, employee.token)

    assert first.status_code == second.status_code == 503
    assert str(port) not in first.text  # no internal address in the reply
    assert first_s < BOUND_S
    assert breaker("qdrant").state is BreakerState.OPEN
    assert second_s < FAST_S


# ---- LLM down: the passages with a notice; the open circuit skips the model -----------------
async def test_llm_down_returns_the_passages_and_then_skips_the_model(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, dead: tuple[str, int]
) -> None:
    host, port = dead
    employee, store, _ = await setup(client, session, "chaos-llm", "The hotel limit is 5000 EGP.")
    gemini = GeminiClient(
        api_key="k", model="m", base_url=f"http://{host}:{port}", retry=NO_RETRY_DELAY
    )
    app = make_app(AnswerService(retriever=store, llm=gemini, timeout_s=TIMEOUT_S))
    open_after_one_failure()

    first, first_s = await timed_ask(app, employee.token)
    second, second_s = await timed_ask(app, employee.token)

    for resp in (first, second):
        assert resp.status_code == 200
        assert resp.json()["status"] == "passages"
        assert resp.json()["passages"][0]["excerpt"] == "The hotel limit is 5000 EGP."
    assert first_s < BOUND_S
    assert breaker("gemini").state is BreakerState.OPEN
    assert second_s < FAST_S


async def test_the_model_is_used_again_once_it_is_back(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    """Recovery through the real client: down at the socket, the breaker opens; once the
    model is back, one probe goes through and its success closes the breaker. A 1 ms reset
    stands for 'the wait is over' without a sleep: the database work between two requests
    always takes longer."""
    employee, store, chunks = await setup(client, session, "chaos-back", "Hotel: 5000 EGP.")
    with dead_endpoint("refused") as (host, port):
        model = Outage(
            httpx.MockTransport(
                lambda _: httpx.Response(200, json=gemini_body(("Hotel: 5000 EGP.", [chunks[0]])))
            )
        )
        gemini = GeminiClient(
            api_key="k",
            model="m",
            base_url=f"http://{host}:{port}",
            transport=model,
            retry=NO_RETRY_DELAY,
        )
        app = make_app(AnswerService(retriever=store, llm=gemini))
        configure_breakers(failure_threshold=1, reset_after=0.001)

        during = await ask(app, employee.token)
        state_during = breaker("gemini").state
        model.down = False
        after = await ask(app, employee.token)

    assert during.json()["status"] == "passages"
    assert state_during is BreakerState.OPEN
    assert after.json()["status"] == "answered"
    assert breaker("gemini").state is BreakerState.CLOSED


# ---- Reranker down: answered in hybrid order -------------------------------------------------
async def test_reranker_down_still_answers(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, dead: tuple[str, int]
) -> None:
    host, port = dead
    employee, store, chunks = await setup(
        client, session, "chaos-rerank", "The hotel limit is 5000 EGP.", "Taxis are reimbursed."
    )
    reranker = JinaReranker(
        api_key="k",
        model="m",
        base_url=f"http://{host}:{port}",
        timeout_s=TIMEOUT_S,
        retry=NO_RETRY_DELAY,
    )
    llm = FakeLLM([answer_json(("The hotel limit is 5000 EGP.", [chunks[0]]))])
    service = AnswerService(retriever=store, llm=llm, reranker=reranker, top_k=2, candidates=2)

    resp, elapsed = await timed_ask(make_app(service), employee.token)

    assert resp.status_code == 200
    assert resp.json()["status"] == "answered"
    assert elapsed < BOUND_S


# ---- Redis down: chat up (fail open, logged), uploads refused, readiness degraded -----------
async def test_redis_down_keeps_chat_up_refuses_uploads_and_degrades_readiness(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    session: AsyncSession,
    settings: Settings,
    engine: AsyncEngine,
    dead: tuple[str, int],
) -> None:
    host, port = dead
    employee, store, chunks = await setup(
        client, session, "chaos-redis", "The hotel limit is 5000 EGP."
    )
    cfg = settings.model_copy(
        update={
            "redis_url": f"redis://{host}:{port}/0",
            "security_state_backend": "redis",
            "rate_limit_enabled": True,
            "cache_enabled": True,
        }
    )

    async def qdrant_ok() -> None:
        return None

    checks = build_default_checks(cfg, engine) | {"qdrant": qdrant_ok}
    app = create_app(cfg, engine=engine, readiness_checks=checks)
    llm = FakeLLM([answer_json(("The hotel limit is 5000 EGP.", [chunks[0]]))])
    app.state.answer_service = AnswerService(
        retriever=store, llm=llm, cache=cache_from_settings(cfg)
    )
    headers = {"Authorization": f"Bearer {employee.token}"}

    start = time.monotonic()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        answer = await c.post("/api/v1/answers", json={"question": "Hotel limit?"}, headers=headers)
        upload = await c.post("/api/v1/documents", headers=headers)
        ready = await c.get("/health/ready")
    elapsed = time.monotonic() - start

    assert answer.status_code == 200 and answer.json()["status"] == "answered"
    assert upload.status_code == 503
    assert ready.status_code == 200 and ready.json()["status"] == "degraded"
    assert ready.json()["checks"]["redis"] == "fail"
    assert elapsed < 3 * BOUND_S
    events = (
        await session.scalars(select(SecurityEvent).where(SecurityEvent.source == "rate_limit"))
    ).all()
    assert any(e.detail.get("policy") == "fail_open" for e in events)
