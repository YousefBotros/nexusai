"""Dense, sparse and RRF-hybrid retrieval against the live Qdrant server (ADR-0007).

Each test creates and deletes its own collection. Embeddings are deterministic test doubles, so
these tests check mechanics, fusion and isolation. They make no retrieval-quality claim.
Skipped cleanly when no Qdrant server is reachable.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from qdrant_client import QdrantClient, models

from nexusai.core.config import Settings
from nexusai.rag.hybrid import (
    CollectionConfigError,
    HybridRetriever,
    IndexedChunk,
    ensure_collection_v2,
    upsert_chunks_v2,
)
from nexusai.rag.scope import RetrievalScope
from nexusai.rag.sparse import encode

DIM = 4
ORG_A = uuid.uuid4()
ORG_B = uuid.uuid4()
LEAVE = uuid.uuid4()
EXPENSE = uuid.uuid4()
SUBSCRIBER = uuid.uuid4()
LEAVE_B = uuid.uuid4()
LEAVE_TEXT = "annual leave policy managers leave entitlement days"
EXPENSE_TEXT = "expense receipt itemised claim threshold reimbursement"
SUBSCRIBER_TEXT = "subscriber data protection standard for telecom customers"


class FixedEmbedder:
    """Every query embeds near the leave policy. Dense retrieval is therefore wrong on purpose
    for the 'subscriber' query, which lets the tests show what lexical retrieval adds."""

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]


def _vector_for(doc: uuid.UUID) -> list[float]:
    return {
        LEAVE: [1.0, 0.0, 0.0, 0.0],
        LEAVE_B: [1.0, 0.0, 0.0, 0.0],
        EXPENSE: [0.0, 1.0, 0.0, 0.0],
        SUBSCRIBER: [0.0, 0.0, 1.0, 0.0],
    }[doc]


def _chunk(org: uuid.UUID, doc: uuid.UUID, text: str) -> IndexedChunk:
    return IndexedChunk(
        point_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc}:0")),
        dense_vector=_vector_for(doc),
        sparse=encode(text),
        payload={
            "org_id": str(org),
            "department_id": str(uuid.UUID(int=1)),
            "document_id": str(doc),
            "document_version_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"v:{doc}")),
            "is_current": True,
            "chunk_index": 0,
            "page": None,
            "section": None,
            "text": text,
        },
    )


@pytest.fixture
def qdrant(settings: Settings):  # type: ignore[no-untyped-def]
    try:
        httpx.get(f"{settings.qdrant_url}/readyz", timeout=2.0).raise_for_status()
    except Exception:
        pytest.skip("Qdrant server not reachable")
    client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    name = f"hybrid_test_{uuid.uuid4().hex[:12]}"
    ensure_collection_v2(client, name, DIM)
    upsert_chunks_v2(
        client,
        name,
        [
            _chunk(ORG_A, LEAVE, LEAVE_TEXT),
            _chunk(ORG_A, EXPENSE, EXPENSE_TEXT),
            _chunk(ORG_A, SUBSCRIBER, SUBSCRIBER_TEXT),
            _chunk(ORG_B, LEAVE_B, LEAVE_TEXT),
        ],
    )
    try:
        yield client, name
    finally:
        client.delete_collection(name)
        client.close()


def _scope(docs: set[uuid.UUID], org: uuid.UUID = ORG_A) -> RetrievalScope:
    return RetrievalScope(org_id=org, user_id=uuid.uuid4(), document_ids=frozenset(docs))


ALL_A = {LEAVE, EXPENSE, SUBSCRIBER}


def _ids(results) -> list[uuid.UUID]:  # type: ignore[no-untyped-def]
    return [r.document_id for r in results]


def test_the_collection_uses_idf_on_the_sparse_field(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    sparse = client.get_collection(name).config.params.sparse_vectors
    assert sparse is not None and sparse["sparse"].modifier == models.Modifier.IDF


def test_sparse_retrieval_finds_the_rare_term_that_dense_misses(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=name)
    sparse_top = _ids(retriever.search("subscriber", _scope(ALL_A), top_k=3, mode="sparse"))
    dense_top = _ids(retriever.search("subscriber", _scope(ALL_A), top_k=3, mode="dense"))
    assert sparse_top[0] == SUBSCRIBER
    assert dense_top[0] == LEAVE  # the dense query points at the leave policy by construction


def test_hybrid_fusion_recovers_the_lexical_match_into_the_top_results(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=name)
    hybrid = _ids(retriever.search("subscriber", _scope(ALL_A), top_k=2, mode="hybrid"))
    assert SUBSCRIBER in hybrid


def test_a_candidate_found_by_both_paths_appears_once(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=name)
    results = retriever.search("annual leave policy", _scope(ALL_A), top_k=10, mode="hybrid")
    point_ids = [r.point_id for r in results]
    assert len(point_ids) == len(set(point_ids))
    assert LEAVE in _ids(results)


def test_restricted_documents_are_excluded_from_every_mode_including_prefetch(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=name)
    scope = _scope({LEAVE, EXPENSE})  # the subscriber document is outside this user's rights
    for mode in ("dense", "sparse", "hybrid"):
        assert SUBSCRIBER not in _ids(retriever.search("subscriber", scope, top_k=10, mode=mode)), (
            mode
        )


def test_another_organization_cannot_be_reached_through_the_same_document_ids(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=name)
    assert (
        retriever.search("annual leave", _scope({LEAVE_B}, org=ORG_A), top_k=5, mode="hybrid") == []
    )
    assert retriever.search("annual leave", _scope({LEAVE_B}, org=ORG_B), top_k=5, mode="hybrid")


def test_a_stop_word_only_query_has_no_lexical_signal(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=name)
    assert retriever.search("the of and", _scope(ALL_A), top_k=3, mode="sparse") == []
    # In hybrid mode the same query falls back to dense retrieval rather than failing.
    assert retriever.search("the of and", _scope(ALL_A), top_k=3, mode="hybrid")


def test_an_empty_scope_never_queries(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=name)
    assert retriever.search("subscriber", _scope(set()), top_k=3, mode="hybrid") == []


def test_ensure_collection_is_idempotent_and_refuses_a_mismatched_collection(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    ensure_collection_v2(client, name, DIM)  # same config: no error
    with pytest.raises(CollectionConfigError, match="dense vector size"):
        ensure_collection_v2(client, name, DIM + 1)


def test_reupserting_the_same_chunks_does_not_duplicate_points(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    before = client.count(name, exact=True).count
    upsert_chunks_v2(client, name, [_chunk(ORG_A, LEAVE, LEAVE_TEXT)])
    assert client.count(name, exact=True).count == before


def test_an_unknown_retrieval_mode_is_refused(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    retriever = HybridRetriever(client, FixedEmbedder(), collection_name=name)
    with pytest.raises(ValueError, match="unknown retrieval mode"):
        retriever.search("q", _scope(ALL_A), top_k=1, mode="bogus")  # type: ignore[arg-type]


def test_out_of_scope_candidates_cannot_crowd_an_allowed_document_out(settings) -> None:  # type: ignore[no-untyped-def]
    """Restricted documents that outrank an allowed one must not hide it.

    Verified on Qdrant 1.12.4: the server applies the top-level filter during candidate generation,
    so this passes with or without the explicit prefetch filters. Those filters are kept as an
    explicit guarantee. This test proves the outcome only.
    """
    try:
        httpx.get(f"{settings.qdrant_url}/readyz", timeout=2.0).raise_for_status()
    except Exception:
        pytest.skip("Qdrant server not reachable")
    client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    name = f"hybrid_crowd_{uuid.uuid4().hex[:12]}"
    ensure_collection_v2(client, name, DIM)
    restricted = [uuid.uuid4() for _ in range(3)]
    allowed = uuid.uuid4()
    chunks = [_restricted_chunk(doc) for doc in restricted] + [_allowed_chunk(allowed)]
    upsert_chunks_v2(client, name, chunks)
    try:
        retriever = HybridRetriever(
            client, FixedEmbedder(), collection_name=name, candidate_limit=2
        )
        results = retriever.search("subscriber", _scope({allowed}), top_k=1, mode="hybrid")
        assert _ids(results) == [allowed]
    finally:
        client.delete_collection(name)
        client.close()


def _restricted_chunk(doc: uuid.UUID) -> IndexedChunk:
    """Outranks the allowed document on both paths: more terms and the query's dense vector."""
    return IndexedChunk(
        point_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"r:{doc}")),
        dense_vector=[1.0, 0.0, 0.0, 0.0],
        sparse=encode("subscriber subscriber subscriber data"),
        payload={
            "org_id": str(ORG_A),
            "department_id": str(uuid.UUID(int=1)),
            "document_id": str(doc),
            "document_version_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"rv:{doc}")),
            "is_current": True,
            "chunk_index": 0,
            "page": None,
            "section": None,
            "text": "restricted",
        },
    )


def _allowed_chunk(doc: uuid.UUID) -> IndexedChunk:
    return IndexedChunk(
        point_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"a:{doc}")),
        dense_vector=[0.0, 0.0, 1.0, 0.0],
        sparse=encode("subscriber"),
        payload={
            "org_id": str(ORG_A),
            "department_id": str(uuid.UUID(int=1)),
            "document_id": str(doc),
            "document_version_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"av:{doc}")),
            "is_current": True,
            "chunk_index": 0,
            "page": None,
            "section": None,
            "text": "allowed",
        },
    )
