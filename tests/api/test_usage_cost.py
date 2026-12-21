"""P8-02: a chat request's provider calls are stored with their cost and reported to org admins.

The model is the real Gemini client over a mock transport, so tokens flow through the same code
as in production. No provider is contacted.
"""

from __future__ import annotations

from decimal import Decimal

import httpx
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.api.test_answers import add_document, ask, org_with_employee
from tests.api.test_answers import make_app as make_app  # noqa: F401  (fixture)
from tests.api.test_log_context import Lines
from tests.api.test_log_context import lines as lines  # noqa: F401  (fixture)
from tests.integration.test_answer_service import FakeStore, answer_json

from nexusai.db.models.usage import LlmUsage
from nexusai.llm.gemini import GeminiClient
from nexusai.observability.prices import CURRENT_PRICE_VERSION, cost_usd
from nexusai.services.answers import AnswerService

MODEL = "gemini-3.5-flash-lite"


def gemini_answering(text: str) -> GeminiClient:
    body = {
        "candidates": [{"content": {"parts": [{"text": text}]}}],
        "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 80},
    }
    return GeminiClient(
        api_key="k",
        model=MODEL,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)),
    )


async def chat(client: AsyncClient, session: AsyncSession, make_app, slug: str):  # type: ignore[no-untyped-def]
    admin, employee, dept = await org_with_employee(client, session, slug)
    doc_id = await add_document(session, admin.org_id, dept, "TRAVEL-POL-7")
    store = FakeStore()
    chunk = store.add(admin.org_id, doc_id, "The hotel limit is 5000 EGP per night.", page=3)
    llm = gemini_answering(answer_json(("The hotel limit is 5000 EGP per night.", [chunk])))
    resp = await ask(make_app(AnswerService(retriever=store, llm=llm)), employee.token)
    assert resp.status_code == 200, resp.text
    return admin, employee, resp


async def test_a_chat_request_stores_its_model_call_with_ids_and_cost(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, employee, resp = await chat(client, session, make_app, "cost-row")

    [row] = (await session.scalars(select(LlmUsage))).all()
    assert (row.org_id, row.user_id) == (employee.org_id, employee.user_id)
    assert str(row.conversation_id) == resp.json()["conversation_id"]
    assert row.request_id == resp.headers["X-Request-ID"]
    assert (row.provider, row.model, row.operation) == ("gemini", MODEL, "generate")
    assert (row.input_tokens, row.output_tokens) == (1200, 80)
    assert row.cost_usd == cost_usd("gemini", MODEL, 1200, 80)
    assert row.price_version == CURRENT_PRICE_VERSION


async def test_the_request_log_line_carries_the_same_cost(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, lines: Lines
) -> None:
    _, _, resp = await chat(client, session, make_app, "cost-line")

    line = next(x for x in lines.lines if x.get("path") == "/api/v1/answers")
    assert line["request_id"] == resp.headers["X-Request-ID"]
    assert (line["provider_calls"], line["input_tokens"], line["output_tokens"]) == (1, 1200, 80)
    assert Decimal(line["cost_usd"]) == cost_usd("gemini", MODEL, 1200, 80)


async def test_an_org_admin_reads_the_cost_of_their_organization_only(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, _, _ = await chat(client, session, make_app, "cost-a")
    other_admin, _, _ = await org_with_employee(client, session, "cost-b")

    mine = (await client.get("/api/v1/usage/cost", headers=admin.headers)).json()
    theirs = (await client.get("/api/v1/usage/cost", headers=other_admin.headers)).json()

    expected = cost_usd("gemini", MODEL, 1200, 80)
    assert (mine["calls"], Decimal(mine["total_cost_usd"])) == (1, expected)
    assert mine["by_model"][0]["input_tokens"] == 1200
    assert len(mine["by_day"]) == 1
    assert (theirs["calls"], theirs["by_model"]) == (0, [])


async def test_an_employee_cannot_read_cost(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, employee, _ = await chat(client, session, make_app, "cost-emp")

    resp = await client.get("/api/v1/usage/cost", headers=employee.headers)

    assert resp.status_code == 403


async def test_a_reversed_range_is_rejected(client: AsyncClient, session: AsyncSession) -> None:
    admin, _, _ = await org_with_employee(client, session, "cost-range")

    resp = await client.get(
        "/api/v1/usage/cost",
        params={"since": "2026-12-20T00:00:00Z", "until": "2026-12-01T00:00:00Z"},
        headers=admin.headers,
    )

    assert resp.status_code == 400
