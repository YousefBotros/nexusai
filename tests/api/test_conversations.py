"""Conversations and history-aware answers through the real HTTP stack and database."""

from __future__ import annotations

import json
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.api.test_answers import add_document, org_with_employee
from tests.conftest import Api
from tests.integration.test_answer_service import BrokenStore, FakeStore, answer_json

from nexusai.api.app import create_app
from nexusai.core.config import Settings
from nexusai.db.models.conversation import Conversation, Message
from nexusai.llm.fake import FakeLLM
from nexusai.rag.rewrite import QueryRewriter, Turn
from nexusai.rag.scope import RetrievalScope
from nexusai.services.answers import AnswerService


@pytest.fixture
def make_app(settings: Settings, engine: AsyncEngine):  # type: ignore[no-untyped-def]
    def build(svc: AnswerService | None = None):  # type: ignore[no-untyped-def]
        app = create_app(settings, engine=engine, readiness_checks={})
        app.state.answer_service = svc
        return app

    return build


REWRITE = json.dumps({"standalone_question": "What is the hotel limit in Cairo?"})


class RecordingStore(FakeStore):
    def __init__(self) -> None:
        super().__init__()
        self.queries: list[str] = []

    def search(self, query: str, scope: RetrievalScope, *, top_k: int):  # type: ignore[no-untyped-def]
        self.queries.append(query)
        return super().search(query, scope, top_k=top_k)


def service(store: FakeStore, llm: FakeLLM) -> AnswerService:
    return AnswerService(retriever=store, llm=llm, rewriter=QueryRewriter(llm))


async def call(app, method: str, path: str, token: str, body=None):  # type: ignore[no-untyped-def]
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.request(
            method, path, json=body, headers={"Authorization": f"Bearer {token}"}
        )


async def counts(session: AsyncSession) -> tuple[int, int]:
    await session.rollback()  # end any open snapshot so other sessions' commits are visible
    convs = (await session.execute(select(func.count()).select_from(Conversation))).scalar_one()
    msgs = (await session.execute(select(func.count()).select_from(Message))).scalar_one()
    return convs, msgs


async def seeded(client, session, make_app, slug, llm_script):  # type: ignore[no-untyped-def]
    admin, employee, dept = await org_with_employee(client, session, slug)
    doc_id = await add_document(session, admin.org_id, dept, f"POL-{slug}")
    store = RecordingStore()
    chunk = store.add(admin.org_id, doc_id, "The hotel limit is 5000 EGP per night.")
    llm = FakeLLM(llm_script(chunk))
    return admin, employee, store, llm, make_app(service(store, llm)), chunk


