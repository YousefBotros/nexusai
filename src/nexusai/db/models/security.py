"""Security events (P5-06): every blocked or flagged request, with type, severity, user, org and
request id (project plan 5B). Detail holds pattern names, PII types and counts, never the text.

Like `audit_logs`, `org_id` is nullable: some events (a limiter outage seen by an unauthenticated
request) have no tenant. Rows are append-only, enforced the same way as audit rows.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Uuid, event, func
from sqlalchemy.orm import Mapped, ORMExecuteState, Session, UOWTransaction, mapped_column

from nexusai.db.base import Base, JSONType, UUIDPkMixin, check_in


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class SecurityEventType(StrEnum):
    INPUT_REFUSED = "input_refused"  # malformed input or an injection heuristic matched
    PII_REDACTED = "pii_redacted"  # personal data removed from input or output
    CONTENT_REMOVED = "content_removed"  # images removed from a reply (exfiltration by URL)
    OUTPUT_BLOCKED = "output_blocked"  # a reply carried prompt delimiters or injection text
    RETRIEVAL_INJECTION = "retrieval_injection"  # retrieved text is flagged (P5-07)
    STORE_UNAVAILABLE = "store_unavailable"  # limiter or revocation list skipped (D9 fail-open)


class SecurityEvent(UUIDPkMixin, Base):
    __tablename__ = "security_events"
    __table_args__ = (
        Index("ix_security_events_org_id_created_at", "org_id", "created_at"),
        CheckConstraint(check_in("event_type", SecurityEventType), name="event_type"),
        CheckConstraint(check_in("severity", Severity), name="severity"),
    )

    org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    severity: Mapped[str] = mapped_column(String(10), nullable=False)
    source: Mapped[str] = mapped_column(String(60), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SecurityEventImmutableError(RuntimeError):
    """A programming error: code tried to change or remove a security event."""


@event.listens_for(Session, "before_flush")
def _refuse_changed_events(session: Session, _: UOWTransaction, __: object) -> None:
    for obj in session.deleted:
        if isinstance(obj, SecurityEvent):
            raise SecurityEventImmutableError("security_events rows cannot be deleted")
    for obj in session.dirty:
        if isinstance(obj, SecurityEvent) and session.is_modified(obj):
            raise SecurityEventImmutableError("security_events rows cannot be updated")


@event.listens_for(Session, "do_orm_execute")
def _refuse_bulk_event_changes(state: ORMExecuteState) -> None:
    if not (state.is_update or state.is_delete):
        return
    table = getattr(state.statement, "table", None)
    if getattr(table, "name", None) == SecurityEvent.__tablename__:
        raise SecurityEventImmutableError("security_events rows cannot be updated or deleted")
