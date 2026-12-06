"""Staging re-index for the structure-aware default (ADR-0003 amendment, migration plan).

The staging builder writes a new corpus into a *staging* collection. It never touches the production
collection, the IDF collection `nexusai_documents_v2`, or any existing data. The validator decides
whether a staged collection is fit to propose for promotion. Promotion itself is a separate, manual
step after the validation report has been reviewed.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from qdrant_client import QdrantClient, models
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import IngestionStatus
from nexusai.db.models.document import Document, DocumentVersion
from nexusai.ingestion.metadata import (
    DocumentMetadata,
    build_chunk_payload,
    detect_language,
    deterministic_point_id,
)
from nexusai.ingestion.pipeline import process_document
from nexusai.storage.base import ObjectStorage

STAGING_PREFIX = "nexusai_documents_staging"
STAGING_COLLECTION = "nexusai_documents_staging_structure"
PRODUCTION_NAMES = frozenset({"nexusai_documents", "nexusai_documents_v2"})
DENSE = "dense"


class StagingError(RuntimeError):
    """A staging operation was refused. Nothing was written to any collection it protects."""


class Embedder(Protocol):
    def embed_passages(self, texts: list[str]) -> list[list[float]]: ...


def assert_staging_name(name: str) -> None:
    if name in PRODUCTION_NAMES or not name.startswith(STAGING_PREFIX):
        raise StagingError(
            f"refusing to write to {name!r}: staging collections must start with {STAGING_PREFIX!r}"
        )


def ensure_staging_collection(client: QdrantClient, name: str, dimensions: int) -> None:
    assert_staging_name(name)
    if client.collection_exists(name):
        return
    client.create_collection(
        collection_name=name,
        vectors_config={
            DENSE: models.VectorParams(size=dimensions, distance=models.Distance.COSINE)
        },
    )
    for field_name, schema in {
        "org_id": models.PayloadSchemaType.KEYWORD,
        "department_id": models.PayloadSchemaType.KEYWORD,
        "document_id": models.PayloadSchemaType.KEYWORD,
        "document_version_id": models.PayloadSchemaType.KEYWORD,
        "is_current": models.PayloadSchemaType.BOOL,
        "section": models.PayloadSchemaType.KEYWORD,
    }.items():
        client.create_payload_index(
            collection_name=name, field_name=field_name, field_schema=schema
        )


async def build_staging(
    session: AsyncSession,
    storage: ObjectStorage,
    client: QdrantClient,
    embedder: Embedder,
    *,
    collection: str,
    dimensions: int,
    strategy: Literal["recursive", "structure"] = "structure",
    batch_size: int = 64,
) -> dict[str, int]:
    """Re-chunk and re-embed every current READY version into the staging collection.

    Returns the expected chunk count per document version, which the validator checks against.
    Only current READY versions are included. Retired versions are not copied.
    """
    assert_staging_name(collection)
    ensure_staging_collection(client, collection, dimensions)
    rows = (
        await session.execute(
            select(DocumentVersion, Document)
            .join(Document, Document.id == DocumentVersion.document_id)
            .where(
                DocumentVersion.is_current.is_(True),
                DocumentVersion.ingestion_status == IngestionStatus.READY.value,
            )
            .order_by(DocumentVersion.org_id, DocumentVersion.id)
        )
    ).all()
    expected: dict[str, int] = {}
    for version, document in rows:
        if not version.storage_key:
            raise StagingError(f"version {version.id} has no stored file")
        content = _read(storage, version.storage_key)
        processed = process_document(version.filename, content, strategy=strategy)
        chunks = list(processed.chunks)
        if not chunks:
            raise StagingError(
                f"version {version.id} produced no chunks; refusing to stage an empty document"
            )
        metadata = DocumentMetadata(
            title=document.title,
            document_type=document.document_type,
            department_id=document.department_id,
            language=detect_language(processed.document) or document.language,
            effective_date=document.effective_date,
            version_number=version.version_number,
            org_id=document.org_id,
            document_id=document.id,
            document_version_id=version.id,
            access_level=document.access_level,
            classification=document.classification,
            is_current=True,
        )
        vectors = _embed_all([c.text for c in chunks], embedder, dimensions, batch_size)
        points = [
            models.PointStruct(
                id=deterministic_point_id(version.id, chunk.index),
                vector={DENSE: vector},
                payload=build_chunk_payload(metadata, chunk),
            )
            for chunk, vector in zip(chunks, vectors, strict=True)
        ]
        client.upsert(collection_name=collection, points=points, wait=True)
        expected[str(version.id)] = len(chunks)
    return expected


def _read(storage: ObjectStorage, key: str) -> bytes:
    with storage.open(key) as handle:
        return handle.read()


def _embed_all(
    texts: Sequence[str], embedder: Embedder, dimensions: int, batch_size: int
) -> list[list[float]]:
    vectors: list[list[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = list(texts[start : start + batch_size])
        got = embedder.embed_passages(batch)
        if len(got) != len(batch):
            raise StagingError("embedder returned a different number of vectors than inputs")
        if any(len(v) != dimensions for v in got):
            raise StagingError(f"embedder returned vectors that are not {dimensions}-dimensional")
        vectors.extend(got)
    return vectors


@dataclass
class StagingReport:
    collection: str
    expected_versions: int
    expected_chunks: int
    staged_chunks: int
    versions_with_mismatch: list[str] = field(default_factory=list)
    unexpected_versions: list[str] = field(default_factory=list)
    section_coverage: float = 0.0
    failures: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


def validate_staging(
    client: QdrantClient,
    collection: str,
    expected: Mapping[str, int],
    *,
    min_section_coverage: float,
) -> StagingReport:
    """Compare a staged collection against the expected counts. Read-only.

    Promotion is proposed only when every expected version has exactly its expected number of
    points, no unexpected versions are present, and the share of chunks carrying a section label
    meets the threshold. A threshold of 0.0 means sections are not required.
    """
    if not client.collection_exists(collection):
        return StagingReport(
            collection,
            len(expected),
            sum(expected.values()),
            0,
            failures=["staging collection does not exist"],
        )
    counts: Counter[str] = Counter()
    with_section = 0
    total = 0
    offset: Any = None
    while True:
        points, offset = client.scroll(
            collection_name=collection,
            limit=512,
            offset=offset,
            with_payload=["document_version_id", "section"],
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            counts[payload.get("document_version_id", "")] += 1
            total += 1
            if payload.get("section"):
                with_section += 1
        if offset is None:
            break
    report = StagingReport(collection, len(expected), sum(expected.values()), total)
    for version_id, want in expected.items():
        got = counts.get(version_id, 0)
        if got != want:
            report.versions_with_mismatch.append(f"{version_id}: expected {want}, staged {got}")
    report.unexpected_versions = sorted(v for v in counts if v not in expected)
    report.section_coverage = (with_section / total) if total else 0.0
    if report.versions_with_mismatch:
        report.failures.append(
            f"{len(report.versions_with_mismatch)} version(s) have the wrong chunk count"
        )
    if report.unexpected_versions:
        report.failures.append(f"{len(report.unexpected_versions)} unexpected version(s) present")
    if total != report.expected_chunks:
        report.failures.append(f"total staged {total} != expected {report.expected_chunks}")
    if report.section_coverage < min_section_coverage:
        report.failures.append(
            f"section coverage {report.section_coverage:.3f} is below {min_section_coverage:.3f}"
        )
    return report


def new_version_id() -> uuid.UUID:
    return uuid.uuid4()
