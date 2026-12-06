"""Document identity, ingestion history, ingestion jobs and supersession edges.

Four concepts, deliberately kept separate (see ADR-0006):
  documents               stable identity from the manifest (one row per manifest record)
  document_versions       ingestion history: one row per uploaded or updated file
  ingestion_jobs          queued work that processes one version
  document_supersessions  relationships BETWEEN documents, independent of versions
"""

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from nexusai.core.constants import (
    AccessLevel,
    Classification,
    FileType,
    IngestionStatus,
    JobStatus,
    LifecycleStatus,
    SupersessionStatus,
)
from nexusai.db.base import JSONType, TenantModel, check_in, partial


class Document(TenantModel):
    """One manifest record. Lifecycle lives here; ingestion state lives on versions."""

    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_documents_org_id_id"),
        UniqueConstraint("org_id", "external_id", name="uq_documents_org_id_external_id"),
        ForeignKeyConstraint(
            ["org_id", "department_id"],
            ["departments.org_id", "departments.id"],
            name="fk_documents_org_department",
        ),
        ForeignKeyConstraint(
            ["org_id", "uploaded_by"],
            ["users.org_id", "users.id"],
            name="fk_documents_org_uploader",
        ),
        CheckConstraint(check_in("classification", Classification), name="classification"),
        CheckConstraint(check_in("access_level", AccessLevel), name="access_level"),
        CheckConstraint(check_in("lifecycle_status", LifecycleStatus), name="lifecycle_status"),
        Index("ix_documents_org_id_department_id", "org_id", "department_id"),
    )

    department_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    external_id: Mapped[str] = mapped_column(String(32), nullable=False)  # e.g. ACB-HR-001
    embedded_document_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    document_type: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    declared_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effective_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    expiration_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    classification: Mapped[str] = mapped_column(String(20), nullable=False)
    classification_as_stated: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_level: Mapped[str] = mapped_column(String(32), nullable=False)
    access_as_stated: Mapped[str | None] = mapped_column(Text, nullable=True)
    lifecycle_status: Mapped[str] = mapped_column(String(20), nullable=False)
    # Raw supersession text that could not be resolved to a document. Never an edge.
    unresolved_supersession_refs: Mapped[list[Any]] = mapped_column(
        JSONType, default=list, nullable=False
    )
    # Lossless copy of every manifest field as received (requirement A).
    manifest_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)


class DocumentVersion(TenantModel):
    """One ingested file for a document. Only one READY version is current at a time."""

    __tablename__ = "document_versions"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_document_versions_org_id_id"),
        ForeignKeyConstraint(
            ["org_id", "document_id"],
            ["documents.org_id", "documents.id"],
            name="fk_document_versions_org_document",
        ),
        UniqueConstraint("document_id", "version_number", name="uq_document_versions_number"),
        CheckConstraint("version_number >= 1", name="version_number"),
        CheckConstraint(check_in("ingestion_status", IngestionStatus), name="ingestion_status"),
        CheckConstraint(check_in("file_type", FileType), name="file_type"),
        CheckConstraint("size_bytes >= 0", name="size_bytes"),
        CheckConstraint("length(content_sha256) = 64", name="content_sha256_length"),
        # Only a READY version may be current; a retired version is never current.
        CheckConstraint("NOT is_current OR ingestion_status = 'READY'", name="current_is_ready"),
        CheckConstraint(
            "ingestion_status <> 'RETIRED' OR NOT is_current", name="retired_not_current"
        ),
        Index(
            "uq_document_versions_one_current",
            "document_id",
            unique=True,
            **partial("is_current"),
        ),
        Index(
            "uq_document_versions_current_content",
            "org_id",
            "content_sha256",
            unique=True,
            **partial("is_current"),
        ),
        # Task 5: no two in-flight or ready versions in one organization may share content.
        # A FAILED or RETIRED version does not block re-upload of the same bytes.
        Index(
            "uq_document_versions_active_content",
            "org_id",
            "content_sha256",
            unique=True,
            **partial("ingestion_status IN ('QUEUED', 'PROCESSING', 'READY')"),
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    declared_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ingestion_status: Mapped[str] = mapped_column(String(20), nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    filename: Mapped[str] = mapped_column(String(300), nullable=False)
    relative_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    storage_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    file_type: Mapped[str] = mapped_column(String(8), nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(150), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    security_flags: Mapped[list[Any]] = mapped_column(JSONType, default=list, nullable=False)
    injection_patterns_matched: Mapped[list[Any]] = mapped_column(
        JSONType, default=list, nullable=False
    )
    indexed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IngestionJob(TenantModel):
    """A unit of ingestion work. A lease lets another worker reclaim it after a crash."""

    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_ingestion_jobs_org_id_id"),
        ForeignKeyConstraint(
            ["org_id", "document_version_id"],
            ["document_versions.org_id", "document_versions.id"],
            name="fk_ingestion_jobs_org_version",
        ),
        CheckConstraint(check_in("status", JobStatus), name="status"),
        CheckConstraint("attempts >= 0", name="attempts"),
        CheckConstraint("max_attempts >= 1", name="max_attempts"),
        Index(
            "uq_ingestion_jobs_one_active_per_version",
            "document_version_id",
            unique=True,
            **partial("status IN ('QUEUED', 'RUNNING')"),
        ),
        Index("ix_ingestion_jobs_status_lease", "status", "lease_expires_at"),
        Index("ix_ingestion_jobs_status_next_retry", "status", "next_retry_at"),
    )

    document_version_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    stage: Mapped[str | None] = mapped_column(String(40), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(100), nullable=True)
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Database-controlled retry eligibility (Task 12). Dispatch waits until this time.
    next_retry_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DocumentSupersession(TenantModel):
    """`older` is superseded by `newer`. Edges connect documents, never versions."""

    __tablename__ = "document_supersessions"
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_document_supersessions_org_id_id"),
        UniqueConstraint(
            "org_id", "older_document_id", "newer_document_id", name="uq_supersessions_pair"
        ),
        ForeignKeyConstraint(
            ["org_id", "older_document_id"],
            ["documents.org_id", "documents.id"],
            name="fk_supersessions_org_older",
        ),
        ForeignKeyConstraint(
            ["org_id", "newer_document_id"],
            ["documents.org_id", "documents.id"],
            name="fk_supersessions_org_newer",
        ),
        ForeignKeyConstraint(
            ["org_id", "decided_by"],
            ["users.org_id", "users.id"],
            name="fk_supersessions_org_decided_by",
        ),
        CheckConstraint("older_document_id <> newer_document_id", name="not_self"),
        CheckConstraint(
            check_in("relationship_status", SupersessionStatus), name="relationship_status"
        ),
        # A document can have at most one CONFIRMED successor. PROPOSED edges don't count.
        Index(
            "uq_supersessions_one_confirmed_per_older",
            "org_id",
            "older_document_id",
            unique=True,
            **partial("relationship_status = 'CONFIRMED'"),
        ),
    )

    older_document_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    newer_document_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    relationship_status: Mapped[str] = mapped_column(String(16), nullable=False)
    basis: Mapped[str] = mapped_column(String(64), nullable=False)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
