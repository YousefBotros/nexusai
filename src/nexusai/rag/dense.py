"""Dense retrieval baseline: embed the query, search Qdrant under a RetrievalScope."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from qdrant_client import QdrantClient

from nexusai.rag.scope import RetrievalFilters, RetrievalScope, RetrievalScopeError
from nexusai.resilience.qdrant import qdrant_call


class QueryEmbedder(Protocol):
    def embed_query(self, text: str) -> list[float]: ...


@dataclass(frozen=True)
class RetrievedChunk:
    point_id: str
    org_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    chunk_index: int
    page: int | None
    section: str | None
    text: str
    score: float
    retriever: str = "dense"


class FallbackResults(list[RetrievedChunk]):
    """Chunks from a degraded search (P9-02: dense alone because the sparse side failed). The
    type is the signal: callers must not cache them as the full pipeline's result (P9-03), or
    the degraded ranking would outlive the outage. A chunk's `retriever` label cannot tell,
    since a query with no sparse terms is also answered by dense alone, without any failure."""


def chunk_from_payload(
    point_id: str, score: float, payload: dict[str, Any], retriever: str
) -> RetrievedChunk:
    return RetrievedChunk(
        point_id=point_id,
        org_id=uuid.UUID(payload["org_id"]),
        document_id=uuid.UUID(payload["document_id"]),
        document_version_id=uuid.UUID(payload["document_version_id"]),
        chunk_index=int(payload.get("chunk_index", 0)),
        page=payload.get("page"),
        section=payload.get("section"),
        text=str(payload.get("text", "")),
        score=float(score),
        retriever=retriever,
    )


def enforce_scope(chunks: Sequence[RetrievedChunk], scope: RetrievalScope) -> list[RetrievedChunk]:
    """Defence in depth. The filter already excludes these, so a violation is a bug; fail closed."""
    for chunk in chunks:
        if chunk.org_id != scope.org_id:
            raise RetrievalScopeError("vector store returned a point from another organization")
        if chunk.document_id not in scope.document_ids:
            raise RetrievalScopeError("vector store returned a document outside the user's scope")
    return list(chunks)


class DenseRetriever:
    def __init__(
        self,
        client: QdrantClient,
        embedder: QueryEmbedder,
        *,
        collection_name: str,
        vector_name: str = "dense",
    ) -> None:
        self._client = client
        self._embedder = embedder
        self._collection = collection_name
        self._vector_name = vector_name

    def search(
        self,
        query: str,
        scope: RetrievalScope,
        *,
        top_k: int,
        filters: RetrievalFilters | None = None,
    ) -> list[RetrievedChunk]:
        if top_k < 1:
            raise ValueError("top_k must be at least 1")
        if not query.strip():
            return []
        if scope.is_empty:
            return []  # no readable documents: answer from nothing, never query broadly
        vector = self._embedder.embed_query(query)
        response = qdrant_call(
            lambda: self._client.query_points(
                collection_name=self._collection,
                query=vector,
                using=self._vector_name,
                query_filter=scope.qdrant_filter(filters),
                limit=top_k,
                with_payload=True,
                with_vectors=False,
            )
        )
        chunks = [
            chunk_from_payload(str(point.id), point.score, point.payload or {}, "dense")
            for point in response.points
        ]
        return enforce_scope(chunks, scope)
