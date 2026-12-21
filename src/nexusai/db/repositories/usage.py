"""Provider usage of one organization (P8-02): appended by the usage ledger, summed for the
cost report."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from nexusai.db.models.usage import LlmUsage
from nexusai.db.repositories.base import TenantRepository


@dataclass(frozen=True)
class CostLine:
    provider: str
    model: str
    operation: str
    calls: int
    unpriced_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


@dataclass(frozen=True)
class CostDay:
    day: date
    calls: int
    cost_usd: Decimal


class UsageRepository(TenantRepository[LlmUsage]):
    model = LlmUsage

    async def add_many(self, rows: Iterable[LlmUsage]) -> None:
        for row in rows:
            if row.org_id != self.org_id:
                raise ValueError("usage row belongs to another organization")
            self._session.add(row)
        await self._session.flush()

    def _between(self, since: datetime, until: datetime) -> Any:
        return (
            (LlmUsage.org_id == self.org_id)
            & (LlmUsage.created_at >= since)
            & (LlmUsage.created_at < until)
        )

    async def by_model(self, since: datetime, until: datetime) -> Sequence[CostLine]:
        stmt = (
            select(
                LlmUsage.provider,
                LlmUsage.model,
                LlmUsage.operation,
                func.count(),
                func.count() - func.count(LlmUsage.cost_usd),
                func.coalesce(func.sum(LlmUsage.input_tokens), 0),
                func.coalesce(func.sum(LlmUsage.output_tokens), 0),
                func.coalesce(func.sum(LlmUsage.cost_usd), 0),
            )
            .where(self._between(since, until))
            .group_by(LlmUsage.provider, LlmUsage.model, LlmUsage.operation)
            .order_by(LlmUsage.provider, LlmUsage.model, LlmUsage.operation)
        )
        return [
            CostLine(p, m, o, n or 0, u or 0, i or 0, out or 0, Decimal(str(c)))
            for p, m, o, n, u, i, out, c in (await self._session.execute(stmt)).all()
        ]

    async def by_day(self, since: datetime, until: datetime) -> Sequence[CostDay]:
        # date() exists in both Postgres and SQLite; days are UTC, as stored.
        day = func.date(LlmUsage.created_at)
        stmt = (
            select(day, func.count(), func.coalesce(func.sum(LlmUsage.cost_usd), 0))
            .where(self._between(since, until))
            .group_by(day)
            .order_by(day)
        )
        return [
            CostDay(
                d if isinstance(d, date) else date.fromisoformat(str(d)), int(n), Decimal(str(c))
            )
            for d, n, c in (await self._session.execute(stmt)).all()
        ]
