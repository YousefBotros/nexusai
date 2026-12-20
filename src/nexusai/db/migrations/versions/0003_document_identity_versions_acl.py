"""Document identity, ingestion versions, ingestion jobs, supersession edges and grants.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03 10:00:00

Safety rules for this migration (see ADR-0006 / ADR-0012 and docs/plan-amendments.md):
  * Upgrade refuses to run if `documents` has any rows or any foreign key references it.
    Phase 1 never wrote documents, so the guard passes on the current database.
  * `DROP TABLE` uses the default behaviour, so dependents block it (no cascading drop). Dependents would block it.
  * Downgrade refuses to run if any row exists in the Phase 2 tables, so no data is dropped
    silently. It then restores the Phase 1 `documents` table exactly as migration 0001 created it.
  * Literal values only: this file must not import application code.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql")
NOW = sa.text("now()")


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
    ]


def _guard_upgrade(bind: sa.Connection) -> None:
    rows = bind.execute(sa.text("SELECT count(*) FROM documents")).scalar_one()
    if rows:
        raise RuntimeError(
            f"Refusing to upgrade: documents has {rows} row(s). Migrate data explicitly first."
        )
    dependents = bind.execute(
        sa.text(
            "SELECT conrelid::regclass::text, conname FROM pg_constraint "
            "WHERE contype = 'f' AND confrelid = 'documents'::regclass"
        )
    ).all()
    if dependents:
        raise RuntimeError(f"Refusing to drop documents: referenced by {list(dependents)}")


def _guard_downgrade(bind: sa.Connection) -> None:
    for table in (
        "document_acl",
        "document_supersessions",
        "ingestion_jobs",
        "document_versions",
        "documents",
    ):
        rows = bind.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()
        if rows:
            raise RuntimeError(f"Refusing to downgrade: {table} has {rows} row(s).")


def upgrade() -> None:
    _guard_upgrade(op.get_bind())
    op.drop_table("documents")  # RESTRICT (default): fails if anything still depends on it

    op.create_table(
        "documents",
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("uploaded_by", sa.Uuid(), nullable=True),
        sa.Column("external_id", sa.String(length=32), nullable=False),
        sa.Column("embedded_document_id", sa.String(length=64), nullable=True),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("document_type", sa.String(length=64), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("language", sa.String(length=16), nullable=True),
        sa.Column("declared_version", sa.String(length=64), nullable=True),
        sa.Column("effective_date", sa.Date(), nullable=True),
        sa.Column("expiration_date", sa.Date(), nullable=True),
        sa.Column("classification", sa.String(length=20), nullable=False),
        sa.Column("classification_as_stated", sa.Text(), nullable=True),
        sa.Column("access_level", sa.String(length=32), nullable=False),
        sa.Column("access_as_stated", sa.Text(), nullable=True),
        sa.Column("lifecycle_status", sa.String(length=20), nullable=False),
        sa.Column("unresolved_supersession_refs", JSON_TYPE, nullable=False),
        sa.Column("manifest_snapshot", JSON_TYPE, nullable=False),
        sa.CheckConstraint(
            "classification IN ('PUBLIC', 'INTERNAL', 'CONFIDENTIAL', 'RESTRICTED')",
            name="classification",
        ),
        sa.CheckConstraint(
            "access_level IN ('ALL_EMPLOYEES', 'PUBLIC', 'ROLE_RESTRICTED', "
            "'NAMED_RESTRICTED', 'NEEDS_REVIEW')",
            name="access_level",
        ),
        sa.CheckConstraint(
            "lifecycle_status IN ('CURRENT', 'UNDETERMINED', 'SUPERSEDED', 'DRAFT')",
            name="lifecycle_status",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_documents_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "department_id"],
            ["departments.org_id", "departments.id"],
            name="fk_documents_org_department",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "uploaded_by"],
            ["users.org_id", "users.id"],
            name="fk_documents_org_uploader",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_documents"),
        sa.UniqueConstraint("org_id", "id", name="uq_documents_org_id_id"),
        sa.UniqueConstraint("org_id", "external_id", name="uq_documents_org_id_external_id"),
    )
    op.create_index("ix_documents_org_id", "documents", ["org_id"], unique=False)
    op.create_index(
        "ix_documents_org_id_department_id", "documents", ["org_id", "department_id"], unique=False
    )

    op.create_table(
        "document_versions",
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("declared_label", sa.String(length=64), nullable=True),
        sa.Column("ingestion_status", sa.String(length=20), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False),
        sa.Column("filename", sa.String(length=300), nullable=False),
        sa.Column("relative_path", sa.String(length=500), nullable=True),
        sa.Column("storage_key", sa.String(length=500), nullable=True),
        sa.Column("file_type", sa.String(length=8), nullable=False),
        sa.Column("content_type", sa.String(length=150), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("security_flags", JSON_TYPE, nullable=False),
        sa.Column("injection_patterns_matched", JSON_TYPE, nullable=False),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("version_number >= 1", name="version_number"),
        sa.CheckConstraint(
            "ingestion_status IN ('QUEUED', 'PROCESSING', 'READY', 'FAILED', 'RETIRED')",
            name="ingestion_status",
        ),
        sa.CheckConstraint("file_type IN ('PDF', 'DOCX', 'TXT', 'CSV')", name="file_type"),
        sa.CheckConstraint("size_bytes >= 0", name="size_bytes"),
        sa.CheckConstraint("length(content_sha256) = 64", name="content_sha256_length"),
        sa.CheckConstraint(
            "NOT is_current OR ingestion_status = 'READY'",
            name="current_is_ready",
        ),
        sa.CheckConstraint(
            "ingestion_status <> 'RETIRED' OR NOT is_current",
            name="retired_not_current",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "document_id"],
            ["documents.org_id", "documents.id"],
            name="fk_document_versions_org_document",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_document_versions_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_versions"),
        sa.UniqueConstraint("org_id", "id", name="uq_document_versions_org_id_id"),
        sa.UniqueConstraint("document_id", "version_number", name="uq_document_versions_number"),
    )
    op.create_index("ix_document_versions_org_id", "document_versions", ["org_id"], unique=False)
    op.create_index(
        "uq_document_versions_one_current",
        "document_versions",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text("is_current"),
        sqlite_where=sa.text("is_current"),
    )
    op.create_index(
        "uq_document_versions_current_content",
        "document_versions",
        ["org_id", "content_sha256"],
        unique=True,
        postgresql_where=sa.text("is_current"),
        sqlite_where=sa.text("is_current"),
    )

    op.create_table(
        "ingestion_jobs",
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.Column("document_version_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("stage", sa.String(length=40), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("lease_owner", sa.String(length=100), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')",
            name="status",
        ),
        sa.CheckConstraint("attempts >= 0", name="attempts"),
        sa.CheckConstraint("max_attempts >= 1", name="max_attempts"),
        sa.ForeignKeyConstraint(
            ["org_id", "document_version_id"],
            ["document_versions.org_id", "document_versions.id"],
            name="fk_ingestion_jobs_org_version",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_ingestion_jobs_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_ingestion_jobs"),
        sa.UniqueConstraint("org_id", "id", name="uq_ingestion_jobs_org_id_id"),
    )
    op.create_index("ix_ingestion_jobs_org_id", "ingestion_jobs", ["org_id"], unique=False)
    op.create_index(
        "uq_ingestion_jobs_one_active_per_version",
        "ingestion_jobs",
        ["document_version_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('QUEUED', 'RUNNING')"),
        sqlite_where=sa.text("status IN ('QUEUED', 'RUNNING')"),
    )
    op.create_index(
        "ix_ingestion_jobs_status_lease", "ingestion_jobs", ["status", "lease_expires_at"]
    )

    op.create_table(
        "document_supersessions",
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.Column("older_document_id", sa.Uuid(), nullable=False),
        sa.Column("newer_document_id", sa.Uuid(), nullable=False),
        sa.Column("relationship_status", sa.String(length=16), nullable=False),
        sa.Column("basis", sa.String(length=64), nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.CheckConstraint("older_document_id <> newer_document_id", name="not_self"),
        sa.CheckConstraint(
            "relationship_status IN ('PROPOSED', 'CONFIRMED')",
            name="relationship_status",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "older_document_id"],
            ["documents.org_id", "documents.id"],
            name="fk_supersessions_org_older",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "newer_document_id"],
            ["documents.org_id", "documents.id"],
            name="fk_supersessions_org_newer",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "decided_by"],
            ["users.org_id", "users.id"],
            name="fk_supersessions_org_decided_by",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_document_supersessions_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_supersessions"),
        sa.UniqueConstraint("org_id", "id", name="uq_document_supersessions_org_id_id"),
        sa.UniqueConstraint(
            "org_id", "older_document_id", "newer_document_id", name="uq_supersessions_pair"
        ),
    )
    op.create_index(
        "ix_document_supersessions_org_id", "document_supersessions", ["org_id"], unique=False
    )
    op.create_index(
        "uq_supersessions_one_confirmed_per_older",
        "document_supersessions",
        ["org_id", "older_document_id"],
        unique=True,
        postgresql_where=sa.text("relationship_status = 'CONFIRMED'"),
        sqlite_where=sa.text("relationship_status = 'CONFIRMED'"),
    )

    op.create_table(
        "document_acl",
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("grant_scope", sa.String(length=20), nullable=False),
        sa.Column("principal_role", sa.String(length=20), nullable=True),
        sa.Column("principal_department_id", sa.Uuid(), nullable=True),
        sa.Column("principal_user_id", sa.Uuid(), nullable=True),
        sa.Column("granted_by", sa.Uuid(), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.Uuid(), nullable=True),
        sa.Column("revoke_reason", sa.String(length=500), nullable=True),
        sa.CheckConstraint("grant_scope IN ('DEPARTMENT', 'ORGANIZATION')", name="grant_scope"),
        sa.CheckConstraint(
            "principal_role IN ('employee', 'manager', 'dept_admin', 'org_admin', 'auditor')",
            name="principal_role",
        ),
        sa.CheckConstraint(
            "(CASE WHEN principal_role IS NULL THEN 0 ELSE 1 END"
            " + CASE WHEN principal_department_id IS NULL THEN 0 ELSE 1 END"
            " + CASE WHEN principal_user_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="exactly_one_principal",
        ),
        sa.CheckConstraint(
            "principal_role IS NOT NULL OR grant_scope = 'DEPARTMENT'",
            name="scope_requires_role",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "document_id"],
            ["documents.org_id", "documents.id"],
            name="fk_document_acl_org_document",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "principal_department_id"],
            ["departments.org_id", "departments.id"],
            name="fk_document_acl_org_department",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "principal_user_id"],
            ["users.org_id", "users.id"],
            name="fk_document_acl_org_user",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "granted_by"],
            ["users.org_id", "users.id"],
            name="fk_document_acl_org_granted_by",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "revoked_by"],
            ["users.org_id", "users.id"],
            name="fk_document_acl_org_revoked_by",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_document_acl_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_acl"),
        sa.UniqueConstraint("org_id", "id", name="uq_document_acl_org_id_id"),
    )
    op.create_index("ix_document_acl_org_id", "document_acl", ["org_id"], unique=False)
    op.create_index(
        "uq_document_acl_active_role",
        "document_acl",
        ["org_id", "document_id", "principal_role", "grant_scope"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL AND principal_role IS NOT NULL"),
        sqlite_where=sa.text("revoked_at IS NULL AND principal_role IS NOT NULL"),
    )
    op.create_index(
        "uq_document_acl_active_department",
        "document_acl",
        ["org_id", "document_id", "principal_department_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL AND principal_department_id IS NOT NULL"),
        sqlite_where=sa.text("revoked_at IS NULL AND principal_department_id IS NOT NULL"),
    )
    op.create_index(
        "uq_document_acl_active_user",
        "document_acl",
        ["org_id", "document_id", "principal_user_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL AND principal_user_id IS NOT NULL"),
        sqlite_where=sa.text("revoked_at IS NULL AND principal_user_id IS NOT NULL"),
    )
    op.create_index(
        "ix_document_acl_active_by_document",
        "document_acl",
        ["org_id", "document_id"],
        unique=False,
        postgresql_where=sa.text("revoked_at IS NULL"),
        sqlite_where=sa.text("revoked_at IS NULL"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    _guard_downgrade(bind)
    op.drop_index("ix_document_acl_active_by_document", table_name="document_acl")
    op.drop_index("uq_document_acl_active_user", table_name="document_acl")
    op.drop_index("uq_document_acl_active_department", table_name="document_acl")
    op.drop_index("uq_document_acl_active_role", table_name="document_acl")
    op.drop_index("ix_document_acl_org_id", table_name="document_acl")
    op.drop_table("document_acl")
    op.drop_index("uq_supersessions_one_confirmed_per_older", table_name="document_supersessions")
    op.drop_index("ix_document_supersessions_org_id", table_name="document_supersessions")
    op.drop_table("document_supersessions")
    op.drop_index("ix_ingestion_jobs_status_lease", table_name="ingestion_jobs")
    op.drop_index("uq_ingestion_jobs_one_active_per_version", table_name="ingestion_jobs")
    op.drop_index("ix_ingestion_jobs_org_id", table_name="ingestion_jobs")
    op.drop_table("ingestion_jobs")
    op.drop_index("uq_document_versions_current_content", table_name="document_versions")
    op.drop_index("uq_document_versions_one_current", table_name="document_versions")
    op.drop_index("ix_document_versions_org_id", table_name="document_versions")
    op.drop_table("document_versions")
    op.drop_index("ix_documents_org_id_department_id", table_name="documents")
    op.drop_index("ix_documents_org_id", table_name="documents")
    op.drop_table("documents")

    # Restore the Phase 1 documents table exactly as migration 0001 created it.
    op.create_table(
        "documents",
        sa.Column("department_id", sa.Uuid(), nullable=True),
        sa.Column("uploaded_by", sa.Uuid(), nullable=True),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("filename", sa.String(length=300), nullable=False),
        sa.Column("content_type", sa.String(length=150), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_version", sa.Integer(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ["org_id", "department_id"],
            ["departments.org_id", "departments.id"],
            name="fk_documents_org_department",
        ),
        sa.ForeignKeyConstraint(
            ["org_id", "uploaded_by"],
            ["users.org_id", "users.id"],
            name="fk_documents_org_uploader",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_documents_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_documents"),
    )
    op.create_index("ix_documents_org_id", "documents", ["org_id"], unique=False)
    op.create_index("ix_documents_org_id_sha256", "documents", ["org_id", "sha256"], unique=False)
