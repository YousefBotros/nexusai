"""P9-02: when the sparse side of hybrid search fails, retrieval answers from dense alone; when
Qdrant itself is unreachable, or a result breaks the scope, nothing is retried another way."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from prometheus_client import REGISTRY
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from nexusai.cache import Cache, MemoryStore
from nexusai.llm.fake import FakeLLM
from nexusai.rag.dense import FallbackResults, RetrievedChunk, chunk_from_payload
from nexusai.rag.hybrid import HybridRetriever
from nexusai.rag.scope import RetrievalScope, RetrievalScopeError
from nexusai.services.answers import AnswerService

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


def test_the_fallback_result_is_marked_as_degraded() -> None:
    chunks = retriever(Qdrant(sparse_rejected())).search("hotel limit", SCOPE, top_k=3)

    assert isinstance(chunks, FallbackResults)


def test_a_dense_answer_without_any_failure_is_not_marked() -> None:
    """A query with no sparse terms is answered by dense alone too; that is not a fallback."""
    qdrant = Qdrant(sparse_rejected())

    chunks = retriever(qdrant).search("!!! ???", SCOPE, top_k=3)

    assert qdrant.queries == ["dense"]
    assert not isinstance(chunks, FallbackResults)


class Store:
    """A retriever that counts searches; `degraded` returns the fallback marker."""

    def __init__(self, *, degraded: bool) -> None:
        self.degraded = degraded
        self.searches = 0

    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]:
        self.searches += 1
        chunks = [chunk_from_payload(str(uuid.uuid4()), 0.5, Point().payload, "dense")]
        return FallbackResults(chunks) if self.degraded else chunks


def searches_for_two_identical_questions(store: Store) -> int:
    service = AnswerService(retriever=store, llm=FakeLLM([]), cache=Cache(MemoryStore()))
    service._retrieve("hotel limit", SCOPE)  # noqa: SLF001
    service._retrieve("hotel limit", SCOPE)  # noqa: SLF001
    return store.searches


def test_a_full_retrieval_is_cached() -> None:
    """The control for the test below: the same setup does cache a normal result."""
    assert searches_for_two_identical_questions(Store(degraded=False)) == 1


def test_a_degraded_retrieval_is_not_cached() -> None:
    """P9-03 with P9-02: the next question searches again, so a recovered sparse side is used at
    once rather than after the cache TTL."""
    assert searches_for_two_identical_questions(Store(degraded=True)) == 2
