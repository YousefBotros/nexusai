"""Reading security events (P5-06): blocked and flagged requests of the caller's organization."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from nexusai.api.deps import SessionDep, require
from nexusai.core.constants import Permission
from nexusai.core.pagination import Page, PageParams, page_params
from nexusai.db.models.security import SecurityEventType, Severity
from nexusai.db.repositories.security import SecurityEventRepository
from nexusai.security.principal import Principal

router = APIRouter(prefix="/security-events", tags=["audit"])

AuditReader = Annotated[Principal, Depends(require(Permission.AUDIT_READ))]


class SecurityEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    user_id: uuid.UUID | None
    event_type: str
    severity: str
    source: str
    detail: dict[str, Any]
    request_id: str | None


@router.get("", response_model=Page[SecurityEventOut], summary="Read your organization's events")
async def list_security_events(
    principal: AuditReader,
    session: SessionDep,
    params: Annotated[PageParams, Depends(page_params)],
    event_type: SecurityEventType | None = None,
    severity: Severity | None = None,
    user_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> Page[SecurityEventOut]:
    """Newest first. Only the caller's organization; events with no known tenant never appear."""
    rows, total = await SecurityEventRepository(session, principal.org_id).list_page(
        params,
        event_type=event_type.value if event_type else None,
        severity=severity.value if severity else None,
        user_id=user_id,
        since=since,
        until=until,
    )
    return Page.build([SecurityEventOut.model_validate(r) for r in rows], total, params)
