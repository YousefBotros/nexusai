"""Reimbursement requests (P6-05): your own list, one request, and the manual resume.

A request is visible to its requester and to anyone who may approve it at its approval level;
everyone else, including other organizations, gets 404. Requests are created only by the agent
(`POST /agent/runs`), never directly, so every one has passed extraction and the rules.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.api.deps import SessionDep
from nexusai.api.v1.agent import ActorDep, Starter
from nexusai.core.exceptions import NotFoundError
from nexusai.core.pagination import Page, PageParams, page_params
from nexusai.db.models.reimbursement import ReimbursementRequest
from nexusai.db.repositories.reimbursement import ReimbursementRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.integrations.erp import ErpClient, HttpErpClient
from nexusai.services.agent_runs import may_approve
from nexusai.services.documents import Actor
from nexusai.workflows.submission import SubmissionPolicy, resume

router = APIRouter(prefix="/reimbursements", tags=["reimbursements"])


class ReimbursementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    run_id: uuid.UUID | None
    status: str
    category: str
    amount: Decimal
    currency: str
    expense_date: date
    description: str
    receipt: dict[str, Any] | None
    validation: dict[str, Any]
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    erp_id: str | None
    submission_attempts: int
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class ResumeOut(BaseModel):
    outcome: str
    request: ReimbursementOut


def get_erp_client(request: Request) -> ErpClient:
    """Injected by tests; built from settings otherwise."""
    client: ErpClient | None = getattr(request.app.state, "erp_client", None)
    if client is None:
        settings = request.app.state.settings
        client = HttpErpClient(
            settings.erp_base_url, settings.erp_api_key, timeout_s=settings.erp_timeout_seconds
        )
        request.app.state.erp_client = client
    return client


async def visible_request(
    session: AsyncSession, actor: Actor, request_id: uuid.UUID
) -> ReimbursementRequest:
    found = await ReimbursementRepository(session, actor.org_id).get(request_id)
    if found is None:
        raise NotFoundError("Reimbursement not found")
    if found.user_id == actor.user_id:
        return found
    requester = await UserRepository(session, actor.org_id).get(found.user_id)
    level = str((found.validation or {}).get("approval_level", "manager"))
    if requester is not None and may_approve(actor, requester, level):
        return found
    raise NotFoundError("Reimbursement not found")


@router.get("", response_model=Page[ReimbursementOut], summary="List your reimbursement requests")
async def list_mine(
    actor: Starter,
    session: SessionDep,
    params: Annotated[PageParams, Depends(page_params)],
) -> Page[ReimbursementOut]:
    rows, total = await ReimbursementRepository(session, actor.org_id).list_page(
        params, filters={"user_id": actor.user_id}, descending=True
    )
    return Page.build([ReimbursementOut.model_validate(r) for r in rows], total, params)


@router.get("/{request_id}", response_model=ReimbursementOut, summary="Get one reimbursement")
async def get_one(request_id: uuid.UUID, actor: ActorDep, session: SessionDep) -> ReimbursementOut:
    return ReimbursementOut.model_validate(await visible_request(session, actor, request_id))


@router.post(
    "/{request_id}/resume",
    response_model=ResumeOut,
    summary="Retry a failed ERP submission (same idempotency key; never submits twice)",
)
async def resume_submission(
    request_id: uuid.UUID,
    request: Request,
    actor: ActorDep,
    session: SessionDep,
    erp: Annotated[ErpClient, Depends(get_erp_client)],
) -> ResumeOut:
    """The requester or an approver may resume. Anything but a `failed` request is 409."""
    await visible_request(session, actor, request_id)
    settings = request.app.state.settings
    result = await resume(
        request.app.state.session_factory,
        erp,
        org_id=actor.org_id,
        request_id=request_id,
        actor_user_id=actor.user_id,
        policy=SubmissionPolicy(
            max_attempts=settings.erp_max_attempts, retry_base_s=settings.erp_retry_base_seconds
        ),
    )
    await session.close()
    reloaded = await ReimbursementRepository(session, actor.org_id).require(request_id)
    return ResumeOut(outcome=result.outcome, request=ReimbursementOut.model_validate(reloaded))
