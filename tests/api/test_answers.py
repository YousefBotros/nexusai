"""POST /api/v1/answers: the RAG pipeline through the real HTTP stack, auth, and database.

The retriever and LLM are deterministic fakes (see tests/integration/test_answer_service.py).
Tokens, users, organizations, departments and document rows are real. No live provider is contacted.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.conftest import Api
from tests.integration.test_access_resolution import make_doc
from tests.integration.test_answer_service import BrokenStore, FakeStore, answer_json

from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.core.constants import AccessLevel
from nexusai.db.models.organization import Department
from nexusai.llm.fake import FakeLLM
from nexusai.services.answers import ABSTAIN_MESSAGE, AnswerService


@pytest.fixture
def make_app(settings: Settings, engine: AsyncEngine):  # type: ignore[no-untyped-def]
    def build(service: AnswerService | None = None, cfg: Settings | None = None):  # type: ignore[no-untyped-def]
        app = create_app(cfg or settings, engine=engine, readiness_checks={})
        app.state.answer_service = service
        return app

    return build


async def org_with_employee(client: AsyncClient, session: AsyncSession, slug: str):  # type: ignore[no-untyped-def]
    api = Api(client)
    admin = await api.register(slug, f"admin@{slug}.example.com")
    employee = await api.add_user(admin, f"emp@{slug}.example.com", ["employee"])
    dept = Department(org_id=admin.org_id, name="HR")
    session.add(dept)
    await session.flush()
    await session.commit()
    return admin, employee, dept


async def add_document(
    session: AsyncSession, org_id: uuid.UUID, dept: Department, ext: str
) -> uuid.UUID:
    doc = await make_doc(
        session, SimpleNamespace(id=org_id), dept, ext, access=AccessLevel.ALL_EMPLOYEES
    )
    await session.commit()
    return doc.id


async def ask(app, token: str | None, question: str = "What is the hotel limit?"):  # type: ignore[no-untyped-def]
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.post("/api/v1/answers", json={"question": question}, headers=headers)


async def test_the_route_requires_authentication(make_app) -> None:  # type: ignore[no-untyped-def]
    resp = await ask(make_app(FakeStore()), None)
    assert resp.status_code == 401


async def test_a_supported_question_returns_a_cited_answer_through_the_api(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, employee, dept = await org_with_employee(client, session, "api-ok")
    doc_id = await add_document(session, admin.org_id, dept, "TRAVEL-POL-7")
    store = FakeStore()
    chunk = store.add(admin.org_id, doc_id, "The hotel limit is 5000 EGP per night.", page=3)
    llm = FakeLLM([answer_json(("The hotel limit is 5000 EGP per night.", [chunk]))])
    app = make_app(AnswerService(retriever=store, llm=llm))

    resp = await ask(app, employee.token)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "answered"
    assert body["answer"] == "The hotel limit is 5000 EGP per night."
    assert body["citations"][0]["rendered"] == "[TRAVEL-POL-7, p.3]"
    assert body["citations"][0]["chunk_id"] == chunk
    assert body["message"] is None


async def test_an_unanswerable_question_abstains_through_the_api(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, employee, dept = await org_with_employee(client, session, "api-none")
    llm = FakeLLM([])
    resp = await ask(make_app(AnswerService(retriever=FakeStore(), llm=llm)), employee.token)
    assert resp.status_code == 200
    body = resp.json()
    conversation_id = body.pop("conversation_id")
    assert uuid.UUID(conversation_id)
    assert body == {
        "status": "abstained",
        "reason": "no_evidence",
        "answer": None,
        "message": ABSTAIN_MESSAGE,
        "claims": [],
        "citations": [],
        "passages": [],
        "rewritten_query": None,
    }
    assert llm.calls == []


async def test_another_organizations_documents_are_not_answered_through_the_api(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    owner, _, owner_dept = await org_with_employee(client, session, "api-owner")
    _, outsider, _ = await org_with_employee(client, session, "api-outsider")
    doc_id = await add_document(session, owner.org_id, owner_dept, "OWNER-SECRET")
    store = FakeStore()
    store.add(owner.org_id, doc_id, "Owner-only figure 42.")
    llm = FakeLLM([])
    resp = await ask(make_app(AnswerService(retriever=store, llm=llm)), outsider.token, "figure 42")
    assert resp.json()["status"] == "abstained" and resp.json()["reason"] == "no_evidence"
    # Same words as when nothing on the subject exists: the reply does not hint at the document.
    assert resp.json()["message"] == ABSTAIN_MESSAGE
    assert llm.calls == []


@pytest.mark.parametrize(
    "body", [{"question": ""}, {"question": "x" * 1001}, {"question": "ok", "org_id": "x"}]
)
async def test_invalid_requests_are_rejected_before_any_work(
    client: AsyncClient, session: AsyncSession, make_app, body
) -> None:  # type: ignore[no-untyped-def]
    _, employee, _ = await org_with_employee(client, session, f"api-val-{len(str(body))}")
    transport = ASGITransport(app=make_app(FakeStore()), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post(
            "/api/v1/answers", json=body, headers={"Authorization": f"Bearer {employee.token}"}
        )
    assert resp.status_code == 422


async def test_an_unconfigured_server_returns_503_without_revealing_configuration(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, settings: Settings
) -> None:
    _, employee, _ = await org_with_employee(client, session, "api-noconf")
    cfg = settings.model_copy(update={"jina_api_key": "", "gemini_api_key": ""})
    resp = await ask(make_app(None, cfg), employee.token)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert "api" not in resp.text.lower() or "key" not in resp.text.lower()


async def test_a_vector_store_outage_returns_a_generic_503(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, employee, dept = await org_with_employee(client, session, "api-vec")
    await add_document(session, admin.org_id, dept, "POL-V")
    resp = await ask(
        make_app(AnswerService(retriever=BrokenStore(), llm=FakeLLM([]))), employee.token
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert "vector store down" not in resp.text


async def test_a_model_outage_returns_the_passages_without_provider_detail(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    from nexusai.llm.base import LLMUnavailable

    admin, employee, dept = await org_with_employee(client, session, "api-llm")
    doc_id = await add_document(session, admin.org_id, dept, "POL-L")
    store = FakeStore()
    store.add(admin.org_id, doc_id, "Content.")
    resp = await ask(
        make_app(AnswerService(retriever=store, llm=FakeLLM([LLMUnavailable("upstream 500")]))),
        employee.token,
    )
    # P9-02: the evidence instead of a 503; still no provider detail in the response.
    assert resp.status_code == 200
    assert resp.json()["status"] == "passages"
    assert "upstream 500" not in resp.text


async def test_the_route_is_published_in_the_openapi_schema(make_app) -> None:  # type: ignore[no-untyped-def]
    schema = make_app(FakeStore()).openapi()
    assert "/api/v1/answers" in schema["paths"]
    assert "post" in schema["paths"]["/api/v1/answers"]


async def test_a_connectivity_failure_in_the_index_check_returns_503_not_500(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, employee, dept = await org_with_employee(client, session, "api-conn")
    await add_document(
        session, admin.org_id, dept, "POL-INDEX"
    )  # a readable document, so the index is needed

    def unreachable() -> None:
        raise ConnectionError("qdrant unreachable at 10.0.0.9")

    service = AnswerService(retriever=FakeStore(), llm=FakeLLM([]), collection_check=unreachable)
    resp = await ask(make_app(service), employee.token)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert "10.0.0.9" not in resp.text and "unreachable" not in resp.text


async def test_a_configuration_error_in_the_index_check_returns_503(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    from nexusai.rag.hybrid import CollectionConfigError

    admin, employee, dept = await org_with_employee(client, session, "api-cfg")
    await add_document(
        session, admin.org_id, dept, "POL-INDEX"
    )  # a readable document, so the index is needed

    def misconfigured() -> None:
        raise CollectionConfigError("nexusai_documents_v2 does not exist")

    service = AnswerService(retriever=FakeStore(), llm=FakeLLM([]), collection_check=misconfigured)
    resp = await ask(make_app(service), employee.token)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "service_unavailable"
