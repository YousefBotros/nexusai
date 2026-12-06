import datetime as dt
import uuid

from pydantic import BaseModel, ConfigDict, Field

from nexusai.core.constants import AccessLevel, LifecycleStatus
from nexusai.services.documents import DocumentView, VersionView


class VersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version_number: int
    declared_label: str | None
    ingestion_status: str
    is_current: bool
    filename: str
    file_type: str
    size_bytes: int
    created_at: dt.datetime
    indexed_at: dt.datetime | None

    @classmethod
    def from_view(cls, view: VersionView) -> "VersionOut":
        return cls.model_validate(view, from_attributes=True)


class DocumentSummaryOut(BaseModel):
    id: uuid.UUID
    external_id: str
    title: str
    document_type: str
    classification: str
    access_level: str
    lifecycle_status: str
    department_id: uuid.UUID
    created_at: dt.datetime
    latest_version: VersionOut | None

    @classmethod
    def from_view(cls, view: DocumentView) -> "DocumentSummaryOut":
        doc = view.document
        latest = view.versions[-1] if view.versions else None
        return cls(
            id=doc.id,
            external_id=doc.external_id,
            title=doc.title,
            document_type=doc.document_type,
            classification=doc.classification,
            access_level=doc.access_level,
            lifecycle_status=doc.lifecycle_status,
            department_id=doc.department_id,
            created_at=doc.created_at,
            latest_version=VersionOut.from_view(latest) if latest else None,
        )


class DocumentDetailOut(DocumentSummaryOut):
    description: str | None
    language: str | None
    declared_version: str | None
    effective_date: dt.date | None
    expiration_date: dt.date | None
    versions: list[VersionOut]

    @classmethod
    def from_view(cls, view: DocumentView) -> "DocumentDetailOut":
        doc = view.document
        summary = DocumentSummaryOut.from_view(view).model_dump()
        return cls(
            **summary,
            description=doc.description,
            language=doc.language,
            declared_version=doc.declared_version,
            effective_date=doc.effective_date,
            expiration_date=doc.expiration_date,
            versions=[VersionOut.from_view(v) for v in view.versions],
        )


class ClassificationIn(BaseModel):
    access_level: AccessLevel
    lifecycle_status: LifecycleStatus
    reason: str = Field(min_length=1, max_length=500)


class IngestionStatusOut(BaseModel):
    id: uuid.UUID
    document_version_id: uuid.UUID
    status: str
    stage: str | None
    attempts: int
    max_attempts: int
    last_error: str | None
    next_retry_at: dt.datetime | None
    created_at: dt.datetime
    started_at: dt.datetime | None
    finished_at: dt.datetime | None
