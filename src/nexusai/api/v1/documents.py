"""Document endpoints (Task 5). Metadata only: no route returns file content."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile

from nexusai.api.deps import PrincipalDep, SessionDep, SettingsDep
from nexusai.api.schemas.documents import ClassificationIn, DocumentDetailOut, DocumentSummaryOut
from nexusai.core.constants import Classification
from nexusai.core.exceptions import BadRequestError, PermissionDeniedError
from nexusai.core.pagination import Page, PageParams, page_params
from nexusai.ingestion.errors import FileTooLargeError
from nexusai.ingestion.limits import UploadLimits
from nexusai.services import documents as doc_service
from nexusai.services.documents import Actor, limits_from_settings

router = APIRouter(prefix="/documents", tags=["documents"])

# Allowance for multipart framing around the file itself.
MULTIPART_OVERHEAD_BYTES = 64 * 1024


async def actor_dependency(principal: PrincipalDep, session: SessionDep) -> Actor:
    actor = await doc_service.load_actor(session, principal)
    if not actor.has_document_role:
        raise PermissionDeniedError("documents are available to org_admin and dept_admin only")
    return actor


ActorDep = Annotated[Actor, Depends(actor_dependency)]


def enforce_declared_length(request: Request, limits: UploadLimits) -> None:
    """Refuse oversized requests before the body is spooled, when the client declares a length.
    Clients that omit Content-Length are still capped while the file is written."""
    declared = request.headers.get("content-length")
    if declared is None:
        return
    try:
        length = int(declared)
    except ValueError as exc:
        raise BadRequestError("invalid Content-Length") from exc
    if length > limits.max_bytes + MULTIPART_OVERHEAD_BYTES:
        raise FileTooLargeError(f"request exceeds {limits.max_bytes} bytes")


@router.post("", status_code=201, response_model=DocumentDetailOut, summary="Upload a new document")
async def upload_document(
    request: Request,
    actor: ActorDep,
    session: SessionDep,
    settings: SettingsDep,
    file: Annotated[UploadFile, File()],
    department_id: Annotated[uuid.UUID, Form()],
    classification: Annotated[Classification, Form()],
    document_type: Annotated[str, Form(min_length=1, max_length=64)],
    title: Annotated[str | None, Form(max_length=300)] = None,
) -> DocumentDetailOut:
    limits = limits_from_settings(settings)
    enforce_declared_length(request, limits)
    view = await doc_service.create_document(
        session,
        request.app.state.storage,
        limits,
        actor,
        source=file.file,
        raw_filename=file.filename or "",
        content_type=file.content_type,
        department_id=department_id,
        classification=classification,
        document_type=document_type,
        title=title,
        max_attempts=settings.ingestion_max_attempts,
    )
    return DocumentDetailOut.from_view(view)


@router.post(
    "/{document_id}/versions",
    status_code=201,
    response_model=DocumentDetailOut,
    summary="Add a new version to an existing document",
)
async def add_document_version(
    document_id: uuid.UUID,
    request: Request,
    actor: ActorDep,
    session: SessionDep,
    settings: SettingsDep,
    file: Annotated[UploadFile, File()],
) -> DocumentDetailOut:
    limits = limits_from_settings(settings)
    enforce_declared_length(request, limits)
    view = await doc_service.add_version(
        session,
        request.app.state.storage,
        limits,
        actor,
        document_id=document_id,
        source=file.file,
        raw_filename=file.filename or "",
        content_type=file.content_type,
        max_attempts=settings.ingestion_max_attempts,
    )
    return DocumentDetailOut.from_view(view)


@router.get("", response_model=Page[DocumentSummaryOut], summary="List documents you may see")
async def list_documents(
    actor: ActorDep,
    session: SessionDep,
    params: Annotated[PageParams, Depends(page_params)],
    department_id: Annotated[uuid.UUID | None, Query()] = None,
) -> Page[DocumentSummaryOut]:
    page = await doc_service.list_documents(session, actor, params, department_id=department_id)
    return Page.build(
        [DocumentSummaryOut.from_view(item) for item in page.items], page.total, params
    )


@router.get(
    "/{document_id}", response_model=DocumentDetailOut, summary="Read one document's metadata"
)
async def get_document(
    document_id: uuid.UUID, actor: ActorDep, session: SessionDep
) -> DocumentDetailOut:
    view = await doc_service.get_document(session, actor, document_id)
    return DocumentDetailOut.from_view(view)


@router.post(
    "/{document_id}/classification",
    response_model=DocumentDetailOut,
    summary="Change classification (org_admin only, reason required, audited)",
)
async def classify_document(
    document_id: uuid.UUID,
    body: ClassificationIn,
    actor: ActorDep,
    session: SessionDep,
) -> DocumentDetailOut:
    view = await doc_service.classify_document(
        session,
        actor,
        document_id,
        access_level=body.access_level,
        lifecycle_status=body.lifecycle_status,
        reason=body.reason,
    )
    return DocumentDetailOut.from_view(view)
