"""POST /api/v1/answers/stream: stage events, then one verified answer, over the real HTTP stack.

Raw model text is never streamed, so every test also checks that answer text only appears in the
final event. Fakes come from the existing answer tests; no provider is contacted.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from tests.api.test_answers import add_document, ask, org_with_employee
from tests.api.test_conversations import REWRITE, counts
from tests.integration.test_answer_hybrid import FakeReranker, three_chunks
from tests.integration.test_answer_service import BrokenStore, FakeStore, answer_json

from nexusai.api.app import create_app
from nexusai.api.v1.answers import AnswerRequest, _event_stream
from nexusai.core.config import Settings
from nexusai.core.exceptions import ServiceUnavailableError
from nexusai.llm.fake import FakeLLM
from nexusai.rag.rewrite import QueryRewriter, Turn
from nexusai.services.answers import STAGES, AnswerService, Stage

TEXT = "The hotel limit is 5000 EGP per night."


@pytest.fixture
def make_app(settings: Settings, engine: AsyncEngine):  # type: ignore[no-untyped-def]
    def build(service: AnswerService | None = None, cfg: Settings | None = None):  # type: ignore[no-untyped-def]
        app = create_app(cfg or settings, engine=engine, readiness_checks={})
        app.state.answer_service = service
        return app

    return build


def parse_sse(text: str) -> list[tuple[str, dict]]:  # type: ignore[type-arg]
    """Split an SSE body into (event, decoded data) pairs; every event ends with a blank line."""
    assert text == "" or text.endswith("\n\n"), "the stream must end on a blank line"
    events: list[tuple[str, dict]] = []  # type: ignore[type-arg]
    for block in text.split("\n\n")[:-1]:
        lines = block.split("\n")
        assert lines[0].startswith("event: ") and lines[1].startswith("data: ") and len(lines) == 2
        events.append((lines[0][len("event: ") :], json.loads(lines[1][len("data: ") :])))
    return events


async def stream(app, token: str | None, body: dict) -> Response:  # type: ignore[no-untyped-def]
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        AsyncClient(transport=transport, base_url="http://test") as c,
        c.stream("POST", "/api/v1/answers/stream", json=body, headers=headers) as resp,
    ):
        await resp.aread()
        return resp


async def seeded(client, session, make_app, slug, script):  # type: ignore[no-untyped-def]
    admin, employee, dept = await org_with_employee(client, session, slug)
    doc_id = await add_document(session, admin.org_id, dept, f"POL-{slug}")
    store = FakeStore()
    chunk = store.add(admin.org_id, doc_id, TEXT)
    llm = FakeLLM(script(chunk))
    app = make_app(AnswerService(retriever=store, llm=llm, rewriter=QueryRewriter(llm)))
    return admin, employee, app, chunk


async def test_a_question_streams_stages_then_exactly_one_answer_event(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, app, _ = await seeded(
        client, session, make_app, "st-ok", lambda c: [answer_json((TEXT, [c]))]
    )
    resp = await stream(app, emp.token, {"question": "Hotel limit?"})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"
    events = parse_sse(resp.text)
    assert [e for e, _ in events[:-1]] == ["stage"] * 3
    assert [d["stage"] for _, d in events[:-1]] == ["retrieve", "generate", "verify"]
    assert [e for e, _ in events].count("answer") == 1 and events[-1][0] == "answer"
    assert events[-1][1]["status"] == "answered"
    assert await counts(session) == (1, 2)


async def test_the_answer_event_equals_the_body_of_the_plain_answers_endpoint(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, streamed_app, chunk = await seeded(
        client, session, make_app, "st-same", lambda c: [answer_json((TEXT, [c]))]
    )
    events = parse_sse((await stream(streamed_app, emp.token, {"question": "Hotel limit?"})).text)
    final = dict(events[-1][1])

    # Same chunks, a fresh model script: /answers must produce the same body.
    plain_store = FakeStore()
    plain_store.rows = list(streamed_app.state.answer_service._retriever.rows)
    plain_llm = FakeLLM([answer_json((TEXT, [chunk]))])
    plain_app = make_app(AnswerService(retriever=plain_store, llm=plain_llm))
    plain = (await ask(plain_app, emp.token, "Hotel limit?")).json()

    assert final.pop("conversation_id") and plain.pop("conversation_id")
    assert final == plain


async def test_a_follow_up_in_a_conversation_starts_with_the_rewrite_stage(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, app, _ = await seeded(
        client,
        session,
        make_app,
        "st-follow",
        lambda c: [answer_json((TEXT, [c])), REWRITE, answer_json((TEXT, [c]))],
    )
    first = parse_sse((await stream(app, emp.token, {"question": "Hotel limit?"})).text)
    cid = first[-1][1]["conversation_id"]
    second = parse_sse(
        (await stream(app, emp.token, {"question": "And in Cairo?", "conversation_id": cid})).text
    )
    assert [d["stage"] for e, d in second if e == "stage"] == [
        "rewrite",
        "retrieve",
        "generate",
        "verify",
    ]
    assert second[-1][1]["conversation_id"] == cid
    assert second[-1][1]["rewritten_query"] == "What is the hotel limit in Cairo?"
    assert await counts(session) == (1, 4)


async def test_answer_text_appears_only_in_the_final_event(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    _, emp, app, _ = await seeded(
        client, session, make_app, "st-text", lambda c: [answer_json((TEXT, [c]))]
    )
    resp = await stream(app, emp.token, {"question": "Hotel limit?"})
    events = parse_sse(resp.text)
    for event, data in events[:-1]:
        assert event == "stage" and set(data) == {"stage"} and data["stage"] in STAGES
    assert TEXT not in resp.text.split("event: answer")[0]
    assert events[-1][1]["answer"] == TEXT


async def test_the_stream_route_requires_authentication(make_app) -> None:  # type: ignore[no-untyped-def]
    resp = await stream(
        make_app(AnswerService(retriever=FakeStore(), llm=FakeLLM([]))), None, {"question": "x"}
    )
    assert resp.status_code == 401
    assert "text/event-stream" not in resp.headers["content-type"]


@pytest.mark.parametrize(
    "body", [{"question": ""}, {"question": "x" * 1001}, {"question": "ok", "org_id": "x"}]
)
async def test_an_invalid_body_is_a_plain_422(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, body
) -> None:
    _, emp, _ = await org_with_employee(client, session, f"st-val-{len(str(body))}")
    app = make_app(AnswerService(retriever=FakeStore(), llm=FakeLLM([])))
    resp = await stream(app, emp.token, body)
    assert resp.status_code == 422
    assert "text/event-stream" not in resp.headers["content-type"]


async def test_another_users_conversation_is_a_plain_404_and_stores_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, emp, app, _ = await seeded(
        client, session, make_app, "st-404", lambda c: [answer_json((TEXT, [c]))] * 2
    )
    first = parse_sse((await stream(app, emp.token, {"question": "Hotel limit?"})).text)
    cid = first[-1][1]["conversation_id"]
    assert await counts(session) == (1, 2)

    resp = await stream(app, admin.token, {"question": "And now?", "conversation_id": cid})
    assert resp.status_code == 404
    assert "text/event-stream" not in resp.headers["content-type"]
    missing = await stream(
        app, emp.token, {"question": "And now?", "conversation_id": str(uuid.uuid4())}
    )
    assert missing.status_code == 404
    assert await counts(session) == (1, 2)


async def test_an_unconfigured_server_is_a_plain_503(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app, settings: Settings
) -> None:
    _, emp, _ = await org_with_employee(client, session, "st-noconf")
    cfg = settings.model_copy(update={"jina_api_key": "", "gemini_api_key": ""})
    resp = await stream(make_app(None, cfg), emp.token, {"question": "Hotel limit?"})
    assert resp.status_code == 503
    assert "text/event-stream" not in resp.headers["content-type"]


async def test_an_unavailable_pipeline_ends_with_an_error_event_and_stores_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    admin, emp, dept = await org_with_employee(client, session, "st-broken")
    await add_document(session, admin.org_id, dept, "POL-BROKEN")
    app = make_app(AnswerService(retriever=BrokenStore(), llm=FakeLLM([])))
    resp = await stream(app, emp.token, {"question": "Hotel limit?"})
    assert resp.status_code == 200
    events = parse_sse(resp.text)
    assert events[-1] == (
        "error",
        {"status": 503, "detail": ServiceUnavailableError.default_message},
    )
    assert "answer" not in [e for e, _ in events]
    assert "vector store down" not in resp.text
    assert await counts(session) == (0, 0)


async def test_an_unexpected_failure_is_a_generic_500_error_event(  # type: ignore[no-untyped-def]
    client: AsyncClient, session: AsyncSession, make_app
) -> None:
    class Exploding:
        async def answer(self, session, **_):  # type: ignore[no-untyped-def]
            raise RuntimeError("secret internal detail")

    _, emp, _ = await org_with_employee(client, session, "st-boom")
    app = make_app(Exploding())  # type: ignore[arg-type]
    resp = await stream(app, emp.token, {"question": "Hotel limit?"})
    assert resp.status_code == 200
    events = parse_sse(resp.text)
    assert events == [("error", {"status": 500, "detail": "An unexpected error occurred."})]
    assert "secret internal detail" not in resp.text
    assert await counts(session) == (0, 0)


async def test_a_client_disconnect_cancels_the_pipeline_and_leaves_no_task(  # type: ignore[no-untyped-def]
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    state = {"cancelled": False}

    class Hanging:
        async def answer(self, session, *, on_stage, **_):  # type: ignore[no-untyped-def]
            on_stage("retrieve")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise

    before = asyncio.all_tasks()
    gen: AsyncIterator[str] = _event_stream(
        session_factory,
        Hanging(),  # type: ignore[arg-type]
        org_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        body=AnswerRequest(question="Hotel limit?"),
    )
    first = await anext(gen)
    assert first.startswith("event: stage\n")
    await gen.aclose()  # type: ignore[attr-defined]
    assert state["cancelled"] is True
    assert asyncio.all_tasks() == before


# --- the on_stage hook itself -------------------------------------------------------------------


def recorder() -> tuple[list[Stage], object]:
    seen: list[Stage] = []
    return seen, seen.append


async def test_stages_without_reranker_or_rewriter(session: AsyncSession) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "hook-plain")
    seen, cb = recorder()
    service = AnswerService(retriever=store, llm=FakeLLM([answer_json((TEXT, [a]))]))
    await service.answer(
        session,
        org_id=org.id,
        user_id=user.id,
        question="q",
        on_stage=cb,  # type: ignore[arg-type]
    )
    assert seen == ["retrieve", "generate", "verify"]


async def test_stages_with_reranker_and_rewriter(session: AsyncSession) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "hook-full")
    seen, cb = recorder()
    llm = FakeLLM([REWRITE, answer_json((TEXT, [a]))])
    service = AnswerService(
        retriever=store,
        llm=llm,
        rewriter=QueryRewriter(llm),
        reranker=FakeReranker(),
        top_k=2,
        candidates=5,
    )
    await service.answer(
        session,
        org_id=org.id,
        user_id=user.id,
        question="And in Cairo?",
        history=[Turn(role="user", content="Hotel limit?")],
        on_stage=cb,  # type: ignore[arg-type]
    )
    assert seen == ["rewrite", "retrieve", "rerank", "generate", "verify"]


async def test_the_rewrite_stage_is_skipped_without_history(session: AsyncSession) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "hook-nohist")
    seen, cb = recorder()
    llm = FakeLLM([answer_json((TEXT, [a]))])
    service = AnswerService(retriever=store, llm=llm, rewriter=QueryRewriter(llm))
    await service.answer(
        session,
        org_id=org.id,
        user_id=user.id,
        question="q",
        on_stage=cb,  # type: ignore[arg-type]
    )
    assert seen == ["retrieve", "generate", "verify"]


async def test_abstaining_before_generation_reports_only_the_stages_that_ran(
    session: AsyncSession,
) -> None:
    org, user, _, _ = await three_chunks(session, "hook-abstain")
    seen, cb = recorder()
    service = AnswerService(retriever=FakeStore(), llm=FakeLLM([]), reranker=FakeReranker())
    result = await service.answer(
        session,
        org_id=org.id,
        user_id=user.id,
        question="q",
        on_stage=cb,  # type: ignore[arg-type]
    )
    assert result.status == "abstained"
    assert seen == ["retrieve"]  # nothing retrieved: no rerank, generate or verify


async def test_a_failing_callback_does_not_break_the_answer(session: AsyncSession) -> None:
    org, user, store, (a, _, _) = await three_chunks(session, "hook-raise")
    calls: list[str] = []

    def boom(stage: str) -> None:
        calls.append(stage)
        raise RuntimeError("observer bug")

    service = AnswerService(retriever=store, llm=FakeLLM([answer_json((TEXT, [a]))]))
    result = await service.answer(
        session, org_id=org.id, user_id=user.id, question="q", on_stage=boom
    )
    assert result.status == "answered" and result.answer == TEXT
    assert calls == ["retrieve", "generate", "verify"]  # it kept being called after failing
