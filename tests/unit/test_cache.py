"""P9-03: the cache stores, the query-embedding cache and the retrieval cache key."""

from __future__ import annotations

import uuid

import pytest
from prometheus_client import REGISTRY
from redis.exceptions import ConnectionError as RedisConnectionError

from nexusai.cache import (
    Cache,
    CachedQueryEmbedder,
    MemoryStore,
    decode_chunks,
    encode_chunks,
    retrieval_key,
)
from nexusai.rag.dense import RetrievedChunk
from nexusai.rag.scope import RetrievalScope
from nexusai.resilience import BreakerState, breaker, configure_breakers


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class CountingEmbedder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed_query(self, text: str) -> list[float]:
        self.calls.append(text)
        return [0.25, -0.5, 1.0]


class DownStore:
    def __init__(self) -> None:
        self.calls = 0

    def get(self, key: str) -> bytes | None:
        self.calls += 1
        raise RedisConnectionError("down")

    def set(self, key: str, value: bytes, ttl_seconds: int) -> None:
        self.calls += 1
        raise RedisConnectionError("down")

    def incr(self, key: str) -> int:
        raise RedisConnectionError("down")


def counted(cache: str, result: str) -> float:
    labels = {"cache": cache, "result": result}
    return REGISTRY.get_sample_value("nexusai_cache_requests_total", labels) or 0.0


def test_entries_expire_after_their_ttl() -> None:
    clock = Clock()
    store = MemoryStore(clock=clock)
    store.set("k", b"v", ttl_seconds=10)

    clock.now = 9
    assert store.get("k") == b"v"
    clock.now = 10
    assert store.get("k") is None


def test_the_memory_store_is_bounded() -> None:
    store = MemoryStore(max_entries=2)
    for key in ("a", "b", "c"):
        store.set(key, b"v", ttl_seconds=60)

    assert (store.get("a"), store.get("c")) == (None, b"v")


def test_a_repeated_question_is_embedded_once() -> None:
    inner = CountingEmbedder()
    embedder = CachedQueryEmbedder(
        inner, Cache(MemoryStore()), model="m", dimensions=3, ttl_seconds=60
    )

    first = embedder.embed_query("hotel limit")
    second = embedder.embed_query("hotel limit")

    assert first == second == [0.25, -0.5, 1.0]
    assert inner.calls == ["hotel limit"]


def test_another_model_does_not_reuse_an_embedding() -> None:
    cache = Cache(MemoryStore())
    inner = CountingEmbedder()
    for model in ("m1", "m2"):
        CachedQueryEmbedder(inner, cache, model=model, dimensions=3, ttl_seconds=60).embed_query(
            "hotel limit"
        )

    assert len(inner.calls) == 2


def scope(org: uuid.UUID, *docs: uuid.UUID, user: uuid.UUID | None = None) -> RetrievalScope:
    return RetrievalScope(org_id=org, user_id=user or uuid.uuid4(), document_ids=frozenset(docs))


def test_colleagues_with_the_same_permissions_share_a_retrieval_key() -> None:
    org, doc = uuid.uuid4(), uuid.uuid4()

    assert retrieval_key(1, scope(org, doc), "q", [8]) == retrieval_key(
        1, scope(org, doc), "q", [8]
    )


def test_any_difference_in_scope_query_pipeline_or_generation_changes_the_key() -> None:
    org, doc, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    base = retrieval_key(1, scope(org, doc), "q", [8])

    assert retrieval_key(1, scope(org, doc, other), "q", [8]) != base
    assert retrieval_key(1, scope(uuid.uuid4(), doc), "q", [8]) != base
    assert retrieval_key(1, scope(org, doc), "q2", [8]) != base
    assert retrieval_key(1, scope(org, doc), "q", [5]) != base
    assert retrieval_key(2, scope(org, doc), "q", [8]) != base


def test_chunks_survive_the_round_trip_and_a_corrupt_entry_is_ignored() -> None:
    chunk = RetrievedChunk(
        point_id="p",
        org_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        chunk_index=2,
        page=3,
        section="3. Limits",
        text="The hotel limit is 5000 EGP.",
        score=0.7,
        retriever="hybrid",
    )

    assert decode_chunks(encode_chunks([chunk])) == [chunk]
    assert decode_chunks(b"not json") is None


def test_with_redis_down_the_cache_is_bypassed_and_counted() -> None:
    cache = Cache(DownStore())
    before = counted("embedding", "error")

    assert cache.get("embedding", "k") is None
    cache.set("embedding", "k", b"v", 60)  # no exception
    assert cache.generation() is None  # so nothing is cached without a generation

    assert counted("embedding", "error") == before + 2


def test_a_dead_redis_is_skipped_once_its_breaker_opens() -> None:
    configure_breakers(failure_threshold=2, reset_after=60)
    store = DownStore()
    cache = Cache(store)
    for _ in range(5):
        cache.get("retrieval", "k")

    assert breaker("redis_cache").state is BreakerState.OPEN
    assert store.calls == 2


def test_every_index_write_bumps_the_generation_even_when_it_fails() -> None:
    from qdrant_client import QdrantClient

    from nexusai.ingestion.hybrid_index import HybridIndex
    from nexusai.ingestion.vector_store import QdrantVectorStore

    bumps: list[int] = []
    client = QdrantClient(":memory:")
    index = HybridIndex(
        QdrantVectorStore("unused", client=client, collection_name="legacy", vector_size=3),
        legacy_collection="legacy",
        hybrid_collection="v2",
        dense_size=3,
        on_write=lambda: bumps.append(1),
    )

    index.delete_document(uuid.uuid4())  # collections missing: skipped, still a write attempt
    with pytest.raises(Exception):  # noqa: B017 - which error is not under test
        index.set_version_current(uuid.uuid4(), True)  # the v2 collection does not exist

    assert len(bumps) == 2
