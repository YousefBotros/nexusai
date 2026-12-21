import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import build_agent_graph
from nexusai.agents.memory import KEEP_TURNS, MAX_HISTORY_CHARS, ConversationMemory
from nexusai.core.exceptions import NotFoundError
from nexusai.db.models.agent import WorkflowRun
from nexusai.db.models.conversation import Conversation, Message
from nexusai.llm.fake import FakeLLM
from nexusai.rag.rewrite import QueryRewriter
from nexusai.services.agent_runs import AgentRunService
from nexusai.services.documents import Actor, find_actor
from tests.agents.fakes import (
    ANSWERED,
    FakeAnswerService,
    Member,
    make_deps,
    seed_member,
    seed_org,
)

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SUMMARY_TEXT = "The employee asked about hotel limits."
SUMMARY = json.dumps({"summary": SUMMARY_TEXT})
KNOWLEDGE = json.dumps({"intent": "knowledge_question", "confidence": 0.9})
CHIT_CHAT = json.dumps({"intent": "chit_chat", "confidence": 0.9})


@pytest.fixture
async def member(session_factory: async_sessionmaker[AsyncSession]) -> Member:
    org = await seed_org(session_factory, "acmebank")
    return await seed_member(session_factory, org, email="ada@acmebank.example.com")


async def actor_of(factory: async_sessionmaker[AsyncSession], m: Member) -> Actor:
    async with factory() as s:
        actor = await find_actor(s, org_id=m.org_id, user_id=m.user_id)
    assert actor is not None
    return actor


async def conversation_with(
    factory: async_sessionmaker[AsyncSession], m: Member, n_turns: int, *, size: int = 10
) -> uuid.UUID:
    """A conversation of `n_turns` alternating messages, one minute apart."""
    async with factory() as s:
        conv = Conversation(org_id=m.org_id, user_id=m.user_id, title="t")
        s.add(conv)
        await s.flush()
        for i in range(n_turns):
            s.add(
                Message(
                    org_id=m.org_id,
                    conversation_id=conv.id,
                    role="user" if i % 2 == 0 else "assistant",
                    content=f"turn-{i} " + "x" * size,
                    created_at=T0 + timedelta(minutes=i),
                )
            )
        await s.commit()
        conv_id: uuid.UUID = conv.id
        return conv_id


async def messages_of(
    factory: async_sessionmaker[AsyncSession], conv_id: uuid.UUID
) -> list[tuple[str, str]]:
    async with factory() as s:
        rows = (
            await s.scalars(
                select(Message)
                .where(Message.conversation_id == conv_id)
                .order_by(Message.created_at, Message.id)
            )
        ).all()
    return [(m.role, m.content) for m in rows]


async def load(
    factory: async_sessionmaker[AsyncSession], m: Member, conv_id: uuid.UUID, llm: FakeLLM
):  # type: ignore[no-untyped-def]
    async with factory() as s:
        return await ConversationMemory(llm).load(s, m.org_id, conv_id)


# -- memory ----------------------------------------------------------------------------------


