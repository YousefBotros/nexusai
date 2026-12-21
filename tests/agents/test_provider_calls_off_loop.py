"""Provider clients are synchronous HTTP. Every call to them must run in a worker thread, never
on the event loop, or one slow model call stalls every request on the process (found by the
P7-07 load test: 1.7 req/s and 24 s median answers with an 800 ms model)."""

from __future__ import annotations

import asyncio
import json
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import build_agent_graph
from nexusai.llm.fake import FakeLLM
from nexusai.rag.dense import RetrievedChunk
from nexusai.rag.scope import RetrievalScope
from nexusai.services.answers import AnswerService
from tests.agents.fakes import Member, make_deps, seed_member, seed_org
from tests.agents.test_graph import start
from tests.evaluation.test_answer_eval import HOTEL_ITEM, World
from tests.evaluation.test_answer_eval import world as world  # noqa: F401  (fixture)
from tests.integration.test_answer_service import answer_json


def on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


async def test_the_answer_pipeline_calls_the_model_and_retriever_off_the_loop(
    world: World,
) -> None:
    seen: list[bool] = []

    class Store:
        def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]:
            seen.append(on_event_loop())
            return world.store.search(query, scope, top_k=top_k)

    def model(system: str, user: str) -> str:
        seen.append(on_event_loop())
        return answer_json(("The domestic hotel limit is $260 per night.", [world.hotel_chunk]))

    answers = AnswerService(retriever=Store(), llm=FakeLLM(model), top_k=3)
    asker = await _asker(world)

    async with world.sessions() as session:
        result = await answers.answer(
            session, org_id=world.org_id, user_id=asker, question=HOTEL_ITEM.question
        )

    assert result.status == "answered"
    assert seen == [False, False]


async def test_the_agent_classifies_and_plans_off_the_loop(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    member: Member = await seed_member(
        session_factory, await seed_org(session_factory, "acmebank"), email="a@acme.example.com"
    )
    seen: list[bool] = []

    def model(system: str, user: str) -> str:
        seen.append(on_event_loop())
        if "You classify one message" in system:
            return json.dumps({"intent": "workflow_request", "confidence": 0.95})
        step = {"id": "me", "tool": "get_employee_profile", "args": {}, "depends_on": []}
        return json.dumps({"steps": [step]})

    graph = build_agent_graph(make_deps(session_factory, model))
    out = await graph.ainvoke(start(member, "Look up my profile"))

    assert out["status"] == "completed"
    assert seen == [False, False]


async def _asker(world: World) -> uuid.UUID:
    from nexusai.evaluation.answer_eval import ensure_askers

    async with world.sessions() as session:
        askers = await ensure_askers(session, ["AcmeBank"])
    return askers["AcmeBank"].user_id
