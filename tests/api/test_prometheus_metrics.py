"""P8-03: /metrics exports request, pipeline, provider, agent, security and worker metrics.

Metrics live in the process-wide registry, so each test reads the change it caused.
"""

from __future__ import annotations

import json
import math

import httpx
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver
from prometheus_client import REGISTRY
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.agents.fakes import make_deps
from tests.api.test_answers import ask, org_with_employee
from tests.api.test_answers import make_app as make_app  # noqa: F401  (fixture)
from tests.api.test_usage_cost import chat
from tests.conftest import Api
from tests.integration.test_answer_service import FakeStore

from nexusai.agents.graph import build_agent_graph
from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.db.models.security import SecurityEventType, Severity
from nexusai.llm.fake import FakeLLM
from nexusai.observability.metrics import set_worker_gauges
from nexusai.observability.worker_gauges import read_worker_gauges
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.answers import AnswerService
from nexusai.services.security_events import record_security_event


def value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


async def scrape(app) -> httpx.Response:  # type: ignore[no-untyped-def]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.get("/metrics")


async def test_metrics_are_served_in_the_prometheus_format(client: AsyncClient) -> None:
    resp = await client.get("/metrics")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    for name in (
        "nexusai_http_requests_total",
        "nexusai_rag_stage_duration_seconds",
        "nexusai_provider_tokens_total",
        "nexusai_ingestion_jobs",
    ):
        assert f"# TYPE {name}" in resp.text


async def test_with_a_token_set_a_scrape_without_it_is_a_404(
    settings: Settings, engine: AsyncEngine
) -> None:
    app = create_app(
        settings.model_copy(update={"metrics_token": "scrape-secret"}),
        engine=engine,
        readiness_checks={},
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        missing = await c.get("/metrics")
        wrong = await c.get("/metrics", headers={"Authorization": "Bearer nope"})
        right = await c.get("/metrics", headers={"Authorization": "Bearer scrape-secret"})

    assert (missing.status_code, wrong.status_code, right.status_code) == (404, 404, 200)


async def test_requests_are_counted_by_route_template_not_raw_path(client: AsyncClient) -> None:
    route = "/api/v1/conversations/{conversation_id}"
    before = value("nexusai_http_requests_total", method="GET", route=route, status_class="4xx")

    await client.get("/api/v1/conversations/00000000-0000-0000-0000-000000000001")

    after = value("nexusai_http_requests_total", method="GET", route=route, status_class="4xx")
    assert after == before + 1  # 401 without a token: errors are visible by class


async def test_an_answer_is_timed_by_stage_and_counted_with_its_provider_tokens(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    stage = {"stage": "generate"}
    tokens = {"provider": "gemini", "model": "gemini-3.5-flash-lite", "direction": "input"}
    before = (
        value("nexusai_rag_stage_duration_seconds_count", **stage),
        value("nexusai_answers_total", outcome="answered"),
        value("nexusai_provider_tokens_total", **tokens),
    )

    await chat(client, session, make_app, "metrics-answer")

    after = (
        value("nexusai_rag_stage_duration_seconds_count", **stage),
        value("nexusai_answers_total", outcome="answered"),
        value("nexusai_provider_tokens_total", **tokens),
    )
    assert (after[0] - before[0], after[1] - before[1], after[2] - before[2]) == (1, 1, 1200)


async def test_an_abstention_is_counted_with_its_reason(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, employee, _ = await org_with_employee(client, session, "metrics-abstain")
    before = value("nexusai_answers_total", outcome="no_evidence")

    await ask(make_app(AnswerService(retriever=FakeStore(), llm=FakeLLM([]))), employee.token)

    assert value("nexusai_answers_total", outcome="no_evidence") == before + 1


async def test_a_finished_agent_run_is_counted_and_timed(
    settings: Settings, engine: AsyncEngine, client: AsyncClient
) -> None:
    app = create_app(settings, engine=engine, readiness_checks={})
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    model = lambda system, user: json.dumps({"intent": "chit_chat", "confidence": 0.9})  # noqa: E731
    graph = build_agent_graph(make_deps(factory, model), checkpointer=InMemorySaver())
    app.state.agent_runs = AgentRunService(graph, factory)
    admin = await Api(client).register("metricsrun", "admin@metricsrun.example.com")
    before = (
        value("nexusai_agent_runs_finished_total", status="completed"),
        value("nexusai_agent_run_duration_seconds_count", outcome="completed"),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as http:
        resp = await http.post("/api/v1/agent/runs", headers=admin.headers, json={"message": "hi"})
    assert resp.status_code == 201, resp.text

    after = (
        value("nexusai_agent_runs_finished_total", status="completed"),
        value("nexusai_agent_run_duration_seconds_count", outcome="completed"),
    )
    assert (after[0] - before[0], after[1] - before[1]) == (1, 1)


async def test_security_events_are_counted_by_type_and_severity(
    settings: Settings, engine: AsyncEngine
) -> None:
    app = create_app(settings, engine=engine, readiness_checks={})
    labels = {"event_type": "input_refused", "severity": "high"}
    before = value("nexusai_security_events_total", **labels)

    await record_security_event(
        app.state.session_factory,
        event_type=SecurityEventType.INPUT_REFUSED,
        severity=Severity.HIGH,
        source="test",
        org_id=None,
        user_id=None,
    )

    assert value("nexusai_security_events_total", **labels) == before + 1


class _Broker:
    async def llen(self, name: str) -> int:
        assert name == "celery"
        return 7


async def test_worker_gauges_come_from_the_broker_and_the_job_table(
    settings: Settings, engine: AsyncEngine
) -> None:
    app = create_app(settings, engine=engine, readiness_checks={})

    await read_worker_gauges(app.state.session_factory, _Broker())  # type: ignore[arg-type]

    assert value("nexusai_celery_queue_depth") == 7
    assert value("nexusai_ingestion_jobs", status="FAILED") == 0
    assert value("nexusai_worker_gauges_refreshed_timestamp_seconds") > 0
    assert "nexusai_celery_queue_depth 7.0" in (await scrape(app)).text


def test_an_unreadable_queue_is_reported_as_unknown_not_as_its_last_value() -> None:
    set_worker_gauges(queue_depth=7, jobs_by_status={}, failed_recent=0)
    set_worker_gauges(queue_depth=None, jobs_by_status={}, failed_recent=0)

    assert math.isnan(value("nexusai_celery_queue_depth"))
