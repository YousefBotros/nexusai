"""Collect provider usage during a unit of work and store it with its cost (P8-02).

The provider clients call `record_usage` after every successful call. That is the one place that
sees the token counts, so nothing has to thread a meter through the answer, agent and ingestion
code. A call is collected only inside a `usage_ledger` scope (one HTTP request, one worker task).
Outside one, for example in scripts and the evaluation CLI, nothing is recorded.

The ledger is a list held in a context variable. Worker threads (`asyncio.to_thread`) and child
tasks get a copy of the context, and the copy points at the same list, so their calls land in
the caller's ledger. Each event takes the log ids current at the call (P8-01), so a row names the
request, conversation and run that caused it.

Writing is best effort. A failure to store usage is logged by type and never fails the request
it describes.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.logging import current_log_context, request_id_ctx
from nexusai.db.models.usage import LlmUsage, UsageOperation
from nexusai.db.repositories.usage import UsageRepository
from nexusai.observability.budget import charge_provider_budget
from nexusai.observability.metrics import observe_provider_call
from nexusai.observability.prices import CURRENT_PRICE_VERSION, cost_usd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class UsageEvent:
    provider: str
    model: str
    operation: UsageOperation
    input_tokens: int | None
    output_tokens: int | None
    request_id: str | None
    ids: Mapping[str, str]

    @property
    def cost_usd(self) -> Decimal | None:
        return cost_usd(self.provider, self.model, self.input_tokens, self.output_tokens)


_ledger: ContextVar[list[UsageEvent] | None] = ContextVar("usage_ledger", default=None)


def record_usage(
    provider: str,
    model: str,
    operation: UsageOperation,
    *,
    input_tokens: int | None,
    output_tokens: int | None = None,
) -> None:
    observe_provider_call(
        provider,
        model,
        operation.value,
        input_tokens,
        output_tokens,
        cost_usd(provider, model, input_tokens, output_tokens),
    )
    charge_provider_budget(provider, (input_tokens or 0) + (output_tokens or 0))
    ledger = _ledger.get()
    if ledger is None:
        return
    ledger.append(  # list.append is atomic: safe from the provider worker threads
        UsageEvent(
            provider=provider,
            model=model,
            operation=operation,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            request_id=request_id_ctx.get(),
            ids=dict(current_log_context()),
        )
    )


def jina_tokens(body: object) -> int | None:
    """`usage.total_tokens` of a Jina response (embeddings and rerank bill input tokens)."""
    usage = body.get("usage") if isinstance(body, dict) else None
    value = usage.get("total_tokens") if isinstance(usage, dict) else None
    return value if isinstance(value, int) and value >= 0 else None


@dataclass(frozen=True)
class UsageTotals:
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None  # None when nothing in the ledger has a price


def totals(events: Sequence[UsageEvent]) -> UsageTotals:
    costs = [c for c in (e.cost_usd for e in events) if c is not None]
    return UsageTotals(
        calls=len(events),
        input_tokens=sum(e.input_tokens or 0 for e in events),
        output_tokens=sum(e.output_tokens or 0 for e in events),
        cost_usd=sum(costs, Decimal(0)) if costs else None,
    )


@asynccontextmanager
async def usage_ledger(
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> AsyncIterator[list[UsageEvent]]:
    """Collect the calls made inside the block and store them when it ends, success or not:
    a failed request still spent the tokens."""
    events: list[UsageEvent] = []
    token = _ledger.set(events)
    try:
        yield events
    finally:
        _ledger.reset(token)
        if events and session_factory is not None:
            await save_usage(session_factory, events)


def _uuid(value: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        return None


async def save_usage(
    session_factory: async_sessionmaker[AsyncSession], events: Sequence[UsageEvent]
) -> None:
    by_org: dict[uuid.UUID, list[UsageEvent]] = defaultdict(list)
    orphans = 0
    for event in events:
        org_id = _uuid(event.ids.get("org_id"))
        if org_id is None:
            orphans += 1
        else:
            by_org[org_id].append(event)
    if orphans:
        # A call before the caller was identified: nothing to bill it to. Counted, not stored.
        logger.warning("usage without an organization", extra={"calls": orphans})
    if not by_org:
        return
    try:
        async with session_factory() as session:
            for org_id, org_events in by_org.items():
                await UsageRepository(session, org_id).add_many(_row(org_id, e) for e in org_events)
            await session.commit()
    except Exception as exc:
        logger.error(
            "usage not stored", extra={"error_type": type(exc).__name__, "calls": len(events)}
        )


def _row(org_id: uuid.UUID, event: UsageEvent) -> LlmUsage:
    return LlmUsage(
        org_id=org_id,
        user_id=_uuid(event.ids.get("user_id")),
        request_id=event.request_id,
        conversation_id=_uuid(event.ids.get("conversation_id")),
        run_id=_uuid(event.ids.get("run_id")),
        provider=event.provider,
        model=event.model,
        operation=event.operation.value,
        input_tokens=event.input_tokens,
        output_tokens=event.output_tokens,
        cost_usd=event.cost_usd,
        price_version=CURRENT_PRICE_VERSION,
    )
