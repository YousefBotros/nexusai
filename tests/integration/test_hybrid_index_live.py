"""Dual-write index against a live Qdrant server.

Opt-in: set TEST_QDRANT_URL to a Qdrant server that may be used for tests. The test creates
collections with unique names and deletes only those names. Existing collections are never touched.
Skipped when the variable is unset or the server does not answer.
"""

from __future__ import annotations

import os
import uuid
from datetime import date

import httpx
import pytest
from qdrant_client import QdrantClient, models

from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.hybrid_index import HybridIndex
from nexusai.ingestion.metadata import DocumentMetadata
from nexusai.ingestion.vector_store import QdrantVectorStore
from nexusai.rag.hybrid import (
    CollectionConfigError,
    HybridRetriever,
    ensure_collection_v2,
    verify_collection_v2,
)
from nexusai.rag.scope import RetrievalScope

DIM = 4
URL = os.environ.get("TEST_QDRANT_URL", "")


def _reachable(url: str) -> bool:
    try:
        httpx.get(f"{url}/readyz", timeout=2.0)
    except httpx.TransportError:
        return False
    return True


pytestmark = pytest.mark.skipif(
    not URL or not _reachable(URL),
    reason=(
        "UNVERIFIED: TEST_QDRANT_URL is unset or the server is not reachable; live check not run"
    ),
)


def _doc_count(client: QdrantClient, name: str, doc: uuid.UUID) -> int:
    """Count only this document's points. The legacy collection also holds a configuration marker
    point (record_type nexusai_collection_config), which an unfiltered count would include."""
    flt = models.Filter(
        must=[models.FieldCondition(key="document_id", match=models.MatchValue(value=str(doc)))]
    )
    return client.count(name, count_filter=flt, exact=True).count


class FixedEmbedder:
    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]


@pytest.fixture
def names():  # type: ignore[no-untyped-def]
    suffix = uuid.uuid4().hex[:10]
    legacy, hybrid = f"test_legacy_{suffix}", f"test_hybrid_{suffix}"
    client = QdrantClient(url=URL, timeout=30)
    yield legacy, hybrid, client
    for name in (legacy, hybrid):
        if client.collection_exists(name):
            client.delete_collection(name)
    client.close()


def _meta(org: uuid.UUID, doc: uuid.UUID, ver: uuid.UUID) -> DocumentMetadata:
    return DocumentMetadata(
        title="Travel Policy",
        document_type="policy",
        department_id=uuid.uuid4(),
        language="en",
        effective_date=date(2026, 1, 1),
        version_number=1,
        org_id=org,
        document_id=doc,
        document_version_id=ver,
        access_level="ALL_EMPLOYEES",
        classification="INTERNAL",
    )


def test_the_v2_collection_is_created_with_dense_and_idf_sparse_and_validated(names) -> None:  # type: ignore[no-untyped-def]
    _, hybrid, client = names
    ensure_collection_v2(client, hybrid, DIM)
    verify_collection_v2(client, hybrid, DIM)  # must pass on the collection we just created
    with pytest.raises(CollectionConfigError):
        verify_collection_v2(client, hybrid, DIM + 1)


def test_verification_never_creates_a_missing_collection(names) -> None:  # type: ignore[no-untyped-def]
    _, hybrid, client = names
    with pytest.raises(CollectionConfigError):
        verify_collection_v2(client, hybrid, DIM)
    assert not client.collection_exists(hybrid)


def test_one_write_lands_in_both_collections_and_retrieval_is_scoped(names) -> None:  # type: ignore[no-untyped-def]
    legacy_name, hybrid, client = names
    legacy = QdrantVectorStore(
        URL,
        collection_name=legacy_name,
        vector_size=DIM,
        embedding_model="test-model",
        client=client,
    )
    index = HybridIndex(
        legacy, legacy_collection=legacy_name, hybrid_collection=hybrid, dense_size=DIM
    )
    index.ensure_collection()
    org, doc, ver = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    chunks = [
        DocumentChunk(text="hotel limit 5000 EGP", index=0, page=1),
        DocumentChunk(text="meal allowance 300 EGP", index=1, page=2),
    ]
    index.upsert_chunks(_meta(org, doc, ver), chunks, [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]])

    assert _doc_count(client, legacy_name, doc) == 2
    assert _doc_count(client, hybrid, doc) == 2

    index.set_version_current(ver, True)
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=hybrid, candidate_limit=10)
    scope = RetrievalScope(org_id=org, user_id=uuid.uuid4(), document_ids=frozenset({doc}))
    hits = retriever.search("hotel limit", scope, top_k=5)
    assert hits and all(h.document_id == doc and h.org_id == org for h in hits)

    stranger = RetrievalScope(
        org_id=org, user_id=uuid.uuid4(), document_ids=frozenset({uuid.uuid4()})
    )
    assert (
        retriever.search("hotel limit", stranger, top_k=5) == []
    )  # not readable: nothing returned

    index.delete_document(doc)
    assert _doc_count(client, legacy_name, doc) == 0
    assert _doc_count(client, hybrid, doc) == 0