async def test_a_first_question_creates_a_conversation_with_two_messages(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, store, llm, app, chunk = await seeded(
        client,
        session,
        make_app,
        "cv-first",
        lambda c: [answer_json(("The hotel limit is 5000 EGP per night.", [c]))],
    )
    resp = await call(app, "POST", "/api/v1/answers", emp.token, {"question": "Hotel limit?"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rewritten_query"] is None
    assert len(llm.calls) == 1  # no rewrite call without history
    detail = await call(app, "GET", f"/api/v1/conversations/{body['conversation_id']}", emp.token)
    data = detail.json()
    assert data["title"] == "Hotel limit?"
    assert [m["role"] for m in data["messages"]] == ["user", "assistant"]
    assert data["messages"][0]["content"] == "Hotel limit?"
    assert data["messages"][1]["content"] == "The hotel limit is 5000 EGP per night."
    assert data["messages"][1]["citations"][0]["chunk_id"] == chunk
    assert await counts(session) == (1, 2)


async def test_a_follow_up_is_rewritten_and_retrieval_uses_the_rewritten_query(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, store, llm, app, chunk = await seeded(
        client,
        session,
        make_app,
        "cv-follow",
        lambda c: [
            answer_json(("The hotel limit is 5000 EGP per night.", [c])),
            REWRITE,
            answer_json(("The hotel limit is 5000 EGP per night.", [c])),
        ],
    )
    first = await call(app, "POST", "/api/v1/answers", emp.token, {"question": "Hotel limit?"})
    cid = first.json()["conversation_id"]
    second = await call(
        app,
        "POST",
        "/api/v1/answers",
        emp.token,
        {"question": "And in Cairo?", "conversation_id": cid},
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["conversation_id"] == cid
    assert body["rewritten_query"] == "What is the hotel limit in Cairo?"
    assert store.queries == ["Hotel limit?", "What is the hotel limit in Cairo?"]
    assert "What is the hotel limit in Cairo?" in llm.calls[2][1]
    assert await counts(session) == (1, 4)


async def test_a_failed_rewrite_falls_back_to_the_original_question(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, store, llm, app, _ = await seeded(
        client,
        session,
        make_app,
        "cv-fallback",
        lambda c: [
            answer_json(("The hotel limit is 5000 EGP per night.", [c])),
            "not json",
            answer_json(("The hotel limit is 5000 EGP per night.", [c])),
        ],
    )
    first = await call(app, "POST", "/api/v1/answers", emp.token, {"question": "Hotel limit?"})
    second = await call(
        app,
        "POST",
        "/api/v1/answers",
        emp.token,
        {"question": "And in Cairo?", "conversation_id": first.json()["conversation_id"]},
    )
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "answered"
    assert second.json()["rewritten_query"] is None
    assert store.queries[-1] == "And in Cairo?"


async def test_an_abstained_answer_is_stored_with_its_reason(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, _, _, app, _ = await seeded(
        client,
        session,
        make_app,
        "cv-abstain",
        lambda c: [answer_json(insufficient=True)],
    )
    resp = await call(app, "POST", "/api/v1/answers", emp.token, {"question": "Unknown?"})
    assert resp.json()["reason"] == "insufficient_evidence"
    detail = await call(
        app, "GET", f"/api/v1/conversations/{resp.json()['conversation_id']}", emp.token
    )
    assistant = detail.json()["messages"][1]
    assert assistant["content"] == "[abstained: insufficient_evidence]"
    assert assistant["citations"] == []


async def test_an_unavailable_pipeline_stores_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, emp, dept = await org_with_employee(client, session, "cv-broken")
    await add_document(session, admin.org_id, dept, "POL-BROKEN")
    app = make_app(service(BrokenStore(), FakeLLM([])))
    resp = await call(app, "POST", "/api/v1/answers", emp.token, {"question": "Hotel limit?"})
    assert resp.status_code == 503
    assert await counts(session) == (0, 0)


async def test_an_unavailable_follow_up_stores_no_new_messages(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    from nexusai.llm.base import LLMUnavailable

    _, emp, _, _, app, _ = await seeded(
        client,
        session,
        make_app,
        "cv-follow-down",
        lambda c: [
            answer_json(("The hotel limit is 5000 EGP per night.", [c])),
            REWRITE,
            LLMUnavailable("down"),
        ],
    )
    first = await call(app, "POST", "/api/v1/answers", emp.token, {"question": "Hotel limit?"})
    # Retrieval goes down: with no evidence to show, the follow-up is a 503 (a model outage
    # alone now returns passages, P9-02).
    app.state.answer_service._retriever = BrokenStore()
    resp = await call(
        app,
        "POST",
        "/api/v1/answers",
        emp.token,
        {"question": "And in Cairo?", "conversation_id": first.json()["conversation_id"]},
    )
    assert resp.status_code == 503
    assert await counts(session) == (1, 2)


async def test_other_orgs_and_other_users_get_404_and_nothing_is_written(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, emp, store, llm, app, _ = await seeded(
        client,
        session,
        make_app,
        "cv-iso",
        lambda c: [answer_json(("The hotel limit is 5000 EGP per night.", [c]))],
    )
    first = await call(app, "POST", "/api/v1/answers", emp.token, {"question": "Hotel limit?"})
    cid = first.json()["conversation_id"]
    api = Api(client)
    teammate = await api.add_user(admin, "mate@cv-iso.example.com", ["employee"])
    _, outsider, _ = await org_with_employee(client, session, "cv-iso-other")
    before = await counts(session)
    calls_before = len(llm.calls)

    for intruder in (teammate, outsider):
        got = await call(app, "GET", f"/api/v1/conversations/{cid}", intruder.token)
        assert got.status_code == 404
        posted = await call(
            app,
            "POST",
            "/api/v1/answers",
            intruder.token,
            {"question": "Hotel limit?", "conversation_id": cid},
        )
        assert posted.status_code == 404
        listed = await call(app, "GET", "/api/v1/conversations", intruder.token)
        assert cid not in [i["id"] for i in listed.json()["items"]]

    assert await counts(session) == before
    assert len(llm.calls) == calls_before
    owner_list = await call(app, "GET", "/api/v1/conversations", emp.token)
    assert [i["id"] for i in owner_list.json()["items"]] == [cid]


async def test_an_unknown_conversation_id_is_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, _ = await org_with_employee(client, session, "cv-unknown")
    app = make_app(service(FakeStore(), FakeLLM([])))
    missing = str(uuid.uuid4())
    assert (
        await call(app, "GET", f"/api/v1/conversations/{missing}", emp.token)
    ).status_code == 404
    posted = await call(
        app, "POST", "/api/v1/answers", emp.token, {"question": "Hi", "conversation_id": missing}
    )
    assert posted.status_code == 404
    assert await counts(session) == (0, 0)


async def test_conversations_require_authentication(make_app) -> None:  # type: ignore[no-untyped-def]
    app = make_app(None)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        assert (await c.get("/api/v1/conversations")).status_code == 401


async def test_a_caller_who_can_read_nothing_never_triggers_a_rewrite(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession
) -> None:
    _, employee, _ = await org_with_employee(client, session, "cv-empty-scope")
    llm = FakeLLM([REWRITE])
    history = [Turn(role="user", content="Hotel limit?"), Turn(role="assistant", content="5000.")]
    result = await service(FakeStore(), llm).answer(
        session,
        org_id=employee.org_id,
        user_id=employee.user_id,
        question="And in Cairo?",
        history=history,
    )
    assert result.status == "abstained" and result.reason == "no_evidence"
    assert llm.calls == []