async def test_history_within_budget_is_returned_verbatim_without_a_model_call(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    conv = await conversation_with(session_factory, member, KEEP_TURNS)
    llm = FakeLLM([])

    history = await load(session_factory, member, conv, llm)

    assert history.summary is None
    assert [t.content.split()[0] for t in history.turns] == ["turn-0", "turn-1", "turn-2"]
    assert llm.calls == []


async def test_older_turns_are_summarised_once_and_the_summary_is_stored(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    conv = await conversation_with(session_factory, member, KEEP_TURNS + 2)
    llm = FakeLLM([SUMMARY])

    history = await load(session_factory, member, conv, llm)

    assert history.summary == SUMMARY_TEXT
    assert [t.content.split()[0] for t in history.turns] == ["turn-2", "turn-3", "turn-4"]
    (_, prompt, _) = llm.calls[0]
    assert "turn-1" in prompt and "turn-2" not in prompt
    assert ("system", SUMMARY_TEXT) in await messages_of(session_factory, conv)


async def test_a_stored_summary_is_reused_by_the_next_run(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    conv = await conversation_with(session_factory, member, KEEP_TURNS + 2)
    first = await load(session_factory, member, conv, FakeLLM([SUMMARY]))
    llm = FakeLLM([])

    second = await load(session_factory, member, conv, llm)

    assert second == first
    assert llm.calls == []


async def test_new_turns_after_a_summary_fold_the_old_summary_into_a_new_one(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    conv = await conversation_with(session_factory, member, KEEP_TURNS + 2)
    await load(session_factory, member, conv, FakeLLM([SUMMARY]))
    async with session_factory() as s:
        for i in range(2):
            s.add(
                Message(
                    org_id=member.org_id,
                    conversation_id=conv,
                    role="user" if i == 0 else "assistant",
                    content=f"later-{i}",
                    created_at=datetime.now(UTC) + timedelta(seconds=i + 1),
                )
            )
        await s.commit()
    llm = FakeLLM([json.dumps({"summary": "Newer summary."})])

    history = await load(session_factory, member, conv, llm)

    assert history.summary == "Newer summary."
    (_, prompt, _) = llm.calls[0]
    assert SUMMARY_TEXT in prompt
    assert [t.content for t in history.turns][-2:] == ["later-0", "later-1"]


@pytest.mark.parametrize("reply", ["not json", json.dumps({"summary": ""})])
async def test_a_failed_summary_drops_older_turns_and_stores_nothing(
    session_factory: async_sessionmaker[AsyncSession], member: Member, reply: str
) -> None:
    conv = await conversation_with(session_factory, member, KEEP_TURNS + 2)

    history = await load(session_factory, member, conv, FakeLLM([reply]))

    assert history.summary is None
    assert len(history.turns) == KEEP_TURNS
    assert all(role != "system" for role, _ in await messages_of(session_factory, conv))


async def test_the_character_budget_keeps_only_the_newest_turns_that_fit(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    conv = await conversation_with(session_factory, member, 3, size=MAX_HISTORY_CHARS // 2)

    history = await load(session_factory, member, conv, FakeLLM([SUMMARY]))

    assert history.summary is None  # nothing older than the kept window to summarise
    assert [t.content.split()[0] for t in history.turns] == ["turn-2"]


# -- runs in conversations ---------------------------------------------------------------------


def service(
    factory: async_sessionmaker[AsyncSession],
    script: list[str | BaseException],
    *,
    rewriter_llm: FakeLLM | None = None,
    answers: FakeAnswerService | None = None,
) -> AgentRunService:
    rewriter = QueryRewriter(rewriter_llm) if rewriter_llm is not None else None
    deps = make_deps(factory, script, answers=answers, rewriter=rewriter)
    graph = build_agent_graph(deps, checkpointer=InMemorySaver())
    return AgentRunService(graph, factory, memory=ConversationMemory(FakeLLM([])))


async def test_a_run_without_a_conversation_starts_one_and_stores_the_exchange(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    run = await service(session_factory, [CHIT_CHAT]).start(
        await actor_of(session_factory, member), "hello"
    )

    assert run.conversation_id is not None
    stored = await messages_of(session_factory, run.conversation_id)
    assert stored == [("user", "hello"), ("assistant", run.reply)]


async def test_a_follow_up_is_rewritten_from_the_conversation_before_searching(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    actor = await actor_of(session_factory, member)
    first = await service(session_factory, [CHIT_CHAT]).start(actor, "What is the hotel limit?")
    answers = FakeAnswerService(ANSWERED)
    rewriter_llm = FakeLLM([json.dumps({"standalone_question": "Hotel limit for managers?"})])

    await service(session_factory, [KNOWLEDGE], rewriter_llm=rewriter_llm, answers=answers).start(
        actor, "what about for managers?", conversation_id=first.conversation_id
    )

    (_, rewrite_prompt, _) = rewriter_llm.calls[0]
    assert "What is the hotel limit?" in rewrite_prompt
    assert answers.calls[0]["question"] == "Hotel limit for managers?"


async def test_a_first_message_is_used_as_is_without_a_rewrite_call(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    answers = FakeAnswerService(ANSWERED)
    rewriter_llm = FakeLLM([])

    await service(session_factory, [KNOWLEDGE], rewriter_llm=rewriter_llm, answers=answers).start(
        await actor_of(session_factory, member), "What is the hotel limit?"
    )

    assert rewriter_llm.calls == []
    assert answers.calls[0]["question"] == "What is the hotel limit?"


async def test_another_users_conversation_is_missing_and_no_run_is_created(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    other = await seed_member(session_factory, member.org_id, email="bob@acmebank.example.com")
    theirs = await conversation_with(session_factory, other, 2)

    with pytest.raises(NotFoundError):
        await service(session_factory, [CHIT_CHAT]).start(
            await actor_of(session_factory, member), "hello", conversation_id=theirs
        )

    async with session_factory() as s:
        assert (await s.scalars(select(WorkflowRun))).all() == []


async def test_a_stored_summary_reaches_the_rewriter_alongside_the_recent_turns(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    actor = await actor_of(session_factory, member)
    conv = await conversation_with(session_factory, member, KEEP_TURNS + 3)
    rewriter_llm = FakeLLM([json.dumps({"standalone_question": "q?"})])
    deps = make_deps(session_factory, [KNOWLEDGE], rewriter=QueryRewriter(rewriter_llm))
    runs = AgentRunService(
        build_agent_graph(deps, checkpointer=InMemorySaver()),
        session_factory,
        memory=ConversationMemory(FakeLLM([SUMMARY])),
    )

    await runs.start(actor, "and for managers?", conversation_id=conv)

    (_, rewrite_prompt, _) = rewriter_llm.calls[0]
    assert SUMMARY_TEXT in rewrite_prompt
    assert f"turn-{KEEP_TURNS + 2}" in rewrite_prompt
