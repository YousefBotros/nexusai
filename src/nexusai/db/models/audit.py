import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.db.base import Base, JSONType, UUIDPkMixin


class AuditLog(UUIDPkMixin, Base):
    """Append-only. `org_id` is nullable only for events with no known tenant
    (e.g. a failed login for an unknown email). Rows are never updated; the
    repository exposes `add` only. A DB-level guard (trigger) comes in Phase 5."""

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
