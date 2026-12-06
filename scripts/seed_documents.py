"""Load the 100 synthetic corpus files into Postgres and local object storage.

Prerequisites: `make migrate` and `make seed`. Then run `make seed-docs`.
The script is idempotent by manifest document ID. It creates ingestion jobs; a running
Celery worker/Beat process will parse, embed, and index them asynchronously.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import sys
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from nexusai.core.config import Environment, Settings, get_settings
from nexusai.core.constants import AccessLevel, Classification, LifecycleStatus, SupersessionStatus
from nexusai.db.models.document import Document, DocumentSupersession
from nexusai.db.models.organization import Department
from nexusai.db.repositories.document import DocumentRepository, DocumentVersionRepository
from nexusai.db.repositories.unscoped import OrganizationRepository
from nexusai.db.repositories.user import UserRepository
from nexusai.db.session import create_engine, create_session_factory
from nexusai.ingestion.limits import UploadLimits
from nexusai.services.documents import _queued_version, _store_upload
from nexusai.storage import LocalObjectStorage

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "data" / "manifests" / "document_manifest.json"


def _as_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


async def _document_by_external_id(
    session: AsyncSession, org_id: uuid.UUID, external_id: str
) -> Document | None:
    return await session.scalar(
        select(Document).where(
            Document.org_id == org_id,
            Document.external_id == external_id,
        )
    )


async def seed_documents(settings: Settings, engine: AsyncEngine | None = None) -> dict[str, int]:
    if settings.app_env is Environment.PROD:
        raise SystemExit("Refusing to seed synthetic documents when APP_ENV=prod")
    if not MANIFEST_PATH.exists():
        raise FileNotFoundError(f"Corpus manifest not found: {MANIFEST_PATH}")

    manifest: dict[str, Any] = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    records: list[dict[str, Any]] = manifest["records"]
    storage = LocalObjectStorage(Path(settings.storage_root))
    limits = UploadLimits(
        max_bytes=settings.max_upload_bytes,
        max_zip_entries=settings.max_zip_entries,
        max_zip_uncompressed_bytes=settings.max_zip_uncompressed_bytes,
        max_zip_ratio=settings.max_zip_ratio,
    )
    owns_engine = engine is None
    engine = engine or create_engine(settings)
    factory = create_session_factory(engine)
    created = 0
    skipped = 0
    edges_created = 0
    document_ids: dict[tuple[str, str], uuid.UUID] = {}

    try:
        # Verify the demo organizations and their seeded administrators exist.
        async with factory() as session:
            for org_name in {record["organization"] for record in records}:
                org = await OrganizationRepository(session).get_by_slug(org_name.lower())
                if org is None:
                    raise RuntimeError(f"Run `make seed` first; organization {org_name} is missing")
                admin = await UserRepository(session, org.id).get_by_email(
                    f"org_admin@{org_name.lower()}.example.com"
                )
                if admin is None:
                    raise RuntimeError(f"org_admin for {org_name} is missing; run `make seed`")

        for record in records:
            org_name = record["organization"]
            org_slug = org_name.lower()
            relative_path = Path(record["relative_path"])
            source_path = (ROOT / "data" / relative_path).resolve()
            source_root = (ROOT / "data" / "source_documents").resolve()
            if not source_path.is_relative_to(source_root) or not source_path.is_file():
                raise FileNotFoundError(f"Invalid or missing corpus file: {relative_path}")

            async with factory() as session:
                org = await OrganizationRepository(session).get_by_slug(org_slug)
                if org is None:
                    raise RuntimeError(f"Organization {org_name} is missing")
                existing = await _document_by_external_id(session, org.id, record["document_id"])
                if existing is not None:
                    document_ids[(org_name, record["document_id"])] = existing.id
                    skipped += 1
                    continue
                department = await session.scalar(
                    select(Department).where(
                        Department.org_id == org.id,
                        Department.name == record["department"],
                    )
                )
                admin = await UserRepository(session, org.id).get_by_email(
                    f"org_admin@{org_slug}.example.com"
                )
                if department is None or admin is None:
                    raise RuntimeError(
                        f"Seed department/admin missing for {org_name}/{record['department']}"
                    )

                with source_path.open("rb") as source:
                    filename, stored = _store_upload(
                        storage, org.id, source, record["filename"], limits
                    )
                try:
                    document = Document(
                        org_id=org.id,
                        department_id=department.id,
                        uploaded_by=admin.id,
                        external_id=record["document_id"],
                        embedded_document_id=record.get("embedded_document_id"),
                        title=record["title"],
                        document_type=record["document_type"],
                        description=record.get("description"),
                        language=record.get("language"),
                        declared_version=record.get("version"),
                        effective_date=_as_date(record.get("effective_date")),
                        expiration_date=_as_date(record.get("expiration_date")),
                        classification=Classification(record["classification"]).value,
                        classification_as_stated=record.get("classification_as_stated"),
                        access_level=AccessLevel(record["access_level"]).value,
                        access_as_stated=record.get("access_as_stated"),
                        lifecycle_status=LifecycleStatus(record["lifecycle_status"]).value,
                        unresolved_supersession_refs=record.get("unresolved_supersession_refs", []),
                        manifest_snapshot=record,
                    )
                    await DocumentRepository(session, org.id).add(document)
                    version, job = _queued_version(
                        org.id,
                        document.id,
                        1,
                        filename,
                        record["file_type"],
                        mimetypes.guess_type(filename)[0],
                        stored,
                        settings.ingestion_max_attempts,
                        declared_label=record.get("version"),
                    )
                    version.relative_path = record["relative_path"]
                    version.security_flags = record.get("security_flags", [])
                    version.injection_patterns_matched = record.get(
                        "injection_patterns_matched", []
                    )
                    job.stage = "queued"
                    await DocumentVersionRepository(session, org.id).add(version)
                    session.add(job)
                    await session.commit()
                    document_ids[(org_name, record["document_id"])] = document.id
                    created += 1
                except BaseException:
                    await session.rollback()
                    storage.delete(stored.key)
                    raise

        # Preserve business supersession. Mutual declarations are CONFIRMED; one-sided
        # declarations remain PROPOSED. Access grants are deliberately not inferred from prose.
        record_lookup = {
            (record["organization"], record["document_id"]): record for record in records
        }
        edge_specs: dict[tuple[str, str, str], tuple[str, str]] = {}
        for record in records:
            org_name = record["organization"]
            newer_external_id = record["document_id"]
            for older_external_id in record.get("supersedes", []):
                older_record = record_lookup.get((org_name, older_external_id), {})
                mutual = older_record.get("superseded_by") == newer_external_id
                edge_specs[(org_name, older_external_id, newer_external_id)] = (
                    SupersessionStatus.CONFIRMED.value
                    if mutual
                    else SupersessionStatus.PROPOSED.value,
                    "MANIFEST_MUTUAL" if mutual else "MANIFEST_ONE_SIDED",
                )
            older_external_id = record["document_id"]
            newer_external_id = record.get("superseded_by")
            if newer_external_id:
                newer_record = record_lookup.get((org_name, newer_external_id), {})
                mutual = older_external_id in newer_record.get("supersedes", [])
                edge_specs[(org_name, older_external_id, newer_external_id)] = (
                    (
                        SupersessionStatus.CONFIRMED.value
                        if mutual
                        else SupersessionStatus.PROPOSED.value
                    ),
                    "MANIFEST_MUTUAL" if mutual else "MANIFEST_ONE_SIDED",
                )

        async with factory() as session:
            for (org_name, older_external_id, newer_external_id), (
                status,
                basis,
            ) in edge_specs.items():
                org = await OrganizationRepository(session).get_by_slug(org_name.lower())
                if org is None:
                    continue
                older_id = document_ids.get((org_name, older_external_id))
                newer_id = document_ids.get((org_name, newer_external_id))
                if older_id is None:
                    older = await _document_by_external_id(session, org.id, older_external_id)
                    older_id = older.id if older else None
                if newer_id is None:
                    newer = await _document_by_external_id(session, org.id, newer_external_id)
                    newer_id = newer.id if newer else None
                if older_id is None or newer_id is None:
                    continue
                exists_edge = await session.scalar(
                    select(DocumentSupersession.id).where(
                        DocumentSupersession.org_id == org.id,
                        DocumentSupersession.older_document_id == older_id,
                        DocumentSupersession.newer_document_id == newer_id,
                    )
                )
                if exists_edge is not None:
                    continue
                session.add(
                    DocumentSupersession(
                        org_id=org.id,
                        older_document_id=older_id,
                        newer_document_id=newer_id,
                        relationship_status=status,
                        basis=basis,
                        decided_by=None,
                        note=(
                            "Imported from the synthetic corpus manifest; "
                            "review one-sided declarations."
                        ),
                    )
                )
                edges_created += 1
            await session.commit()

        return {"created": created, "skipped": skipped, "supersession_edges": edges_created}
    finally:
        if owns_engine:
            await engine.dispose()


def main() -> int:
    settings = get_settings()
    summary = asyncio.run(seed_documents(settings))
    print(
        "Seeded corpus: "
        f"{summary['created']} documents queued, {summary['skipped']} already present, "
        f"{summary['supersession_edges']} supersession edges created."
    )
    print("Start `make worker` to process the queued documents.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
