"""Provider cost of the caller's organization (P8-02). Organization admins only."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from nexusai.api.deps import SessionDep, require
from nexusai.core.constants import Permission
from nexusai.core.exceptions import BadRequestError
from nexusai.db.repositories.usage import UsageRepository
from nexusai.observability.prices import CURRENT_PRICE_VERSION
from nexusai.security.principal import Principal

router = APIRouter(prefix="/usage", tags=["usage"])

UsageReader = Annotated[Principal, Depends(require(Permission.USAGE_READ))]
MAX_RANGE = timedelta(days=366)


class CostLineOut(BaseModel):
    provider: str
    model: str
    operation: str
    calls: int
    unpriced_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


class CostDayOut(BaseModel):
    day: date
    calls: int
    cost_usd: Decimal


class CostOut(BaseModel):
    since: datetime
    until: datetime
    total_cost_usd: Decimal
    calls: int
    # Calls of models missing from the price table: counted, but not in the total.
    unpriced_calls: int
    price_version: str  # the table new calls are priced with; stored rows keep their own
    by_model: list[CostLineOut]
    by_day: list[CostDayOut]


@router.get("/cost", response_model=CostOut, summary="Provider cost of your organization")
async def get_cost(
    principal: UsageReader,
    session: SessionDep,
    since: Annotated[datetime | None, Query(description="Inclusive; default 30 days ago")] = None,
    until: Annotated[datetime | None, Query(description="Exclusive; default now")] = None,
) -> CostOut:
    """Model, embedding and rerank calls caused by your organization's requests and jobs, with
    their cost as computed when each call was made (`price_version` is the current table)."""
    end = _utc(until) if until else datetime.now(UTC)
    start = _utc(since) if since else end - timedelta(days=30)
    if start >= end:
        raise BadRequestError("`since` must be before `until`")
    if end - start > MAX_RANGE:
        raise BadRequestError("The range can be at most 366 days")
    repo = UsageRepository(session, principal.org_id)
    lines = await repo.by_model(start, end)
    days = await repo.by_day(start, end)
    return CostOut(
        since=start,
        until=end,
        total_cost_usd=sum((line.cost_usd for line in lines), Decimal(0)),
        calls=sum(line.calls for line in lines),
        unpriced_calls=sum(line.unpriced_calls for line in lines),
        price_version=CURRENT_PRICE_VERSION,
        by_model=[CostLineOut(**vars(line)) for line in lines],
        by_day=[CostDayOut(**vars(day)) for day in days],
    )


def _utc(value: datetime) -> datetime:
    """A time without an offset is read as UTC, the zone the rows are stored in."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)
