"""Past the daily Gemini cap the provider is not called at all; the user gets the relevant
passages, as for any model outage (P9-02). The model is the real Gemini client over a mock
transport."""

from __future__ import annotations

import httpx
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from tests.api.test_answers import add_document, ask, org_with_employee
from tests.api.test_answers import make_app as make_app  # noqa: F401  (fixture)
from tests.integration.test_answer_service import FakeStore, answer_json

from nexusai.core.config import Settings
from nexusai.llm.gemini import GeminiClient
from nexusai.services.answers import AnswerService


async def test_questions_past_the_daily_cap_do_not_reach_the_provider(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, settings: Settings
) -> None:
    admin, employee, dept = await org_with_employee(client, session, "budget")
    doc_id = await add_document(session, admin.org_id, dept, "TRAVEL-POL-7")
    store = FakeStore()
    chunk = store.add(admin.org_id, doc_id, "The hotel limit is 5000 EGP per night.", page=3)
    body = {
        "candidates": [{"content": {"parts": [{"text": answer_json(("Limit 5000.", [chunk]))}]}}],
        "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 80},
    }
    calls: list[httpx.Request] = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=body)

    llm = GeminiClient(api_key="k", model="m", transport=httpx.MockTransport(provider))
    app = make_app(
        AnswerService(retriever=store, llm=llm),
        settings.model_copy(update={"gemini_daily_token_cap": 1000}),
    )

    first = await ask(app, employee.token)
    second = await ask(app, employee.token)

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["status"] == "passages"
    assert len(calls) == 1
