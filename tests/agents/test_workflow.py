import json
from typing import Any, cast

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.graph import STEP_LIMIT_REPLY, build_agent_graph
from nexusai.agents.tools.builtin import build_tool_registry
from nexusai.agents.tools.errors import ToolExecutionError
from nexusai.agents.tools.registry import Risk, ToolContext, ToolSpec
from nexusai.agents.workflow import PLAN_REJECTED_REPLY
from nexusai.db.models.audit import AuditLog
from nexusai.services.answers import AnswerService, AnswerUnavailableError
from tests.agents.fakes import (
    ANSWERED,
    FakeAnswerService,
    Member,
    make_deps,
    seed_member,
    seed_org,
)

WORKFLOW = json.dumps({"intent": "workflow_request", "confidence": 0.9})


def plan(*steps: tuple[str, str, dict[str, Any], list[str]]) -> str:
    return json.dumps(
        {"steps": [{"id": i, "tool": t, "args": a, "depends_on": d} for i, t, a, d in steps]}
    )


@pytest.fixture
async def member(session_factory: async_sessionmaker[AsyncSession]) -> Member:
    org_id = await seed_org(session_factory, "acmebank")
    return await seed_member(
        session_factory, org_id, email="ada@acmebank.example.com", department="Finance"
    )


async def run(
    factory: async_sessionmaker[AsyncSession],
    member: Member,
    plan_json: str,
    **deps_kwargs: Any,
) -> dict[str, Any]:
    deps = make_deps(factory, [WORKFLOW, plan_json], **deps_kwargs)
    state = {
        "org_id": str(member.org_id),
        "user_id": str(member.user_id),
        "request_id": "req-1",
        "message": "check my hotel limit and tell me who I am",
    }
    return cast(dict[str, Any], await build_agent_graph(deps).ainvoke(state))


async def tool_calls(factory: async_sessionmaker[AsyncSession]) -> list[tuple[str, str]]:
    async with factory() as s:
        rows = (await s.scalars(select(AuditLog))).all()
    # Sorted: rows written in the same second can tie on created_at. Order is checked via replies.
    return sorted((r.resource_id, r.detail["outcome"]) for r in rows)


async def test_a_valid_plan_runs_every_step_and_composes_the_reply_from_tool_outputs(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    out = await run(
        session_factory,
        member,
        plan(
            ("limits", "get_policy_requirements", {"category": "hotel"}, ["me"]),
            ("me", "get_employee_profile", {}, []),
        ),
    )

    assert out["status"] == "completed"
    assert out["reply"] == (
        "Ada Lovelace (ada@acmebank.example.com), department: Finance, roles: employee."
        "\n\nExpense limits (ACB-FIN-POL-011 v2.0):\n- Hotel (domestic): $260 per night"
    )
    assert await tool_calls(session_factory) == [
        ("get_employee_profile", "ok"),
        ("get_policy_requirements", "ok"),
    ]


async def test_a_search_step_carries_its_citations_into_the_final_reply(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    out = await run(
        session_factory,
        member,
        plan(("s", "search_knowledge_base", {"question": "hotel limit?"}, [])),
    )

    assert out["reply"] == ANSWERED.answer
    assert [c["chunk_id"] for c in out["citations"]] == ["c-1"]


async def test_a_rejected_plan_runs_nothing(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    out = await run(
        session_factory,
        member,
        plan(
            ("me", "get_employee_profile", {}, []),
            ("pay", "transfer_funds", {"amount": 1}, []),
        ),
    )

    assert (out["status"], out["reply"]) == ("failed", PLAN_REJECTED_REPLY)
    assert await tool_calls(session_factory) == []


async def test_a_recoverable_failure_is_retried_and_then_succeeds(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    answers = FakeAnswerService([AnswerUnavailableError("blip"), ANSWERED])

    out = await run(
        session_factory,
        member,
        plan(("s", "search_knowledge_base", {"question": "q"}, [])),
        answers=answers,
    )

    assert out["status"] == "completed"
    assert len(answers.calls) == 2


async def test_a_step_that_keeps_failing_ends_the_run_keeping_earlier_results(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    answers = FakeAnswerService(AnswerUnavailableError("down"))

    out = await run(
        session_factory,
        member,
        plan(
            ("me", "get_employee_profile", {}, []),
            ("s", "search_knowledge_base", {"question": "q"}, ["me"]),
            ("n", "notify_manager", {"subject": "s", "message": "m"}, ["s"]),
        ),
        answers=answers,
    )

    assert out["status"] == "failed"
    assert out["reply"].startswith("Ada Lovelace")
    assert out["reply"].endswith("the step 'search_knowledge_base' failed.")
    assert len(answers.calls) == 2  # tool_attempts
    assert ("notify_manager", "ok") not in await tool_calls(session_factory)


class _NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Calls:
    def __init__(self) -> None:
        self.count = 0

    async def __call__(self, ctx: ToolContext, args: _NoArgs) -> _NoArgs:
        self.count += 1
        raise ToolExecutionError("fatal", recoverable=False)


async def test_a_fatal_failure_is_not_retried(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    registry = build_tool_registry(answer_service=cast(AnswerService, FakeAnswerService(ANSWERED)))
    handler = _Calls()
    registry.register(
        ToolSpec(
            name="breaks",
            description="Always fails fatally.",
            input_model=_NoArgs,
            output_model=_NoArgs,
            risk=Risk.READ,
            required_permission=None,
            handler=handler,
        )
    )

    out = await run(session_factory, member, plan(("b", "breaks", {}, [])), registry=registry)

    assert out["status"] == "failed"
    assert handler.count == 1


async def test_the_step_limit_stops_a_long_plan_gracefully(
    session_factory: async_sessionmaker[AsyncSession], member: Member
) -> None:
    six = plan(*[(f"s{i}", "get_employee_profile", {}, []) for i in range(6)])

    # guard_input, contextualize, classify_intent and plan_workflow use 4 of the 6 allowed steps.
    out = await run(session_factory, member, six, max_steps=6)

    assert (out["status"], out["reply"]) == ("failed", STEP_LIMIT_REPLY)
    assert len(await tool_calls(session_factory)) == 2
