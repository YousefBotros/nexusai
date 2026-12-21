"""Document upload, versions, metadata views and classification (Phase 2, Task 5).

Authorization model (temporary until Phase 5 RBAC; recorded in docs/plan-amendments.md):
  * org_admin: upload, add versions, list, read metadata and classify, across the organization.
  * dept_admin: upload, add versions, list and read metadata within their own department.
  * Anyone else: no access to document endpoints.
  * Content is never served by these services. Only metadata is returned.

Roles are read from PostgreSQL on every request, not from the token, so a role change applies
at once. Visibility failures return 404 so that another department's documents are not revealed.

Ordering for every write that stores a file: store, validate, then commit the rows in one
transaction. If anything fails after the file is stored, the file is deleted before the error
propagates. A crash between store and commit leaves an orphan; the Task 9 sweep removes those.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import BinaryIO

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.config import Settings
from nexusai.core.constants import (
    AccessLevel,
    Classification,
    IngestionStatus,
    JobStatus,
    LifecycleStatus,
    Permission,
    RoleName,
)
from nexusai.core.exceptions import (
    AuthenticationError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from nexusai.core.logging import request_id_ctx
from nexusai.core.pagination import Page, PageParams
from nexusai.db.models.access import DocumentAcl
from nexusai.db.models.audit import AuditLog
from nexusai.db.models.document import (
    Document,
    DocumentSupersession,
    DocumentVersion,
    IngestionJob,
)
from nexusai.db.models.failed_task import FailedTaskResolution
from nexusai.db.repositories.department import DepartmentRepository
from nexusai.db.repositories.document import DocumentRepository, DocumentVersionRepository
from nexusai.db.repositories.unscoped import LoginLookupRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.ingestion.errors import FileTooLargeError
from nexusai.ingestion.limits import (
    UploadLimits,
    check_magic,
    file_type_for,
    inspect_docx_archive,
    sanitize_filename,
)
from nexusai.security.principal import Principal
from nexusai.services.classification import ClassificationChange, plan_change
from nexusai.services.failed_tasks import close_open, requeue_failed_job
from nexusai.storage.base import ObjectStorage, ObjectTooLargeError, StoredObject

# A content hash blocks a new version while any of these holds for some version in the org.
ACTIVE_STATUSES = (
    IngestionStatus.QUEUED.value,
    IngestionStatus.PROCESSING.value,
    IngestionStatus.READY.value,
)


@dataclass(frozen=True)
class Actor:
    user_id: uuid.UUID
    org_id: uuid.UUID
    department_id: uuid.UUID | None
    roles: frozenset[str]
    permissions: frozenset[str] = frozenset()

    def can(self, permission: str) -> bool:
        return permission in self.permissions

    @property
    def is_org_admin(self) -> bool:
        return RoleName.ORG_ADMIN.value in self.roles

    @property
    def is_dept_admin(self) -> bool:
        return RoleName.DEPT_ADMIN.value in self.roles


async def load_actor(session: AsyncSession, principal: Principal) -> Actor:
    """Re-read the caller's department and roles from PostgreSQL."""
    actor = await find_actor(session, org_id=principal.org_id, user_id=principal.user_id)
    if actor is None:
        raise AuthenticationError("Invalid or expired token")
    return actor


