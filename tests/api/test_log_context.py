"""P8-01: one chat request or agent run can be followed through the logs by its ids."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.agents.fakes import make_deps
from tests.api.test_answers import add_document, ask, org_with_employee
from tests.api.test_answers import make_app as make_app  # noqa: F401  (fixture)
from tests.conftest import Api
from tests.integration.test_answer_service import FakeStore, answer_json

from nexusai.agents.graph import build_agent_graph
from nexusai.api.app import create_app
from nexusai.api.deps import PrincipalDep
from nexusai.core.config import Settings
from nexusai.core.logging import JsonFormatter
from nexusai.llm.fake import FakeLLM
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.answers import AnswerService


class Lines(logging.Handler):
    """Formats each record when it is emitted, while the request's context is still set
    (caplog formats later, after the middleware has cleared it)."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.setFormatter(JsonFormatter())
        self.lines: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


@pytest.fixture
def lines() -> Iterator[Lines]:
    handler = Lines()
    loggers = [
        logging.getLogger(name) for name in ("nexusai.request", "nexusai.errors", "tests.trace")
    ]
    saved = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(handler)
        lg.setLevel(logging.INFO)
    try:
        yield handler
    finally:
        for lg, level in zip(loggers, saved, strict=True):
            lg.removeHandler(handler)
            lg.setLevel(level)


async def test_a_chat_request_line_carries_its_org_user_and_conversation(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, lines: Lines
) -> None:
    admin, employee, dept = await org_with_employee(client, session, "log-ctx")
    doc_id = await add_document(session, admin.org_id, dept, "TRAVEL-POL-7")
    store = FakeStore()
    chunk = store.add(admin.org_id, doc_id, "The hotel limit is 5000 EGP per night.", page=3)
    llm = FakeLLM([answer_json(("The hotel limit is 5000 EGP per night.", [chunk]))])

    resp = await ask(make_app(AnswerService(retriever=store, llm=llm)), employee.token)

    line = next(x for x in lines.lines if x.get("path") == "/api/v1/answers")
    assert line["request_id"] == resp.headers["X-Request-ID"]
    assert line["org_id"] == str(employee.org_id)
    assert line["user_id"] == str(employee.user_id)
    assert line["conversation_id"] == resp.json()["conversation_id"]


async def test_requests_do_not_inherit_each_others_ids(  # type: ignore[no-untyped-def]
    client: AsyncClient, lines: Lines
) -> None:
    await client.get("/health/live")

    line = next(x for x in lines.lines if x.get("path") == "/health/live")
    assert [line[k] for k in ("org_id", "user_id", "conversation_id", "run_id")] == [None] * 4


async def test_lines_written_during_an_agent_run_carry_its_run_id(
    settings: Settings, engine: AsyncEngine, client: AsyncClient, lines: Lines
) -> None:
    def model(system: str, user: str) -> str:
        logging.getLogger("tests.trace").info("model called")  # runs in a worker thread
        return json.dumps({"intent": "chit_chat", "confidence": 0.9})

    app = create_app(settings, engine=engine, readiness_checks={})
    factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    graph = build_agent_graph(make_deps(factory, model), checkpointer=InMemorySaver())
    app.state.agent_runs = AgentRunService(graph, factory)
    admin = await Api(client).register("logrun", "admin@logrun.example.com")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        resp = await http.post("/api/v1/agent/runs", headers=admin.headers, json={"message": "hi"})
    assert resp.status_code == 201, resp.text

    traced = next(x for x in lines.lines if x["message"] == "model called")
    assert traced["run_id"] == resp.json()["id"]
    assert traced["org_id"] == str(admin.org_id)
    assert traced["user_id"] == str(admin.user_id)


async def test_the_unhandled_error_line_carries_its_requests_ids(
    settings: Settings, engine: AsyncEngine, client: AsyncClient, lines: Lines
) -> None:
    """Starlette logs unhandled errors outside the request middleware; the ids travel with the
    exception (P8-05 review)."""
    app = create_app(settings, engine=engine, readiness_checks={})
    admin = await Api(client).register("logboom", "admin@logboom.example.com")

    @app.get("/api/v1/boom")
    async def boom(principal: PrincipalDep) -> None:
        raise RuntimeError("programming error")

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as http:
        resp = await http.get("/api/v1/boom", headers=admin.headers)
    assert resp.status_code == 500

    line = next(x for x in lines.lines if x["message"] == "unhandled exception")
    assert line["request_id"] == resp.headers["X-Request-ID"]
    assert (line["org_id"], line["user_id"]) == (str(admin.org_id), str(admin.user_id))
