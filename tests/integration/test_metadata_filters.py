"""Metadata filters against live Qdrant: type and effective-date narrowing, and tenant safety."""

from __future__ import annotations

import uuid
from datetime import date

import httpx
import pytest
from qdrant_client import QdrantClient, models

from nexusai.core.config import Settings
from nexusai.rag.dense import DenseRetriever
from nexusai.rag.scope import RetrievalFilters, RetrievalScope

DIM = 4
ORG = uuid.uuid4()
OTHER_ORG = uuid.uuid4()
POLICY_2025 = uuid.uuid4()  # type policy, effective 2025-01-01
POLICY_2027 = uuid.uuid4()  # type policy, effective 2027-01-01 (not yet effective)
FAQ = uuid.uuid4()  # type faq, no effective date
OTHER = uuid.uuid4()  # another organization's policy


class Embedder:
    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]


def _point(
    org: uuid.UUID, doc: uuid.UUID, doc_type: str, effective: int | None
) -> models.PointStruct:
    return models.PointStruct(
        id=str(uuid.uuid4()),
        vector={"dense": [1.0, 0.0, 0.0, 0.0]},
        payload={
            "org_id": str(org),
            "document_id": str(doc),
            "document_version_id": str(uuid.uuid4()),
            "is_current": True,
            "document_type": doc_type,
            "effective_date_int": effective,
            "chunk_index": 0,
            "page": None,
            "section": None,
            "text": doc_type,
        },
    )


@pytest.fixture
def collection(settings: Settings):  # type: ignore[no-untyped-def]
    try:
        httpx.get(f"{settings.qdrant_url}/readyz", timeout=2.0).raise_for_status()
    except Exception:
        pytest.skip("Qdrant server not reachable")
    client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    name = f"metadata_filters_{uuid.uuid4().hex[:10]}"
    client.create_collection(
        collection_name=name,
        vectors_config={"dense": models.VectorParams(size=DIM, distance=models.Distance.COSINE)},
    )
    client.upsert(
        collection_name=name,
        points=[
            _point(ORG, POLICY_2025, "policy", 20250101),
            _point(ORG, POLICY_2027, "policy", 20270101),
            _point(ORG, FAQ, "faq", None),
            _point(OTHER_ORG, OTHER, "policy", 20250101),
        ],
        wait=True,
    )
    try:
        yield client, name
    finally:
        client.delete_collection(name)
        client.close()


def _docs(results) -> set[uuid.UUID]:  # type: ignore[no-untyped-def]
    return {r.document_id for r in results}


ALL_ORG_A = RetrievalScope(
    org_id=ORG, user_id=uuid.uuid4(), document_ids=frozenset({POLICY_2025, POLICY_2027, FAQ})
)


def test_document_type_filter_narrows_to_that_type(collection) -> None:  # type: ignore[no-untyped-def]
    client, name = collection
    retriever = DenseRetriever(client, Embedder(), collection_name=name)
    results = retriever.search(
        "q", ALL_ORG_A, top_k=10, filters=RetrievalFilters(document_types=frozenset({"faq"}))
    )
    assert _docs(results) == {FAQ}


def test_effective_date_filter_excludes_documents_not_yet_effective(collection) -> None:  # type: ignore[no-untyped-def]
    client, name = collection
    retriever = DenseRetriever(client, Embedder(), collection_name=name)
    results = retriever.search(
        "q", ALL_ORG_A, top_k=10, filters=RetrievalFilters(effective_on=date(2026, 6, 1))
    )
    assert POLICY_2027 not in _docs(results)
    assert POLICY_2025 in _docs(results)


def test_effective_date_filter_fails_closed_for_documents_without_a_date(collection) -> None:  # type: ignore[no-untyped-def]
    client, name = collection
    retriever = DenseRetriever(client, Embedder(), collection_name=name)
    results = retriever.search(
        "q", ALL_ORG_A, top_k=10, filters=RetrievalFilters(effective_on=date(2026, 6, 1))
    )
    assert FAQ not in _docs(results)


def test_a_filter_cannot_reach_another_organization(collection) -> None:  # type: ignore[no-untyped-def]
    client, name = collection
    retriever = DenseRetriever(client, Embedder(), collection_name=name)
    scope = RetrievalScope(org_id=ORG, user_id=uuid.uuid4(), document_ids=frozenset({OTHER}))
    results = retriever.search(
        "q", scope, top_k=10, filters=RetrievalFilters(document_types=frozenset({"policy"}))
    )
    assert results == []
