"""Explicit document grants. Authoritative in Postgres; never mirrored into Qdrant (ADR-0012)."""

import datetime as dt
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.core.constants import GrantScope, RoleName
from nexusai.db.base import TenantModel, check_in, partial


class DocumentAcl(TenantModel):
    """One grant to exactly one principal. Revocation sets `revoked_at`; rows are kept."""

    __tablename__ = "document_acl"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_document_acl_org_id_id"),
        ForeignKeyConstraint(
            ["org_id", "document_id"],
            ["documents.org_id", "documents.id"],
            name="fk_document_acl_org_document",
        ),
        ForeignKeyConstraint(
            ["org_id", "principal_department_id"],
            ["departments.org_id", "departments.id"],
            name="fk_document_acl_org_department",
        ),
        ForeignKeyConstraint(
            ["org_id", "principal_user_id"],
            ["users.org_id", "users.id"],
            name="fk_document_acl_org_user",
        ),
        ForeignKeyConstraint(
            ["org_id", "granted_by"],
            ["users.org_id", "users.id"],
            name="fk_document_acl_org_granted_by",
        ),
        ForeignKeyConstraint(
            ["org_id", "revoked_by"],
            ["users.org_id", "users.id"],
            name="fk_document_acl_org_revoked_by",
        ),
        CheckConstraint(check_in("grant_scope", GrantScope), name="grant_scope"),
        CheckConstraint(check_in("principal_role", RoleName), name="principal_role"),
        # Exactly one principal per grant.
        CheckConstraint(
            "(CASE WHEN principal_role IS NULL THEN 0 ELSE 1 END"
            " + CASE WHEN principal_department_id IS NULL THEN 0 ELSE 1 END"
            " + CASE WHEN principal_user_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="exactly_one_principal",
        ),
        # Organization-wide scope exists only for role grants, and only when explicit.
        CheckConstraint(
            "principal_role IS NOT NULL OR grant_scope = 'DEPARTMENT'",
            name="scope_requires_role",
        ),
        Index(
            "uq_document_acl_active_role",
            "org_id",
            "document_id",
            "principal_role",
            "grant_scope",
            unique=True,
            **partial("revoked_at IS NULL AND principal_role IS NOT NULL"),
        ),
        Index(
            "uq_document_acl_active_department",
            "org_id",
            "document_id",
            "principal_department_id",
            unique=True,
            **partial("revoked_at IS NULL AND principal_department_id IS NOT NULL"),
        ),
        Index(
            "uq_document_acl_active_user",
            "org_id",
            "document_id",
            "principal_user_id",
            unique=True,
            **partial("revoked_at IS NULL AND principal_user_id IS NOT NULL"),
        ),
        Index(
            "ix_document_acl_active_by_document",
            "org_id",
            "document_id",
            **partial("revoked_at IS NULL"),
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    grant_scope: Mapped[str] = mapped_column(String(20), nullable=False)
    principal_role: Mapped[str | None] = mapped_column(String(20), nullable=True)
    principal_department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    principal_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    granted_by: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    granted_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
