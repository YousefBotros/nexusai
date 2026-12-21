"""The initial agent tools (P4-03).

Every tool reads identity from `ToolContext.actor` only; no input model carries an org, user or
role. Tools that need company data open their own session and go through tenant repositories or
the Phase 3 `AnswerService`, so tenant scope and citations behave exactly as they do over HTTP.

`validate_expense`, `create_reimbursement_request` and `notify_manager` are honest stubs: they
report that nothing was checked, submitted or sent. Phase 6 (P6-04, P6-05) replaces their handlers
without changing their names or risk levels.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from nexusai.agents.tools.errors import ToolExecutionError
from nexusai.agents.tools.registry import Risk, ToolContext, ToolRegistry, ToolSpec
from nexusai.core.constants import Permission
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.db.repositories.unscoped import OrganizationRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.policies.expense import ExpensePolicy, load_expense_policy
from nexusai.services.answers import AnswerService, AnswerUnavailableError

logger = logging.getLogger(__name__)

_MAX_QUESTION_CHARS = 2000


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


# -- search_knowledge_base ---------------------------------------------------------------------


class SearchKnowledgeBaseIn(_Input):
    question: str = Field(min_length=1, max_length=_MAX_QUESTION_CHARS)


class CitationOut(BaseModel):
    chunk_id: str
    document_id: uuid.UUID
    title: str
    page: int | None
    rendered: str


class SearchKnowledgeBaseOut(BaseModel):
    status: Literal["answered", "abstained"]
    answer: str | None
    reason: str | None
    citations: list[CitationOut]


def _search_handler(
    answer_service: AnswerService,
) -> Callable[[ToolContext, SearchKnowledgeBaseIn], Awaitable[SearchKnowledgeBaseOut]]:
    async def handler(ctx: ToolContext, args: SearchKnowledgeBaseIn) -> SearchKnowledgeBaseOut:
        try:
            async with ctx.session_factory() as session:
                result = await answer_service.answer(
                    session,
                    org_id=ctx.actor.org_id,
                    user_id=ctx.actor.user_id,
                    question=args.question,
                )
        except AnswerUnavailableError as exc:
            # Retrieval or the model was unreachable: a retry or a later attempt can succeed.
            raise ToolExecutionError(
                "search_knowledge_base is temporarily unavailable", recoverable=True
            ) from exc
        if result.status == "passages":
            # The model is down (P9-02 fallback); for an agent that is the same as unavailable.
            raise ToolExecutionError(
                "search_knowledge_base is temporarily unavailable", recoverable=True
            )
        return SearchKnowledgeBaseOut(
            status=result.status,
            answer=result.answer,
            reason=result.reason,
            citations=[
                CitationOut(
                    chunk_id=c.chunk_id,
                    document_id=c.document_id,
                    title=c.title,
                    page=c.page,
                    rendered=c.rendered,
                )
                for c in result.citations
            ],
        )

    return handler


# -- get_policy_requirements -------------------------------------------------------------------


class GetPolicyRequirementsIn(_Input):
    # Optional case-insensitive filter on the category name, e.g. "hotel".
    category: str | None = Field(default=None, min_length=1, max_length=100)


class PolicyCategoryOut(BaseModel):
    category: str
    limit: Decimal | None
    unit: str | None
    rendered_limit: str
    notes: str


class GetPolicyRequirementsOut(BaseModel):
    available: bool
    document_code: str | None
    version: str | None
    effective_date: date | None
    currency: str | None
    categories: list[PolicyCategoryOut]


async def _policy_for(ctx: ToolContext) -> ExpensePolicy | None:
    async with ctx.session_factory() as session:
        org = await OrganizationRepository(session).get(ctx.actor.org_id)
    return load_expense_policy(org.slug) if org is not None else None


async def _get_policy_requirements(
    ctx: ToolContext, args: GetPolicyRequirementsIn
) -> GetPolicyRequirementsOut:
    policy = await _policy_for(ctx)
    if policy is None:
        return GetPolicyRequirementsOut(
            available=False,
            document_code=None,
            version=None,
            effective_date=None,
            currency=None,
            categories=[],
        )
    wanted = args.category.casefold() if args.category else None
    return GetPolicyRequirementsOut(
        available=True,
        document_code=policy.document_code,
        version=policy.version,
        effective_date=policy.effective_date,
        currency=policy.currency,
        categories=[
            PolicyCategoryOut(
                category=c.category,
                limit=c.limit,
                unit=c.unit,
                rendered_limit=c.rendered_limit(),
                notes=c.notes,
            )
            for c in policy.categories
            if wanted is None or wanted in c.category.casefold()
        ],
    )


# -- get_employee_profile ----------------------------------------------------------------------


class GetEmployeeProfileIn(_Input):
    """No arguments: the profile is always the caller's own."""


class GetEmployeeProfileOut(BaseModel):
    user_id: uuid.UUID
    full_name: str
    email: str
    department: str | None
    roles: list[str]


