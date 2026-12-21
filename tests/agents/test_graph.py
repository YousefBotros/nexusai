import json
from typing import Any, cast

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import (
    ABSTAIN_REPLY,
    CHIT_CHAT_REPLY,
    CLARIFY_REPLY,
    FAILURE_REPLY,
    LOST_ACCESS_REPLY,
    MAX_REPLY_CHARS,
    REFUSAL_REPLY,
    AgentDeps,
    build_agent_graph,
    validate_output,
)
from nexusai.agents.intent import IntentClassifier
from nexusai.agents.state import AgentState
from nexusai.agents.tools.builtin import build_tool_registry
from nexusai.db.models.audit import AuditLog
from nexusai.db.models.user import User
from nexusai.llm.base import LLMTimeout
from nexusai.llm.fake import FakeLLM
from nexusai.services.answers import AnswerResult, AnswerService, AnswerUnavailableError
from tests.agents.fakes import ANSWERED, FakeAnswerService, Member, seed_member, seed_org


def intent(name: str, confidence: float = 0.9) -> str:
    return json.dumps({"intent": name, "confidence": confidence})


@pytest.fixture
async def member(session_factory: async_sessionmaker[AsyncSession]) -> Member:
    org_id = await seed_org(session_factory, "acmebank")
    return await seed_member(session_factory, org_id, email="ada@acmebank.example.com")


def start(member: Member, message: str) -> AgentState:
    return {
        "org_id": str(member.org_id),
        "user_id": str(member.user_id),
        "request_id": "req-1",
        "message": message,
    }


async def run(
    factory: async_sessionmaker[AsyncSession],
    member: Member,
    llm_script: list[str | BaseException],
    *,
    answers: FakeAnswerService | None = None,
    message: str = "What is the hotel limit?",
) -> dict[str, Any]:
    service = answers or FakeAnswerService(ANSWERED)
    deps = AgentDeps(
        registry=build_tool_registry(answer_service=cast(AnswerService, service)),
        classifier=IntentClassifier(FakeLLM(llm_script)),
        session_factory=factory,
    )
    return cast(dict[str, Any], await build_agent_graph(deps).ainvoke(start(member, message)))


async def test_a_knowledge_question_returns_the_verified_answer_with_its_citations(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    out = await run(session_factory, member, [intent("knowledge_question")])

    assert out["status"] == "completed"
    assert out["reply"] == ANSWERED.answer
    assert [c["rendered"] for c in out["citations"]] == ["[Expense Reimbursement Policy, p.2]"]


async def test_the_answer_is_asked_as_the_server_set_user_and_audited(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    answers = FakeAnswerService(ANSWERED)

    await run(session_factory, member, [intent("knowledge_question")], answers=answers)

    assert answers.calls[0]["org_id"] == member.org_id
    assert answers.calls[0]["user_id"] == member.user_id
    async with session_factory() as s:
        (row,) = (await s.scalars(select(AuditLog))).all()
    assert (row.resource_id, row.actor_user_id) == ("search_knowledge_base", member.user_id)


async def test_an_abstention_becomes_the_fixed_not_found_reply(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    abstained = FakeAnswerService(AnswerResult(status="abstained", reason="x", answer=None))

    out = await run(session_factory, member, [intent("knowledge_question")], answers=abstained)

    assert (out["status"], out["reply"], out["citations"]) == ("abstained", ABSTAIN_REPLY, [])


async def test_an_unreachable_answer_pipeline_fails_gracefully(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    broken = FakeAnswerService(AnswerUnavailableError("down"))

    out = await run(session_factory, member, [intent("knowledge_question")], answers=broken)

    assert (out["status"], out["reply"]) == ("failed", FAILURE_REPLY)


@pytest.mark.parametrize(
    ("name", "status", "reply"),
    [
        ("chit_chat", "completed", CHIT_CHAT_REPLY),
        ("out_of_scope", "refused", REFUSAL_REPLY),
    ],
)
async def test_fixed_routes_reply_without_calling_any_tool(
    session_factory: async_sessionmaker[AsyncSession],
    member: Member,
    name: str,
    status: str,
    reply: str,
) -> None:
    answers = FakeAnswerService(ANSWERED)

    out = await run(session_factory, member, [intent(name)], answers=answers)

    assert (out["status"], out["reply"]) == (status, reply)
    assert answers.calls == []


@pytest.mark.parametrize(
    "model_output",
    [
        "not json",
        json.dumps({"intent": "transfer_money", "confidence": 0.99}),
        json.dumps({"intent": "knowledge_question", "confidence": 0.99, "route": "workflow"}),
        intent("knowledge_question", confidence=0.3),
        LLMTimeout("slow"),
    ],
    ids=["malformed", "unknown-intent", "extra-field", "low-confidence", "model-error"],
)
async def test_an_unusable_classification_asks_for_clarification(
    session_factory: async_sessionmaker[AsyncSession],
    member: Member,
    model_output: str | BaseException,
) -> None:
    answers = FakeAnswerService(ANSWERED)

    out = await run(session_factory, member, [model_output], answers=answers)

    assert (out["status"], out["reply"]) == ("clarification_needed", CLARIFY_REPLY)
    assert answers.calls == []


async def test_a_user_deactivated_mid_run_gets_no_answer(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    async with session_factory() as s:
        await s.execute(update(User).where(User.id == member.user_id).values(is_active=False))
        await s.commit()
    answers = FakeAnswerService(ANSWERED)

    out = await run(session_factory, member, [intent("knowledge_question")], answers=answers)

    assert (out["status"], out["reply"]) == ("failed", LOST_ACCESS_REPLY)
    assert answers.calls == []


async def test_every_node_on_the_path_is_counted(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    out = await run(session_factory, member, [intent("chit_chat")])

    # guard_input, classify_intent, chit_chat, validate_output
    assert out["steps_taken"] == 4


@pytest.mark.parametrize(
    "state",
    [
        {"reply": "", "status": "completed"},
        {"reply": "fine", "status": "made_up"},
        {"status": "completed"},
    ],
    ids=["empty-reply", "unknown-status", "missing-reply"],
)
async def test_a_malformed_final_state_becomes_the_failure_reply(state: dict[str, Any]) -> None:
    update_ = await validate_output(cast(AgentState, state))

    assert update_ == {"reply": FAILURE_REPLY, "status": "failed", "citations": []}


async def test_an_overlong_reply_is_truncated() -> None:
    update_ = await validate_output({"reply": "x" * (MAX_REPLY_CHARS + 5), "status": "completed"})

    assert update_ == {"reply": "x" * MAX_REPLY_CHARS}
