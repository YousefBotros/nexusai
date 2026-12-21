"""Hybrid retrieval on the IDF-enabled collection (ADR-0007).

The original `nexusai_documents` collection is left untouched. This module reads and writes
`nexusai_documents_v2`, which has:
  * a named dense vector (cosine, JINA_EMBED_DIMENSIONS), and
  * a named sparse vector with Modifier.IDF applied by the server.

Every query, including each prefetch, carries the RetrievalScope filter. Candidates are therefore
restricted before fusion, never removed afterwards.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from nexusai.observability.metrics import DEGRADED
from nexusai.rag.dense import (
    FallbackResults,
    QueryEmbedder,
    RetrievedChunk,
    chunk_from_payload,
    enforce_scope,
)
from nexusai.rag.scope import RetrievalFilters, RetrievalScope, RetrievalScopeError
from nexusai.rag.sparse import SparseEncoding, encode
from nexusai.resilience import CircuitOpenError
from nexusai.resilience.qdrant import qdrant_call, qdrant_transient

logger = logging.getLogger(__name__)

DENSE = "dense"
SPARSE = "sparse"
Mode = Literal["dense", "sparse", "hybrid"]
PAYLOAD_INDEXES = {
    "org_id": models.PayloadSchemaType.KEYWORD,
    "department_id": models.PayloadSchemaType.KEYWORD,
    "document_id": models.PayloadSchemaType.KEYWORD,
    "document_version_id": models.PayloadSchemaType.KEYWORD,
    "is_current": models.PayloadSchemaType.BOOL,
}


class CollectionConfigError(RuntimeError):
    """An existing collection does not match the required configuration. Refuse to use it."""


@dataclass(frozen=True)
class IndexedChunk:
    point_id: str
    dense_vector: Sequence[float]
    sparse: SparseEncoding
    payload: dict[str, object]


def sparse_to_query(encoding: SparseEncoding) -> models.SparseVector:
    return models.SparseVector(indices=list(encoding.indices), values=list(encoding.values))


def ensure_collection_v2(client: QdrantClient, name: str, dense_size: int) -> None:
    """Create the IDF collection if absent. If present, verify its config and refuse a mismatch."""
    if client.collection_exists(name):
        info = client.get_collection(name)
        params = info.config.params
        dense = params.vectors.get(DENSE) if isinstance(params.vectors, dict) else None
        sparse = (params.sparse_vectors or {}).get(SPARSE)
        if dense is None or dense.size != dense_size:
            raise CollectionConfigError(f"{name} dense vector size does not match {dense_size}")
        if sparse is None or sparse.modifier != models.Modifier.IDF:
            raise CollectionConfigError(f"{name} sparse vector must use Modifier.IDF")
        return
    client.create_collection(
        collection_name=name,
        vectors_config={
            DENSE: models.VectorParams(size=dense_size, distance=models.Distance.COSINE)
        },
        sparse_vectors_config={SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)},
    )
    for field, schema in PAYLOAD_INDEXES.items():
        client.create_payload_index(collection_name=name, field_name=field, field_schema=schema)


def verify_collection_v2(client: QdrantClient, name: str, dense_size: int) -> None:
    """Read-only check used by the answer path. Refuses a missing or incompatible collection.

    Unlike ensure_collection_v2, this never creates anything: answering must not create an index.
    """
    if not client.collection_exists(name):
        raise CollectionConfigError(f"{name} does not exist")
    params = client.get_collection(name).config.params
    dense = params.vectors.get(DENSE) if isinstance(params.vectors, dict) else None
    sparse = (params.sparse_vectors or {}).get(SPARSE)
    if dense is None or dense.size != dense_size:
        raise CollectionConfigError(f"{name} dense vector size does not match {dense_size}")
    if sparse is None or sparse.modifier != models.Modifier.IDF:
        raise CollectionConfigError(f"{name} sparse vector must use Modifier.IDF")


def upsert_chunks_v2(client: QdrantClient, name: str, chunks: Sequence[IndexedChunk]) -> None:
    """Idempotent: deterministic point IDs mean re-running overwrites rather than duplicates."""
    if not chunks:
        return
    points = [
        models.PointStruct(
            id=chunk.point_id,
            vector={
                DENSE: list(chunk.dense_vector),
                SPARSE: sparse_to_query(chunk.sparse),
            },
            payload=dict(chunk.payload),
        )
        for chunk in chunks
    ]
    client.upsert(collection_name=name, points=points, wait=True)


class HybridRetriever:
    def __init__(
        self,
        client: QdrantClient,
        embedder: QueryEmbedder,
        *,
        collection_name: str,
        candidate_limit: int = 50,
    ) -> None:
        if candidate_limit < 1:
            raise ValueError("candidate_limit must be at least 1")
        self._client = client
        self._embedder = embedder
        self._collection = collection_name
        self._candidates = candidate_limit

    def search(
        self,
        query: str,
        scope: RetrievalScope,
        *,
        top_k: int,
        mode: Mode = "hybrid",
        filters: RetrievalFilters | None = None,
    ) -> list[RetrievedChunk]:
        if top_k < 1:
            raise ValueError("top_k must be at least 1")
        if not query.strip() or scope.is_empty:
            return []
        flt = scope.qdrant_filter(filters)
        dense_vector = self._embedder.embed_query(query)
        if mode == "hybrid":
            try:
                return self._search(query, dense_vector, flt, scope, top_k, "hybrid")
            except Exception as exc:
                if isinstance(exc, RetrievalScopeError):
                    raise  # an authorization failure is never retried another way
                if isinstance(exc, CircuitOpenError) or _unreachable(exc):
                    raise  # Qdrant itself is down: a dense query would fail the same way
                # Degradation matrix (P9-02): the sparse side failed, answer from dense alone.
                logger.warning("sparse search unavailable; using dense (%s)", type(exc).__name__)
                DEGRADED.labels("sparse").inc()
                return FallbackResults(
                    self._search(query, dense_vector, flt, scope, top_k, "dense")
                )
        return self._search(query, dense_vector, flt, scope, top_k, mode)

    def _search(
        self,
        query: str,
        dense_vector: list[float],
        flt: models.Filter,
        scope: RetrievalScope,
        top_k: int,
        mode: Mode,
    ) -> list[RetrievedChunk]:
        # Encoded inside the guarded call, so an encoder failure also falls back to dense.
        sparse = encode(query) if mode != "dense" else SparseEncoding((), ())

        if mode == "dense" or (mode == "hybrid" and sparse.is_empty()):
            result = qdrant_call(
                lambda: self._client.query_points(
                    collection_name=self._collection,
                    query=dense_vector,
                    using=DENSE,
                    query_filter=flt,
                    limit=top_k,
                    with_payload=True,
                    with_vectors=False,
                )
            )
            label = "dense"
        elif mode == "sparse":
            if sparse.is_empty():
                return []  # a stop-word-only query has no lexical signal
            result = qdrant_call(
                lambda: self._client.query_points(
                    collection_name=self._collection,
                    query=sparse_to_query(sparse),
                    using=SPARSE,
                    query_filter=flt,
                    limit=top_k,
                    with_payload=True,
                    with_vectors=False,
                )
            )
            label = "sparse"
        elif mode == "hybrid":
            result = qdrant_call(
                lambda: self._client.query_points(
                    collection_name=self._collection,
                    prefetch=[
                        models.Prefetch(
                            query=dense_vector, using=DENSE, filter=flt, limit=self._candidates
                        ),
                        models.Prefetch(
                            query=sparse_to_query(sparse),
                            using=SPARSE,
                            filter=flt,
                            limit=self._candidates,
                        ),
                    ],
                    query=models.FusionQuery(fusion=models.Fusion.RRF),
                    query_filter=flt,
                    limit=top_k,
                    with_payload=True,
                    with_vectors=False,
                )
            )
            label = "hybrid"
        else:
            raise ValueError(f"unknown retrieval mode {mode!r}")

        chunks = [
            chunk_from_payload(str(point.id), point.score, point.payload or {}, label)
            for point in result.points
        ]
        return enforce_scope(chunks, scope)


def _unreachable(exc: BaseException) -> bool:
    """Connection or timeout failures: Qdrant as a whole, not its sparse index."""
    return qdrant_transient(exc) and not isinstance(exc, UnexpectedResponse)


__all__ = [
    "CollectionConfigError",
    "HybridRetriever",
    "IndexedChunk",
    "RetrievalScopeError",
    "ensure_collection_v2",
    "sparse_to_query",
    "upsert_chunks_v2",
]