async def _get_employee_profile(
    ctx: ToolContext, args: GetEmployeeProfileIn
) -> GetEmployeeProfileOut:
    actor = ctx.actor
    async with ctx.session_factory() as session:
        user = await UserRepository(session, actor.org_id).get(actor.user_id)
        if user is None:
            raise ToolExecutionError("get_employee_profile found no profile", recoverable=False)
        department = (
            await DepartmentRepository(session, actor.org_id).get(user.department_id)
            if user.department_id is not None
            else None
        )
    return GetEmployeeProfileOut(
        user_id=user.id,
        full_name=user.full_name,
        email=user.email,
        department=department.name if department is not None else None,
        # From the Postgres-loaded actor, so the profile matches what the registry enforces.
        roles=sorted(actor.roles),
    )


# -- expense tools (P6-05) ----------------------------------------------------------------------
#
# A plan that uses either tool takes the agent's reimbursement path (`agents/workflow.py`), which
# discards these arguments and extracts the claim from the employee's own words (P6-03). The
# fields are optional hints, so a plan is never rejected just because the employee has not yet
# given every detail: the path asks for what is missing. The implementations below run only in
# the generic step machinery when no reimbursement path is configured (some tests).


class ExpenseIn(_Input):
    category: str | None = Field(default=None, min_length=1, max_length=100)
    amount: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    expense_date: date | None = None


class ValidateExpenseOut(BaseModel):
    status: Literal["not_checked"]
    message: str


async def _validate_expense(ctx: ToolContext, args: ExpenseIn) -> ValidateExpenseOut:
    return ValidateExpenseOut(
        status="not_checked",
        message="Expense rules are not available yet; nothing was validated.",
    )


class CreateReimbursementRequestIn(ExpenseIn):
    description: str | None = Field(default=None, min_length=1, max_length=1000)


class CreateReimbursementRequestOut(BaseModel):
    status: Literal["not_submitted"]
    message: str


async def _create_reimbursement_request(
    ctx: ToolContext, args: CreateReimbursementRequestIn
) -> CreateReimbursementRequestOut:
    return CreateReimbursementRequestOut(
        status="not_submitted",
        message="Reimbursement submission is not available yet; no request was created.",
    )


class NotifyManagerIn(_Input):
    subject: str = Field(min_length=1, max_length=120)
    message: str = Field(min_length=1, max_length=1000)


class NotifyManagerOut(BaseModel):
    delivered: Literal[False]
    message: str


async def _notify_manager(ctx: ToolContext, args: NotifyManagerIn) -> NotifyManagerOut:
    # IDs and sizes only: the subject and message are user content and stay out of logs.
    logger.info(
        "notify_manager recorded",
        extra={"user_id": str(ctx.actor.user_id), "message_chars": len(args.message)},
    )
    return NotifyManagerOut(
        delivered=False,
        message="Notifications are not connected yet; the request was recorded in the audit log.",
    )


# -- registry ----------------------------------------------------------------------------------


def build_tool_registry(*, answer_service: AnswerService) -> ToolRegistry:
    """A registry holding every P4-03 tool. Searching needs `chat:use`, everything else
    `workflow:start`; data access is still limited by tenant scope and document authorization."""
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="search_knowledge_base",
            description=(
                "Answer a question from the company documents the caller may read, with citations."
                " Abstains when the documents do not contain the answer."
            ),
            input_model=SearchKnowledgeBaseIn,
            output_model=SearchKnowledgeBaseOut,
            risk=Risk.READ,
            required_permission=Permission.CHAT_USE,
            handler=_search_handler(answer_service),
        )
    )
    registry.register(
        ToolSpec(
            name="get_policy_requirements",
            description=(
                "List the expense category limits from the organization's current expense policy,"
                " optionally filtered by category name."
            ),
            input_model=GetPolicyRequirementsIn,
            output_model=GetPolicyRequirementsOut,
            risk=Risk.READ,
            required_permission=Permission.WORKFLOW_START,
            handler=_get_policy_requirements,
        )
    )
    registry.register(
        ToolSpec(
            name="get_employee_profile",
            description="Return the caller's own name, email, department and roles.",
            input_model=GetEmployeeProfileIn,
            output_model=GetEmployeeProfileOut,
            risk=Risk.READ,
            required_permission=Permission.WORKFLOW_START,
            handler=_get_employee_profile,
        )
    )
    registry.register(
        ToolSpec(
            name="validate_expense",
            description="Check one expense against the expense rules. Not available yet.",
            input_model=ExpenseIn,
            output_model=ValidateExpenseOut,
            risk=Risk.READ,
            required_permission=Permission.WORKFLOW_START,
            handler=_validate_expense,
        )
    )
    registry.register(
        ToolSpec(
            name="create_reimbursement_request",
            description="Submit a reimbursement request for the caller. Not available yet.",
            input_model=CreateReimbursementRequestIn,
            output_model=CreateReimbursementRequestOut,
            risk=Risk.SENSITIVE,
            required_permission=Permission.WORKFLOW_START,
            handler=_create_reimbursement_request,
        )
    )
    registry.register(
        ToolSpec(
            name="notify_manager",
            description="Send the caller's manager a short notification. Not connected yet.",
            input_model=NotifyManagerIn,
            output_model=NotifyManagerOut,
            risk=Risk.WRITE,
            required_permission=Permission.WORKFLOW_START,
            handler=_notify_manager,
        )
    )
    return registry
