"""Staging re-index: the builder writes only to staging, and the validator blocks bad promotions.

Uses the real database, the real local storage backend, and a temporary Qdrant collection. The
embedder is a deterministic test double with 4 dimensions, so these tests check mechanics and
validation rules only. They make no retrieval-quality claim and do not promote anything.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from qdrant_client import QdrantClient, models
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.test_access_resolution import make_doc, org_and_depts

from nexusai.core.config import Settings
from nexusai.core.constants import IngestionStatus
from nexusai.db.models.document import DocumentVersion
from nexusai.ingestion.staging import (
    STAGING_PREFIX,
    StagingError,
    assert_staging_name,
    build_staging,
    validate_staging,
)
from nexusai.storage import LocalObjectStorage

DIM = 4
TEXT = "1. LIMITS\nThe limit is 5000 EGP for approved travel.\n2. RULES\nReceipts are required.\n"
TEXT_OLD = "1. OLD LIMITS\nThe limit was 3000 EGP.\n"


class FixedEmbedder:
    def __init__(self, dims: int = DIM) -> None:
        self.dims = dims
        self.calls = 0

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return [[0.5] * self.dims for _ in texts]


@pytest.fixture
def qdrant(settings: Settings):  # type: ignore[no-untyped-def]
    try:
        httpx.get(f"{settings.qdrant_url}/readyz", timeout=2.0).raise_for_status()
    except Exception:
        pytest.skip("Qdrant server not reachable")
    client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    yield client
    client.close()


def staging_name() -> str:
    return f"{STAGING_PREFIX}_test_{uuid.uuid4().hex[:10]}"


def test_production_and_ivf_collection_names_are_refused() -> None:
    for name in (
        "nexusai_documents",
        "nexusai_documents_v2",
        "other_collection",
        "nexusai_documents_staging_x_prod",
    ):
        if name.startswith(STAGING_PREFIX) and name not in {
            "nexusai_documents",
            "nexusai_documents_v2",
        }:
            assert_staging_name(name)  # allowed: staging prefix, not a protected name
        else:
            with pytest.raises(StagingError):
                assert_staging_name(name)


async def test_build_refuses_to_write_to_the_protected_collections(
    session: AsyncSession, settings: Settings, qdrant: QdrantClient
) -> None:
    storage = LocalObjectStorage(
        settings.storage_root and __import__("pathlib").Path(settings.storage_root)
    )
    for protected in ("nexusai_documents", "nexusai_documents_v2"):
        with pytest.raises(StagingError):
            await build_staging(
                session, storage, qdrant, FixedEmbedder(), collection=protected, dimensions=DIM
            )


async def _seed_version(
    session: AsyncSession,
    storage: LocalObjectStorage,
    org_id,
    doc,
    number: int,
    status: str,
    current: bool,
    text: str,
) -> DocumentVersion:  # type: ignore[no-untyped-def]
    import io

    stored = storage.write(org_id, io.BytesIO(text.encode()), max_bytes=1_000_000)
    version = DocumentVersion(
        id=uuid.uuid4(),
        org_id=org_id,
        document_id=doc.id,
        version_number=number,
        ingestion_status=status,
        is_current=current,
        filename="policy.txt",
        file_type="TXT",
        size_bytes=stored.size_bytes,
        content_sha256=stored.sha256,
        storage_key=stored.key,
        security_flags=[],
        injection_patterns_matched=[],
    )
    session.add(version)
    await session.flush()
    return version


async def test_build_stages_only_current_ready_versions_and_reports_exact_counts(
    session: AsyncSession, settings: Settings, qdrant: QdrantClient
) -> None:
    storage = LocalObjectStorage(__import__("pathlib").Path(settings.storage_root))
    org, depts = await org_and_depts(session, "stg")
    doc = await make_doc(
        session,
        org,
        depts["HR"],
        "HR-STG-1",
        access=__import__(
            "nexusai.core.constants", fromlist=["AccessLevel"]
        ).AccessLevel.ALL_EMPLOYEES,
    )
    # The auto-created version from make_doc is replaced by a real stored file.
    auto = (
        (
            await session.execute(
                __import__("sqlalchemy")
                .select(DocumentVersion)
                .where(DocumentVersion.document_id == doc.id)
            )
        )
        .scalars()
        .one()
    )
    await session.delete(auto)
    await session.flush()  # the one-current-version index must see the old row gone first
    current = await _seed_version(
        session, storage, org.id, doc, 2, IngestionStatus.READY.value, True, TEXT
    )
    await _seed_version(
        session, storage, org.id, doc, 1, IngestionStatus.RETIRED.value, False, TEXT_OLD
    )
    await session.commit()

    name = staging_name()
    try:
        expected = await build_staging(
            session, storage, qdrant, FixedEmbedder(), collection=name, dimensions=DIM
        )
        assert set(expected) == {str(current.id)}  # the retired version is not staged
        report = validate_staging(qdrant, name, expected, min_section_coverage=1.0)
        assert report.ok, report.failures
        assert report.staged_chunks == expected[str(current.id)]
        assert report.section_coverage == 1.0  # every chunk of this document carries a heading
    finally:
        qdrant.delete_collection(name)


async def test_build_refuses_a_wrong_dimension_embedder(
    session: AsyncSession, settings: Settings, qdrant: QdrantClient
) -> None:  # type: ignore[no-untyped-def]
    storage = LocalObjectStorage(__import__("pathlib").Path(settings.storage_root))
    org, depts = await org_and_depts(session, "stg-dim")
    doc = await make_doc(
        session,
        org,
        depts["HR"],
        "HR-STG-2",
        access=__import__(
            "nexusai.core.constants", fromlist=["AccessLevel"]
        ).AccessLevel.ALL_EMPLOYEES,
    )
    await session.execute(
        __import__("sqlalchemy")
        .delete(DocumentVersion)
        .where(DocumentVersion.document_id == doc.id)
    )
    await _seed_version(session, storage, org.id, doc, 1, IngestionStatus.READY.value, True, TEXT)
    await session.commit()
    name = staging_name()
    try:
        with pytest.raises(StagingError, match="not 4-dimensional"):
            await build_staging(
                session, storage, qdrant, FixedEmbedder(dims=7), collection=name, dimensions=DIM
            )
    finally:
        if qdrant.collection_exists(name):
            qdrant.delete_collection(name)


def _collection_with(qdrant: QdrantClient, name: str, points: list[tuple[str, str | None]]) -> None:
    qdrant.create_collection(
        collection_name=name,
        vectors_config={"dense": models.VectorParams(size=DIM, distance=models.Distance.COSINE)},
    )
    qdrant.upsert(
        collection_name=name,
        points=[
            models.PointStruct(
                id=str(uuid.uuid4()),
                vector={"dense": [0.1] * DIM},
                payload={"document_version_id": version, "section": section, "text": "t"},
            )
            for version, section in points
        ],
        wait=True,
    )


def test_validator_accepts_a_consistent_staging_collection(qdrant: QdrantClient) -> None:
    name = staging_name()
    try:
        _collection_with(
            qdrant, name, [("v1", "1. Limits"), ("v1", "2. Rules"), ("v2", "1. Scope")]
        )
        report = validate_staging(qdrant, name, {"v1": 2, "v2": 1}, min_section_coverage=1.0)
        assert report.ok and report.staged_chunks == 3 and report.section_coverage == 1.0
    finally:
        qdrant.delete_collection(name)


def test_validator_rejects_a_missing_chunk(qdrant: QdrantClient) -> None:
    name = staging_name()
    try:
        _collection_with(qdrant, name, [("v1", "1. Limits")])
        report = validate_staging(qdrant, name, {"v1": 2}, min_section_coverage=0.0)
        assert not report.ok and any("wrong chunk count" in f for f in report.failures)
    finally:
        qdrant.delete_collection(name)


def test_validator_rejects_an_unexpected_version(qdrant: QdrantClient) -> None:
    name = staging_name()
    try:
        _collection_with(qdrant, name, [("v1", "1. Limits"), ("ghost", "9. Stray")])
        report = validate_staging(qdrant, name, {"v1": 1}, min_section_coverage=0.0)
        assert not report.ok and report.unexpected_versions == ["ghost"]
    finally:
        qdrant.delete_collection(name)


def test_validator_rejects_insufficient_section_coverage(qdrant: QdrantClient) -> None:
    name = staging_name()
    try:
        _collection_with(qdrant, name, [("v1", "1. Limits"), ("v1", None)])
        report = validate_staging(qdrant, name, {"v1": 2}, min_section_coverage=1.0)
        assert not report.ok and report.section_coverage == 0.5
        assert validate_staging(qdrant, name, {"v1": 2}, min_section_coverage=0.5).ok
    finally:
        qdrant.delete_collection(name)


def test_validator_reports_a_missing_collection_without_raising(qdrant: QdrantClient) -> None:
    report = validate_staging(qdrant, staging_name(), {"v1": 1}, min_section_coverage=0.0)
    assert not report.ok and "does not exist" in report.failures[0]
