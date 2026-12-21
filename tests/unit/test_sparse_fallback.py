"""P9-02: when the sparse side of hybrid search fails, retrieval answers from dense alone; when
Qdrant itself is unreachable, or a result breaks the scope, nothing is retried another way."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from prometheus_client import REGISTRY
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from nexusai.rag.hybrid import HybridRetriever
from nexusai.rag.scope import RetrievalScope, RetrievalScopeError

ORG, USER, DOC = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
SCOPE = RetrievalScope(org_id=ORG, user_id=USER, document_ids=frozenset({DOC}))


class Point:
    def __init__(self, org: uuid.UUID = ORG) -> None:
        self.id = str(uuid.uuid4())
        self.score = 0.5
        self.payload = {
            "org_id": str(org),
            "document_id": str(DOC),
            "document_version_id": str(uuid.uuid4()),
            "chunk_index": 0,
            "page": 1,
            "section": None,
            "text": "The hotel limit is 5000 EGP.",
        }


class Result:
    def __init__(self, points: list[Point]) -> None:
        self.points = points


class Qdrant:
    """Fails fused (prefetch) queries with `error`; answers plain dense queries."""

    def __init__(self, error: Exception, dense: list[Point] | None = None) -> None:
        self.error = error
        self.dense = dense if dense is not None else [Point()]
        self.queries: list[str] = []

    def query_points(self, **kwargs: Any) -> Result:
        kind = "hybrid" if kwargs.get("prefetch") else kwargs.get("using", "?")
        self.queries.append(kind)
        if kind == "hybrid":
            raise self.error
        return Result(self.dense)


class Embedder:
    def embed_query(self, text: str) -> list[float]:
        return [0.1, 0.2]


def retriever(qdrant: Qdrant) -> HybridRetriever:
    return HybridRetriever(qdrant, Embedder(), collection_name="c")  # type: ignore[arg-type]


def sparse_rejected() -> UnexpectedResponse:
    return UnexpectedResponse(400, "Bad Request", b'{"status":"bad sparse"}', httpx.Headers())


def test_a_failed_sparse_query_falls_back_to_dense() -> None:
    qdrant = Qdrant(sparse_rejected())
    before = REGISTRY.get_sample_value("nexusai_degraded_total", {"component": "sparse"}) or 0

    chunks = retriever(qdrant).search("hotel limit", SCOPE, top_k=3)

    assert qdrant.queries == ["hybrid", "dense"]
    assert [c.retriever for c in chunks] == ["dense"]
    after = REGISTRY.get_sample_value("nexusai_degraded_total", {"component": "sparse"})
    assert after == before + 1


def test_an_unreachable_qdrant_is_not_retried_as_dense() -> None:
    qdrant = Qdrant(ResponseHandlingException(httpx.ConnectError("refused")))

    with pytest.raises(ResponseHandlingException):
        retriever(qdrant).search("hotel limit", SCOPE, top_k=3)
    # one hybrid attempt per retry, never a dense one
    assert set(qdrant.queries) == {"hybrid"}


def test_a_scope_violation_in_the_dense_fallback_still_raises() -> None:
    qdrant = Qdrant(sparse_rejected(), dense=[Point(org=uuid.uuid4())])

    with pytest.raises(RetrievalScopeError):
        retriever(qdrant).search("hotel limit", SCOPE, top_k=3)
