import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid, event, func
from sqlalchemy.orm import Mapped, ORMExecuteState, Session, UOWTransaction, mapped_column

from nexusai.db.base import Base, JSONType, UUIDPkMixin


class AuditLog(UUIDPkMixin, Base):
    """Append-only. `org_id` is nullable only for events with no known tenant
    (e.g. a failed login for an unknown email). The ORM refuses to update or delete a row,
    whether through a loaded object or a bulk statement (P5-05, guards below). Deleting an
    organization still sets `org_id` to NULL at the database level, so its trail survives."""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_org_id_created_at", "org_id", "created_at"),)

    org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    resource_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AuditLogImmutableError(RuntimeError):
    """A programming error: code tried to change or remove an audit record."""


@event.listens_for(Session, "before_flush")
def _refuse_changed_audit_rows(session: Session, _: UOWTransaction, __: object) -> None:
    for obj in session.deleted:
        if isinstance(obj, AuditLog):
            raise AuditLogImmutableError("audit_logs rows cannot be deleted")
    for obj in session.dirty:
        if isinstance(obj, AuditLog) and session.is_modified(obj):
            raise AuditLogImmutableError("audit_logs rows cannot be updated")


@event.listens_for(Session, "do_orm_execute")
def _refuse_bulk_audit_changes(state: ORMExecuteState) -> None:
    if not (state.is_update or state.is_delete):
        return
    table = getattr(state.statement, "table", None)
    if getattr(table, "name", None) == AuditLog.__tablename__:
        raise AuditLogImmutableError("audit_logs rows cannot be updated or deleted")
