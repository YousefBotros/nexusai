"""Dead letters of the caller's organization (P9-04): list and replay. Org admins only."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict

from nexusai.api.deps import SessionDep, require
from nexusai.core.constants import Permission
from nexusai.core.pagination import Page, PageParams, page_params
from nexusai.security.principal import Principal
from nexusai.services.failed_tasks import list_failed_tasks, replay_failed_task

router = APIRouter(prefix="/failed-tasks", tags=["failed-tasks"])
TaskManager = Annotated[Principal, Depends(require(Permission.TASKS_MANAGE))]


class FailedTaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    reference_id: uuid.UUID
    document_id: uuid.UUID | None
    error: str
    attempts: int
    status: str
    resolution: str | None
    created_at: datetime
    closed_at: datetime | None
    closed_by: uuid.UUID | None


@router.get("", response_model=Page[FailedTaskOut], summary="List dead-lettered tasks")
async def list_tasks(
    principal: TaskManager,
    session: SessionDep,
    params: Annotated[PageParams, Depends(page_params)],
    status: Annotated[Literal["dead", "closed"] | None, Query()] = None,
) -> Page[FailedTaskOut]:
    rows, total = await list_failed_tasks(session, principal.org_id, params, status=status)
    return Page.build([FailedTaskOut.model_validate(r) for r in rows], total, params)


@router.post(
    "/{task_id}/replay",
    response_model=FailedTaskOut,
    summary="Replay a dead-lettered task with a fresh attempt budget",
)
async def replay_task(
    task_id: uuid.UUID, principal: TaskManager, session: SessionDep
) -> FailedTaskOut:
    task = await replay_failed_task(session, principal.org_id, principal.user_id, task_id)
    return FailedTaskOut.model_validate(task)