async def find_actor(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> Actor | None:
    """The active user's department and roles from PostgreSQL, or None if they can no longer act
    (deactivated user or organization). Used where there is no token, e.g. a resumed agent run."""
    user = await LoginLookupRepository(session).get_active_user(user_id, org_id)
    if user is None:
        return None
    users = UserRepository(session, user.org_id)
    roles = (await users.roles_by_user_ids([user.id])).get(user.id, [])
    return Actor(
        user_id=user.id,
        org_id=user.org_id,
        department_id=user.department_id,
        roles=frozenset(roles),
        permissions=await users.permissions_of(user.id),
    )


# The permission says whether; the role says how far: org_admin across the organization,
# dept_admin within their own department (AMD-033, replacing AMD-013).
def may_upload(actor: Actor, department_id: uuid.UUID) -> bool:
    if not actor.can(Permission.DOCUMENTS_WRITE):
        return False
    if actor.is_org_admin:
        return True
    return actor.is_dept_admin and actor.department_id == department_id


def may_read_metadata(actor: Actor, document: Document) -> bool:
    if not actor.can(Permission.DOCUMENTS_WRITE):
        return False
    if actor.is_org_admin:
        return document.org_id == actor.org_id
    return actor.is_dept_admin and actor.department_id == document.department_id


def may_classify(actor: Actor) -> bool:
    return actor.can(Permission.DOCUMENTS_CLASSIFY)


def limits_from_settings(settings: Settings) -> UploadLimits:
    return UploadLimits(
        max_bytes=settings.max_upload_bytes,
        max_zip_entries=settings.max_zip_entries,
        max_zip_uncompressed_bytes=settings.max_zip_uncompressed_bytes,
        max_zip_ratio=settings.max_zip_ratio,
    )


@dataclass(frozen=True)
class VersionView:
    id: uuid.UUID
    version_number: int
    declared_label: str | None
    ingestion_status: str
    is_current: bool
    filename: str
    file_type: str
    size_bytes: int
    created_at: datetime
    indexed_at: datetime | None


@dataclass(frozen=True)
class DocumentView:
    document: Document
    versions: list[VersionView] = field(default_factory=list)


@dataclass(frozen=True)
class IngestionJobView:
    id: uuid.UUID
    document_version_id: uuid.UUID
    status: str
    stage: str | None
    attempts: int
    max_attempts: int
    last_error: str | None
    next_retry_at: datetime | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


def _version_view(version: DocumentVersion) -> VersionView:
    return VersionView(
        id=version.id,
        version_number=version.version_number,
        declared_label=version.declared_label,
        ingestion_status=version.ingestion_status,
        is_current=version.is_current,
        filename=version.filename,
        file_type=version.file_type,
        size_bytes=version.size_bytes,
        created_at=version.created_at,
        indexed_at=version.indexed_at,
    )


def _store_upload(
    storage: ObjectStorage,
    org_id: uuid.UUID,
    source: BinaryIO,
    raw_filename: str,
    limits: UploadLimits,
) -> tuple[str, StoredObject]:
    """Sanitize the name, store the bytes, and run the cheap checks. Deletes on failure."""
    filename = sanitize_filename(raw_filename)
    file_type = file_type_for(filename)
    try:
        stored = storage.write(org_id, source, max_bytes=limits.max_bytes)
    except ObjectTooLargeError as exc:
        raise FileTooLargeError(f"file exceeds {limits.max_bytes} bytes") from exc
    try:
        with storage.open(stored.key) as handle:
            head = handle.read(1024)
            check_magic(file_type, head)
            if file_type.value == "DOCX":
                handle.seek(0)
                inspect_docx_archive(handle, limits)
    except BaseException:
        storage.delete(stored.key)
        raise
    return filename, stored


async def _reject_active_duplicate(
    session: AsyncSession, actor: Actor, content_sha256: str
) -> None:
    """409 for content already active in this organization. The existing ID is returned only
    to callers who may read that document's metadata."""
    existing = (
        await session.scalars(
            select(DocumentVersion).where(
                DocumentVersion.org_id == actor.org_id,
                DocumentVersion.content_sha256 == content_sha256,
                DocumentVersion.ingestion_status.in_(ACTIVE_STATUSES),
            )
        )
    ).first()
    if existing is None:
        return
    document = await DocumentRepository(session, actor.org_id).get(existing.document_id)
    if document is not None and may_read_metadata(actor, document):
        raise ConflictError(
            "identical content already exists in this organization",
            details={"existing_document_id": str(document.id)},
        )
    raise ConflictError("identical content already exists in this organization")


def _queued_version(
    org_id: uuid.UUID,
    document_id: uuid.UUID,
    version_number: int,
    filename: str,
    file_type: str,
    content_type: str | None,
    stored: StoredObject,
    max_attempts: int,
    declared_label: str | None = None,
) -> tuple[DocumentVersion, IngestionJob]:
    version_id = uuid.uuid4()
    version = DocumentVersion(
        id=version_id,
        org_id=org_id,
        document_id=document_id,
        version_number=version_number,
        declared_label=declared_label,
        ingestion_status=IngestionStatus.QUEUED.value,
        is_current=False,
        filename=filename,
        file_type=file_type,
        content_type=content_type,
        size_bytes=stored.size_bytes,
        content_sha256=stored.sha256,
        storage_key=stored.key,
        security_flags=[],
        injection_patterns_matched=[],
    )
    job = IngestionJob(
        id=uuid.uuid4(),
        org_id=org_id,
        document_version_id=version_id,
        status=JobStatus.QUEUED.value,
        max_attempts=max_attempts,
        attempts=0,
    )
    return version, job


def is_unique_violation(exc: IntegrityError) -> bool:
    """True only for unique/duplicate-key violations, on either driver."""
    original = exc.orig
    if original is None:
        return False
    if type(original).__name__ == "UniqueViolationError":  # asyncpg
        return True
    text = str(original).lower()
    return "unique constraint" in text or "duplicate key" in text


def _new_external_id() -> str:
    return f"UPL-{uuid.uuid4().hex[:16].upper()}"


async def create_document(
    session: AsyncSession,
    storage: ObjectStorage,
    limits: UploadLimits,
    actor: Actor,
    *,
    source: BinaryIO,
    raw_filename: str,
    content_type: str | None,
    department_id: uuid.UUID,
    classification: Classification,
    document_type: str,
    title: str | None,
    max_attempts: int,
    description: str | None = None,
    language: str | None = None,
    declared_version: str | None = None,
    effective_date: date | None = None,
    expiration_date: date | None = None,
) -> DocumentView:
    """New document. Defaults: NEEDS_REVIEW access and UNDETERMINED lifecycle, so nothing is
    searchable until an explicit classification and an indexed current version exist."""
    if not may_upload(actor, department_id):
        raise PermissionDeniedError("you may not upload to this department")
    department = await DepartmentRepository(session, actor.org_id).require(department_id)

    filename, stored = _store_upload(storage, actor.org_id, source, raw_filename, limits)
    try:
        await _reject_active_duplicate(session, actor, stored.sha256)
        document = Document(
            id=uuid.uuid4(),
            org_id=actor.org_id,
            department_id=department.id,
            uploaded_by=actor.user_id,
            external_id=_new_external_id(),
            title=(title or filename.rsplit(".", 1)[0]).strip()[:300],
            document_type=document_type.strip(),
            description=description.strip() if description else None,
            language=language.strip() if language else None,
            declared_version=declared_version.strip() if declared_version else None,
            effective_date=effective_date,
            expiration_date=expiration_date,
            classification=classification.value,
            access_level=AccessLevel.NEEDS_REVIEW.value,
            lifecycle_status=LifecycleStatus.UNDETERMINED.value,
            manifest_snapshot={"source": "upload"},
            unresolved_supersession_refs=[],
        )
        await DocumentRepository(session, actor.org_id).add(document)
        version, job = _queued_version(
            actor.org_id,
            document.id,
            1,
            filename,
            file_type_for(filename).value,
            content_type,
            stored,
            max_attempts,
            declared_label=declared_version,
        )
        await DocumentVersionRepository(session, actor.org_id).add(version)
        session.add(job)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        storage.delete(stored.key)
        if not is_unique_violation(exc):
            raise
        raise ConflictError("this upload conflicts with an existing document") from exc
    except BaseException:
        await session.rollback()
        storage.delete(stored.key)
        raise
    return await get_document(session, actor, document.id)


async def add_version(
    session: AsyncSession,
    storage: ObjectStorage,
    limits: UploadLimits,
    actor: Actor,
    *,
    document_id: uuid.UUID,
    source: BinaryIO,
    raw_filename: str,
    content_type: str | None,
    max_attempts: int,
) -> DocumentView:
    document = await DocumentRepository(session, actor.org_id).require(document_id)
    if not may_read_metadata(actor, document):
        raise NotFoundError("Document not found")
    if not may_upload(actor, document.department_id):
        raise PermissionDeniedError("you may not add versions to this document")

    filename, stored = _store_upload(storage, actor.org_id, source, raw_filename, limits)
    try:
        unchanged = await session.scalar(
            select(DocumentVersion).where(
                DocumentVersion.org_id == actor.org_id,
                DocumentVersion.document_id == document.id,
                DocumentVersion.content_sha256 == stored.sha256,
                DocumentVersion.ingestion_status.in_(ACTIVE_STATUSES),
            )
        )
        if unchanged is not None:
            storage.delete(stored.key)
            return await get_document(session, actor, document.id)
        await _reject_active_duplicate(session, actor, stored.sha256)
        latest = await session.scalar(
            select(func.max(DocumentVersion.version_number)).where(
                DocumentVersion.document_id == document.id
            )
        )
        version, job = _queued_version(
            actor.org_id,
            document.id,
            (latest or 0) + 1,
            filename,
            file_type_for(filename).value,
            content_type,
            stored,
            max_attempts,
        )
        await DocumentVersionRepository(session, actor.org_id).add(version)
        session.add(job)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        storage.delete(stored.key)
        if not is_unique_violation(exc):
            raise
        raise ConflictError("a concurrent upload created this version; retry") from exc
    except BaseException:
        await session.rollback()
        storage.delete(stored.key)
        raise
    return await get_document(session, actor, document.id)


async def get_document(session: AsyncSession, actor: Actor, document_id: uuid.UUID) -> DocumentView:
    document = await DocumentRepository(session, actor.org_id).require(document_id)
    if not may_read_metadata(actor, document):
        raise NotFoundError("Document not found")
    versions = (
        await session.scalars(
            select(DocumentVersion)
            .where(
                DocumentVersion.org_id == actor.org_id,
                DocumentVersion.document_id == document.id,
            )
            .order_by(DocumentVersion.version_number)
        )
    ).all()
    return DocumentView(document=document, versions=[_version_view(v) for v in versions])


async def list_documents(
    session: AsyncSession,
    actor: Actor,
    params: PageParams,
    *,
    department_id: uuid.UUID | None,
) -> "Page[DocumentView]":
    if not actor.can(Permission.DOCUMENTS_WRITE):
        raise PermissionDeniedError("listing documents needs documents:write")
    filters: dict[str, object] = {}
    if actor.is_dept_admin and not actor.is_org_admin:
        if department_id is not None and department_id != actor.department_id:
            raise PermissionDeniedError("dept_admin may only list their own department")
        filters["department_id"] = actor.department_id
    elif department_id is not None:
        filters["department_id"] = department_id

    repo = DocumentRepository(session, actor.org_id)
    documents, total = await repo.list_page(
        params, filters=filters, order_by="created_at", descending=True
    )
    versions_by_document: dict[uuid.UUID, list[VersionView]] = {d.id: [] for d in documents}
    if documents:
        rows = (
            await session.scalars(
                select(DocumentVersion)
                .where(
                    DocumentVersion.org_id == actor.org_id,
                    DocumentVersion.document_id.in_(list(versions_by_document)),
                )
                .order_by(DocumentVersion.version_number)
            )
        ).all()
        for row in rows:
            versions_by_document[row.document_id].append(_version_view(row))
    items = [DocumentView(d, versions_by_document[d.id]) for d in documents]
    return Page.build(items, total, params)


async def has_confirmed_successor(
    session: AsyncSession, org_id: uuid.UUID, document_id: uuid.UUID
) -> bool:
    found = await session.scalar(
        select(DocumentSupersession.id)
        .where(
            DocumentSupersession.org_id == org_id,
            DocumentSupersession.older_document_id == document_id,
            DocumentSupersession.relationship_status == "CONFIRMED",
        )
        .limit(1)
    )
    return found is not None


async def classify_document(
    session: AsyncSession,
    actor: Actor,
    document_id: uuid.UUID,
    *,
    access_level: AccessLevel,
    lifecycle_status: LifecycleStatus,
    reason: str,
) -> DocumentView:
    """The only path that changes classification. Writes an audit record in the same transaction."""
    if not may_classify(actor):
        raise PermissionDeniedError("only org_admin may change classification")
    document = await DocumentRepository(session, actor.org_id).require(document_id)
    change: ClassificationChange = plan_change(
        current_access=document.access_level,
        current_lifecycle=document.lifecycle_status,
        new_access=access_level,
        new_lifecycle=lifecycle_status,
        reason=reason,
        has_confirmed_successor=await has_confirmed_successor(session, actor.org_id, document.id),
    )
    document.access_level = change.to_access.value
    document.lifecycle_status = change.to_lifecycle.value
    session.add(
        AuditLog(
            org_id=actor.org_id,
            actor_user_id=actor.user_id,
            action="document.classification.changed",
            resource_type="document",
            resource_id=str(document.id),
            detail={
                "from_access_level": change.from_access.value,
                "to_access_level": change.to_access.value,
                "from_lifecycle_status": change.from_lifecycle.value,
                "to_lifecycle_status": change.to_lifecycle.value,
                "reason": change.reason,
            },
            request_id=request_id_ctx.get(),
        )
    )
    await session.commit()
    return await get_document(session, actor, document.id)


async def get_ingestion_status(
    session: AsyncSession, actor: Actor, document_id: uuid.UUID
) -> IngestionJobView:
    document = await DocumentRepository(session, actor.org_id).require(document_id)
    if not may_read_metadata(actor, document):
        raise NotFoundError("Document not found")
    version = await session.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.org_id == actor.org_id,
            DocumentVersion.document_id == document.id,
        )
        .order_by(DocumentVersion.version_number.desc())
        .limit(1)
    )
    if version is None:
        raise NotFoundError("Ingestion job not found")
    job = await session.scalar(
        select(IngestionJob)
        .where(
            IngestionJob.org_id == actor.org_id,
            IngestionJob.document_version_id == version.id,
        )
        .order_by(IngestionJob.created_at.desc())
        .limit(1)
    )
    if job is None:
        raise NotFoundError("Ingestion job not found")
    return IngestionJobView(
        id=job.id,
        document_version_id=job.document_version_id,
        status=job.status,
        stage=job.stage,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        last_error=job.last_error,
        next_retry_at=job.next_retry_at,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


async def retry_ingestion(
    session: AsyncSession, actor: Actor, document_id: uuid.UUID
) -> IngestionJobView:
    document = await DocumentRepository(session, actor.org_id).require(document_id)
    if not may_read_metadata(actor, document):
        raise NotFoundError("Document not found")
    if not may_upload(actor, document.department_id):
        raise PermissionDeniedError("you may not retry ingestion for this document")
    version = await session.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.org_id == actor.org_id,
            DocumentVersion.document_id == document.id,
        )
        .order_by(DocumentVersion.version_number.desc())
        .limit(1)
    )
    if version is None:
        raise NotFoundError("Document version not found")
    job = await session.scalar(
        select(IngestionJob)
        .where(
            IngestionJob.org_id == actor.org_id,
            IngestionJob.document_version_id == version.id,
        )
        .order_by(IngestionJob.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if job is None or job.status != JobStatus.FAILED.value:
        raise ConflictError("only a failed ingestion job can be retried")
    # Policy: a manual retry starts a fresh attempt budget; last_error stays for diagnosis.
    requeue_failed_job(job, version)
    await close_open(
        session,
        actor.org_id,
        FailedTaskResolution.RETRIED,
        closed_by=actor.user_id,
        reference_ids=[job.id],
    )
    await session.commit()
    return await get_ingestion_status(session, actor, document.id)


async def reindex_document(
    session: AsyncSession, actor: Actor, document_id: uuid.UUID, *, max_attempts: int
) -> IngestionJobView:
    document = await DocumentRepository(session, actor.org_id).require(document_id)
    if not may_read_metadata(actor, document):
        raise NotFoundError("Document not found")
    if not may_upload(actor, document.department_id):
        raise PermissionDeniedError("you may not re-index this document")
    version = await session.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.org_id == actor.org_id,
            DocumentVersion.document_id == document.id,
        )
        .order_by(DocumentVersion.version_number.desc())
        .limit(1)
        .with_for_update()
    )
    if version is None:
        raise NotFoundError("Document version not found")
    active = await session.scalar(
        select(IngestionJob)
        .where(
            IngestionJob.org_id == actor.org_id,
            IngestionJob.document_version_id == version.id,
            IngestionJob.status.in_([JobStatus.QUEUED.value, JobStatus.RUNNING.value]),
        )
        .with_for_update()
    )
    if active is not None:
        raise ConflictError("this document version already has an active ingestion job")
    job = IngestionJob(
        org_id=actor.org_id,
        document_version_id=version.id,
        status=JobStatus.QUEUED.value,
        max_attempts=max_attempts,
        attempts=0,
    )
    session.add(job)
    await session.commit()
    return await get_ingestion_status(session, actor, document.id)


