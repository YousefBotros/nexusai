"""Recording security events (P5-06).

Each event is written in its own session and committed at once: a refused request usually ends
without committing anything else, and the record of the refusal must not depend on that. A
failure to record is logged (type only) and swallowed, so a database hiccup never turns a
correct refusal into a 500, nor lets a request through that should have been refused.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.core.logging import request_id_ctx
from nexusai.db.models.security import SecurityEvent, SecurityEventType, Severity
from nexusai.observability.metrics import SECURITY_EVENTS

log = logging.getLogger(__name__)


async def record_security_event(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    event_type: SecurityEventType,
    severity: Severity,
    source: str,
    org_id: uuid.UUID | str | None,
    user_id: uuid.UUID | str | None,
    detail: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> None:
    event = SecurityEvent(
        org_id=_uuid(org_id),
        user_id=_uuid(user_id),
        event_type=event_type.value,
        severity=severity.value,
        source=source,
        detail=detail or {},
        request_id=request_id or request_id_ctx.get(),
        created_at=datetime.now(UTC),
    )
    SECURITY_EVENTS.labels(event_type.value, severity.value).inc()
    log.warning(
        "security_event",
        extra={"event_type": event_type.value, "severity": severity.value, "source": source},
    )
    try:
        async with session_factory() as session:
            session.add(event)
            await session.commit()
    except SQLAlchemyError as exc:
        log.error("security_event_not_recorded", extra={"error": type(exc).__name__})


def _uuid(value: uuid.UUID | str | None) -> uuid.UUID | None:
    if value is None or isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(value)
