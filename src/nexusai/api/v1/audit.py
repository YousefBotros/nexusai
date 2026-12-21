"""Reading the audit log (P5-05). Writing happens only inside the services that act."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict

from nexusai.api.deps import SessionDep, require
from nexusai.core.constants import Permission
from nexusai.core.pagination import Page, PageParams, page_params
from nexusai.db.repositories.audit import AuditLogRepository
from nexusai.security.principal import Principal

router = APIRouter(prefix="/audit-logs", tags=["audit"])

AuditReader = Annotated[Principal, Depends(require(Permission.AUDIT_READ))]


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    actor_user_id: uuid.UUID | None
    action: str
    resource_type: str | None
    resource_id: str | None
    detail: dict[str, Any]
    request_id: str | None


@router.get("", response_model=Page[AuditLogOut], summary="Read your organization's audit log")
async def list_audit_logs(
    principal: AuditReader,
    session: SessionDep,
    params: Annotated[PageParams, Depends(page_params)],
    action: Annotated[
        str | None,
        Query(max_length=100, description="Exact action, or a prefix ending in '.' or '*'"),
    ] = None,
    actor_user_id: uuid.UUID | None = None,
    resource_type: Annotated[str | None, Query(max_length=50)] = None,
    resource_id: Annotated[str | None, Query(max_length=64)] = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> Page[AuditLogOut]:
    """Newest first. Only the caller's organization; events with no known tenant never appear."""
    rows, total = await AuditLogRepository(session, principal.org_id).list_page(
        params,
        action=action,
        actor_user_id=actor_user_id,
        resource_type=resource_type,
        resource_id=resource_id,
        since=since,
        until=until,
    )
    return Page.build([AuditLogOut.model_validate(r) for r in rows], total, params)
