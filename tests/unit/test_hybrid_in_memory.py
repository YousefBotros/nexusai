"""P7-06: the hybrid collection and retriever against an in-memory Qdrant, so CI covers them
without a Qdrant server (the live tests in tests/integration still check a real server)."""

from __future__ import annotations

import logging
import uuid

import pytest
from qdrant_client import QdrantClient, models

from nexusai.rag.hybrid import (
    CollectionConfigError,
    HybridRetriever,
    IndexedChunk,
    ensure_collection_v2,
    upsert_chunks_v2,
    verify_collection_v2,
)
from nexusai.rag.scope import RetrievalScope
from nexusai.rag.sparse import encode

DIM = 4
ORG = uuid.UUID(int=1)
USER = uuid.UUID(int=2)
HOTEL_DOC, MEALS_DOC, OTHER_DOC = uuid.UUID(int=10), uuid.UUID(int=11), uuid.UUID(int=12)
TEXTS = {
    HOTEL_DOC: ("The hotel limit is 260 dollars per night.", [1.0, 0.0, 0.0, 0.0]),
    MEALS_DOC: ("Meals while travelling are capped at 75 dollars.", [0.0, 1.0, 0.0, 0.0]),
    OTHER_DOC: ("The hotel limit for executives is 400 dollars.", [1.0, 0.1, 0.0, 0.0]),
}


class Embedder:
    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0] if "hotel" in text else [0.0, 1.0, 0.0, 0.0]


@pytest.fixture(autouse=True)
def _quiet_local_qdrant(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)  # "payload indexes have no effect" in local mode


@pytest.fixture
def client() -> QdrantClient:
    client = QdrantClient(":memory:")
    ensure_collection_v2(client, "v2", DIM)
    upsert_chunks_v2(
        client,
        "v2",
        [
            IndexedChunk(
                point_id=str(uuid.uuid5(doc, "0")),
                dense_vector=vector,
                sparse=encode(text),
                payload={
                    "org_id": str(ORG),
                    "document_id": str(doc),
                    "document_version_id": str(uuid.uuid5(doc, "v1")),
                    "is_current": True,
                    "chunk_index": 0,
                    "page": 1,
                    "section": "1. Limits",
                    "text": text,
                },
            )
            for doc, (text, vector) in TEXTS.items()
        ],
    )
    return client


def scope(*docs: uuid.UUID) -> RetrievalScope:
    return RetrievalScope(ORG, USER, frozenset(docs))


@pytest.mark.parametrize("mode", ["dense", "sparse", "hybrid"])
def test_every_mode_finds_the_matching_chunk_inside_the_scope(
    client: QdrantClient, mode: str
) -> None:
    retriever = HybridRetriever(client, Embedder(), collection_name="v2")

    hits = retriever.search("hotel limit", scope(HOTEL_DOC, MEALS_DOC), top_k=2, mode=mode)  # type: ignore[arg-type]

    assert hits[0].document_id == HOTEL_DOC
    assert OTHER_DOC not in {h.document_id for h in hits}


def test_a_stop_word_query_has_no_sparse_signal(client: QdrantClient) -> None:
    retriever = HybridRetriever(client, Embedder(), collection_name="v2")

    assert retriever.search("the of", scope(HOTEL_DOC), top_k=2, mode="sparse") == []
    # Hybrid falls back to dense when the query has no lexical signal.
    assert retriever.search("the of", scope(MEALS_DOC), top_k=2, mode="hybrid")


def test_an_empty_query_or_scope_returns_nothing(client: QdrantClient) -> None:
    retriever = HybridRetriever(client, Embedder(), collection_name="v2")

    assert retriever.search("  ", scope(HOTEL_DOC), top_k=2) == []
    assert retriever.search("hotel", scope(), top_k=2) == []


def test_bad_arguments_are_refused(client: QdrantClient) -> None:
    retriever = HybridRetriever(client, Embedder(), collection_name="v2")

    with pytest.raises(ValueError):
        retriever.search("hotel", scope(HOTEL_DOC), top_k=0)
    with pytest.raises(ValueError):
        retriever.search("hotel", scope(HOTEL_DOC), top_k=1, mode="fuzzy")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        HybridRetriever(client, Embedder(), collection_name="v2", candidate_limit=0)


def test_an_existing_matching_collection_is_accepted(client: QdrantClient) -> None:
    ensure_collection_v2(client, "v2", DIM)
    verify_collection_v2(client, "v2", DIM)


def test_a_collection_with_another_dense_size_is_refused(client: QdrantClient) -> None:
    with pytest.raises(CollectionConfigError, match="dense vector size"):
        ensure_collection_v2(client, "v2", DIM + 1)
    with pytest.raises(CollectionConfigError, match="dense vector size"):
        verify_collection_v2(client, "v2", DIM + 1)


def test_a_sparse_vector_without_idf_is_refused() -> None:
    client = QdrantClient(":memory:")
    client.create_collection(
        "plain",
        vectors_config={"dense": models.VectorParams(size=DIM, distance=models.Distance.COSINE)},
        sparse_vectors_config={"sparse": models.SparseVectorParams()},
    )

    with pytest.raises(CollectionConfigError, match="IDF"):
        ensure_collection_v2(client, "plain", DIM)
    with pytest.raises(CollectionConfigError, match="IDF"):
        verify_collection_v2(client, "plain", DIM)


def test_a_missing_collection_fails_verification_and_nothing_is_created() -> None:
    client = QdrantClient(":memory:")

    with pytest.raises(CollectionConfigError, match="does not exist"):
        verify_collection_v2(client, "absent", DIM)
    assert not client.collection_exists("absent")


def test_upserting_nothing_is_a_no_op(client: QdrantClient) -> None:
    upsert_chunks_v2(client, "v2", [])

    assert client.count("v2").count == len(TEXTS)
