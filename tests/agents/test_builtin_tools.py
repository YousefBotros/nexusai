import logging
import uuid
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.agents.tools.builtin import build_tool_registry
from nexusai.agents.tools.errors import ToolExecutionError, ToolInputError
from nexusai.agents.tools.registry import Risk, ToolContext, ToolRegistry
from nexusai.core.constants import RoleName
from nexusai.db.models.organization import Department, Organization
from nexusai.db.models.user import User
from nexusai.services.answers import (
    AnswerResult,
    AnswerService,
    AnswerUnavailableError,
    Citation,
)
from nexusai.services.documents import Actor

SECRET = "distinctive-user-text-5521"


class FakeAnswerService:
    """Stands in for the Phase 3 pipeline, which has its own tests; records what it was asked."""

    def __init__(self, result: AnswerResult | Exception) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def answer(self, session: AsyncSession, **kwargs: Any) -> AnswerResult:
        self.calls.append(kwargs)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


ANSWERED = AnswerResult(
    status="answered",
    reason=None,
    answer="Hotels are capped at $260 per night.",
    citations=(
        Citation(
            chunk_id="c-1",
            document_id=uuid.UUID(int=7),
            title="Expense Reimbursement Policy",
            page=2,
            rendered="[Expense Reimbursement Policy, p.2]",
        ),
    ),
)


async def make_ctx(
    factory: async_sessionmaker[AsyncSession], *, slug: str, department: str | None = None
) -> ToolContext:
    async with factory() as s:
        org = Organization(name=slug.title(), slug=slug)
        s.add(org)
        await s.flush()
        dept = Department(org_id=org.id, name=department) if department else None
        if dept is not None:
            s.add(dept)
            await s.flush()
        user = User(
            org_id=org.id,
            department_id=dept.id if dept else None,
            email=f"ada@{slug}.example.com",
            full_name="Ada Lovelace",
            password_hash="x",
        )
        s.add(user)
        await s.commit()
        actor = Actor(
            user_id=user.id,
            org_id=org.id,
            department_id=user.department_id,
            roles=frozenset({RoleName.EMPLOYEE.value, RoleName.MANAGER.value}),
        )
    return ToolContext(actor=actor, request_id="req-1", session_factory=factory)


def registry(answers: FakeAnswerService | None = None) -> ToolRegistry:
    service = answers or FakeAnswerService(ANSWERED)
    return build_tool_registry(answer_service=cast(AnswerService, service))


def test_the_registry_holds_the_six_initial_tools_with_their_risk_levels() -> None:
    risks = {spec.name: spec.risk for spec in registry().specs()}

    assert risks == {
        "search_knowledge_base": Risk.READ,
        "get_policy_requirements": Risk.READ,
        "get_employee_profile": Risk.READ,
        "validate_expense": Risk.READ,
        "create_reimbursement_request": Risk.SENSITIVE,
        "notify_manager": Risk.WRITE,
    }