async def delete_document(
    session: AsyncSession,
    storage: ObjectStorage,
    settings: Settings,
    actor: Actor,
    document_id: uuid.UUID,
) -> None:
    document = await DocumentRepository(session, actor.org_id).require(document_id)
    if not may_read_metadata(actor, document):
        raise NotFoundError("Document not found")
    if not may_upload(actor, document.department_id):
        raise PermissionDeniedError("you may not delete this document")
    versions = (
        await session.scalars(
            select(DocumentVersion).where(
                DocumentVersion.org_id == actor.org_id,
                DocumentVersion.document_id == document.id,
            )
        )
    ).all()
    version_ids = [version.id for version in versions]
    jobs = (
        (
            await session.scalars(
                select(IngestionJob)
                .where(
                    IngestionJob.org_id == actor.org_id,
                    IngestionJob.document_version_id.in_(version_ids),
                )
                .with_for_update()
            )
        ).all()
        if version_ids
        else []
    )
    if any(job.status == JobStatus.RUNNING.value for job in jobs):
        raise ConflictError("wait for active ingestion to finish before deleting this document")
    storage_keys = [version.storage_key for version in versions if version.storage_key]

    # Remove vectors first. If a later DB operation fails, the metadata remains and can be
    # re-indexed; stale vectors can never remain searchable after a successful deletion.
    from nexusai.ingestion.hybrid_index import build_hybrid_index

    vectors = build_hybrid_index(settings)
    try:
        vectors.delete_document(document.id)
    finally:
        vectors.close()

    # The dead letters stay as history, closed: there is nothing left to replay (P9-04).
    await close_open(
        session,
        actor.org_id,
        FailedTaskResolution.DOCUMENT_DELETED,
        closed_by=actor.user_id,
        document_id=document.id,
    )
    for job in jobs:
        await session.delete(job)
    # Jobs reference versions with a foreign key that SQLAlchemy cannot order without a
    # relationship, so flush the dependents before the rows they point to are deleted.
    await session.flush()
    grants = (
        await session.scalars(
            select(DocumentAcl).where(
                DocumentAcl.org_id == actor.org_id, DocumentAcl.document_id == document.id
            )
        )
    ).all()
    for grant in grants:
        await session.delete(grant)
    edges = (
        await session.scalars(
            select(DocumentSupersession).where(
                DocumentSupersession.org_id == actor.org_id,
                (DocumentSupersession.older_document_id == document.id)
                | (DocumentSupersession.newer_document_id == document.id),
            )
        )
    ).all()
    for edge in edges:
        await session.delete(edge)
    await session.flush()
    for version in versions:
        await session.delete(version)
    await session.flush()
    session.add(
        AuditLog(
            org_id=actor.org_id,
            actor_user_id=actor.user_id,
            action="document.deleted",
            resource_type="document",
            resource_id=str(document.id),
            detail={"external_id": document.external_id, "version_count": len(versions)},
            request_id=request_id_ctx.get(),
        )
    )
    await session.delete(document)
    await session.commit()
    # The metadata is already gone, so a failed file removal must not be reported as a failed
    # delete. Record each orphaned key in the audit trail for later cleanup.
    orphaned: list[str] = []
    for key in storage_keys:
        try:
            storage.delete(key)
        except OSError:
            orphaned.append(key)
    if orphaned:
        session.add(
            AuditLog(
                org_id=actor.org_id,
                actor_user_id=actor.user_id,
                action="document.storage_cleanup_pending",
                resource_type="document",
                resource_id=str(document.id),
                detail={"orphaned_object_count": len(orphaned), "keys": orphaned},
                request_id=request_id_ctx.get(),
            )
        )
        await session.commit()


__all__ = [
    "ACTIVE_STATUSES",
    "Actor",
    "DocumentView",
    "IngestionJobView",
    "VersionView",
    "add_version",
    "classify_document",
    "create_document",
    "get_document",
    "get_ingestion_status",
    "retry_ingestion",
    "reindex_document",
    "delete_document",
    "limits_from_settings",
    "list_documents",
    "load_actor",
    "may_classify",
    "may_read_metadata",
    "may_upload",
]