async def test_search_asks_the_answer_service_as_the_caller_and_returns_its_citations(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")
    answers = FakeAnswerService(ANSWERED)

    out = await registry(answers).invoke("search_knowledge_base", {"question": "hotel limit?"}, ctx)

    assert answers.calls == [
        {"org_id": ctx.actor.org_id, "user_id": ctx.actor.user_id, "question": "hotel limit?"}
    ]
    dumped = out.model_dump()
    assert dumped["status"] == "answered"
    assert [c["rendered"] for c in dumped["citations"]] == ["[Expense Reimbursement Policy, p.2]"]


async def test_search_passes_an_abstention_through_unchanged(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")
    abstained = AnswerResult(status="abstained", reason="no_readable_documents", answer=None)

    out = await registry(FakeAnswerService(abstained)).invoke(
        "search_knowledge_base", {"question": "anything"}, ctx
    )

    assert out.model_dump() == {
        "status": "abstained",
        "answer": None,
        "reason": "no_readable_documents",
        "citations": [],
    }


async def test_search_reports_an_unreachable_pipeline_as_a_recoverable_error(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")
    broken = FakeAnswerService(AnswerUnavailableError("down"))

    with pytest.raises(ToolExecutionError) as info:
        await registry(broken).invoke("search_knowledge_base", {"question": "q"}, ctx)

    assert info.value.recoverable is True


async def test_search_rejects_an_org_id_smuggled_into_the_arguments(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")
    answers = FakeAnswerService(ANSWERED)

    with pytest.raises(ToolInputError):
        await registry(answers).invoke(
            "search_knowledge_base", {"question": "q", "org_id": str(uuid.uuid4())}, ctx
        )

    assert answers.calls == []


async def test_policy_requirements_come_from_the_callers_own_organization(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    acme = await make_ctx(session_factory, slug="acmebank")
    telco = await make_ctx(session_factory, slug="telcoco")
    tools = registry()

    acme_out = (await tools.invoke("get_policy_requirements", {}, acme)).model_dump()
    telco_out = (await tools.invoke("get_policy_requirements", {}, telco)).model_dump()

    assert (acme_out["document_code"], acme_out["version"]) == ("ACB-FIN-POL-011", "2.0")
    assert (telco_out["document_code"], telco_out["version"]) == ("TCO-FIN-POL-008", "2.0")


async def test_policy_requirements_filter_by_category_ignoring_case(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")

    out = await registry().invoke("get_policy_requirements", {"category": "HOTEL"}, ctx)

    (hotel,) = out.model_dump()["categories"]
    assert hotel["category"] == "Hotel (domestic)"
    assert hotel["limit"] == Decimal("260")
    assert hotel["rendered_limit"] == "$260 per night"


async def test_an_organization_without_a_policy_gets_an_empty_unavailable_result(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="newco")

    out = await registry().invoke("get_policy_requirements", {}, ctx)

    assert out.model_dump()["available"] is False
    assert out.model_dump()["categories"] == []


async def test_the_employee_profile_is_the_callers_own_with_department_and_roles(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank", department="Finance")

    out = await registry().invoke("get_employee_profile", {}, ctx)

    assert out.model_dump() == {
        "user_id": ctx.actor.user_id,
        "full_name": "Ada Lovelace",
        "email": "ada@acmebank.example.com",
        "department": "Finance",
        "roles": ["employee", "manager"],
    }


async def test_the_employee_profile_cannot_be_asked_for_someone_else(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")

    with pytest.raises(ToolInputError):
        await registry().invoke("get_employee_profile", {"email": "other@acmebank.com"}, ctx)


EXPENSE = {
    "category": "Hotel (domestic)",
    "amount": "180.00",
    "currency": "USD",
    "expense_date": "2026-11-03",
}


async def test_validate_expense_says_nothing_was_checked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")

    out = await registry().invoke("validate_expense", EXPENSE, ctx)

    assert out.model_dump()["status"] == "not_checked"


async def test_validate_expense_rejects_a_non_positive_amount(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")

    with pytest.raises(ToolInputError):
        await registry().invoke("validate_expense", {**EXPENSE, "amount": "0"}, ctx)


async def test_create_reimbursement_request_says_nothing_was_submitted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")

    out = await registry().invoke(
        "create_reimbursement_request", {**EXPENSE, "description": "Client visit"}, ctx
    )

    assert out.model_dump()["status"] == "not_submitted"


async def test_notify_manager_reports_no_delivery_and_keeps_the_message_out_of_logs(
    session_factory: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    ctx = await make_ctx(session_factory, slug="acmebank")

    with caplog.at_level(logging.DEBUG):
        out = await registry().invoke("notify_manager", {"subject": SECRET, "message": SECRET}, ctx)

    assert out.model_dump()["delivered"] is False
    assert SECRET not in caplog.text
    assert all(SECRET not in str(vars(r)) for r in caplog.records)
