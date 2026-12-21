"""Query-embedding and retrieval caches (P9-03, ADR-0016).

Two caches, both in Redis so every API process shares them:

- **Query embeddings**, keyed by a hash of (model, dimensions, task, text). An embedding depends
  on nothing else, so the entry is safe to share between users and organizations: a hit only
  ever returns the vector of the text the caller sent. Saves a Jina call per repeated question.
- **Retrieval results** (after rerank), keyed by a hash of (index generation, org, the exact set
  of documents the caller may read, the query, the pipeline settings). Two users share an entry
  only when their permission scopes are identical, so a result is never shown to a scope it was
  not computed for. A hit is still passed through `enforce_scope`.

Invalidation: every write to the serving collection bumps one global index generation, which is
part of every retrieval key, so old entries are never read again; a short TTL is the backstop if
the bump itself fails.

Redis failure: the cache is bypassed (a miss, nothing stored), counted, and kept behind its own
circuit breaker so a dead Redis costs at most a short timeout per request until the breaker opens.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from array import array
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import asdict
from typing import Any, Protocol

import redis
from redis.exceptions import RedisError

from nexusai.core.config import Settings
from nexusai.observability.metrics import CACHE_REQUESTS, DEGRADED
from nexusai.rag.dense import QueryEmbedder, RetrievedChunk
from nexusai.rag.scope import RetrievalScope
from nexusai.resilience import CircuitOpenError, RetryPolicy, breaker, call

logger = logging.getLogger(__name__)

PREFIX = "nexusai:cache"
GENERATION_KEY = f"{PREFIX}:index_generation"


class KeyValueStore(Protocol):
    def get(self, key: str) -> bytes | None: ...

    def set(self, key: str, value: bytes, ttl_seconds: int) -> None: ...

    def incr(self, key: str) -> int: ...


class MemoryStore:
    """Per process, bounded (least recently used out). For tests and single-process dev."""

    def __init__(self, max_entries: int = 10_000, clock: Any = time.monotonic) -> None:
        self._data: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._max = max_entries
        self._clock = clock
        self._lock = threading.Lock()

    def get(self, key: str) -> bytes | None:
        with self._lock:
            found = self._data.get(key)
            if found is None:
                return None
            expires, value = found
            if expires <= self._clock():
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key: str, value: bytes, ttl_seconds: int) -> None:
        with self._lock:
            self._data[key] = (self._clock() + ttl_seconds, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def incr(self, key: str) -> int:
        with self._lock:
            current = int(self._data.get(key, (float("inf"), b"0"))[1])
            self._data[key] = (float("inf"), str(current + 1).encode())
            return current + 1


class RedisStore:
    def __init__(self, client: redis.Redis) -> None:
        self._client = client

    @classmethod
    def from_url(cls, url: str, *, timeout_s: float = 0.5) -> RedisStore:
        # Short timeouts: a cache that waits longer than the work it saves is worse than none.
        return cls(
            redis.Redis.from_url(url, socket_timeout=timeout_s, socket_connect_timeout=timeout_s)
        )

    def get(self, key: str) -> bytes | None:
        value = self._client.get(key)
        return value if isinstance(value, bytes) else None

    def set(self, key: str, value: bytes, ttl_seconds: int) -> None:
        self._client.set(key, value, ex=ttl_seconds)

    def incr(self, key: str) -> int:
        return int(self._client.incr(key))


def _redis_transient(exc: BaseException) -> bool:
    return isinstance(exc, RedisError)


class Cache:
    """Fail-open access to a store: errors become misses, behind the `redis_cache` breaker."""

    def __init__(self, store: KeyValueStore) -> None:
        self._store = store

    def _call(self, fn: Any) -> Any:
        return call(
            fn,
            breaker=breaker("redis_cache"),
            policy=RetryPolicy(attempts=1),
            is_transient=_redis_transient,
        )

    def _bypassed(self, name: str, exc: BaseException) -> None:
        CACHE_REQUESTS.labels(name, "error").inc()
        DEGRADED.labels("cache").inc()
        logger.warning("cache bypassed (%s)", type(exc).__name__)

    def get(self, name: str, key: str) -> bytes | None:
        try:
            found: bytes | None = self._call(lambda: self._store.get(key))
        except (RedisError, CircuitOpenError) as exc:
            self._bypassed(name, exc)
            return None
        CACHE_REQUESTS.labels(name, "hit" if found is not None else "miss").inc()
        return found

    def set(self, name: str, key: str, value: bytes, ttl_seconds: int) -> None:
        try:
            self._call(lambda: self._store.set(key, value, ttl_seconds))
        except (RedisError, CircuitOpenError) as exc:
            self._bypassed(name, exc)

    def generation(self) -> int | None:
        """The current index generation; None if the store cannot be read (then do not cache)."""
        try:
            raw = self._call(lambda: self._store.get(GENERATION_KEY))
        except (RedisError, CircuitOpenError):
            return None
        return int(raw) if raw is not None else 0

    def bump_generation(self) -> None:
        """Called after every write to the serving collection. Best effort: if it fails, cached
        retrievals can be stale for at most the retrieval TTL."""
        try:
            self._store.incr(GENERATION_KEY)
        except RedisError as exc:
            logger.warning("index generation not bumped (%s)", type(exc).__name__)


_memory_store = MemoryStore()


def reset_memory_cache() -> None:
    global _memory_store
    _memory_store = MemoryStore()


def cache_from_settings(settings: Settings) -> Cache | None:
    if not settings.cache_enabled:
        return None
    if settings.security_state_backend == "memory":
        # One store per process, so ingestion's generation bump reaches the answer path.
        return Cache(_memory_store)
    return Cache(RedisStore.from_url(settings.redis_url, timeout_s=settings.redis_timeout_seconds))


def _digest(parts: Sequence[Any]) -> str:
    return hashlib.sha256(json.dumps(list(parts), sort_keys=True).encode()).hexdigest()


# --- query embeddings -------------------------------------------------------------------------


class CachedQueryEmbedder:
    """Wraps a query embedder. The key is the content and the model, nothing about the caller."""

    def __init__(
        self, inner: QueryEmbedder, cache: Cache, *, model: str, dimensions: int, ttl_seconds: int
    ) -> None:
        self._inner = inner
        self._cache = cache
        self._model = model
        self._dimensions = dimensions
        self._ttl = ttl_seconds

    def embed_query(self, text: str) -> list[float]:
        key = f"{PREFIX}:embedding:{_digest([self._model, self._dimensions, 'query', text])}"
        found = self._cache.get("embedding", key)
        if found is not None:
            vector = array("d")
            vector.frombytes(found)
            if len(vector) == self._dimensions:
                return vector.tolist()
        result = self._inner.embed_query(text)
        self._cache.set("embedding", key, array("d", result).tobytes(), self._ttl)
        return result


# --- retrieval results ------------------------------------------------------------------------


def scope_hash(scope: RetrievalScope) -> str:
    """The permission scope as a hash: the organization and the exact readable document set.
    The user is not part of it, so colleagues with identical permissions share entries."""
    return _digest([str(scope.org_id), sorted(str(d) for d in scope.document_ids)])


def retrieval_key(
    generation: int, scope: RetrievalScope, query: str, pipeline: Sequence[Any]
) -> str:
    return (
        f"{PREFIX}:retrieval:{scope.org_id}:"
        f"{_digest([generation, scope_hash(scope), query, list(pipeline)])}"
    )


def encode_chunks(chunks: Sequence[RetrievedChunk]) -> bytes:
    rows = []
    for chunk in chunks:
        row = asdict(chunk)
        for key in ("org_id", "document_id", "document_version_id"):
            row[key] = str(row[key])
        rows.append(row)
    return json.dumps(rows).encode()


def decode_chunks(raw: bytes) -> list[RetrievedChunk] | None:
    """None if the entry is unreadable: it is then ignored like a miss."""
    import uuid

    try:
        return [
            RetrievedChunk(
                **{
                    **row,
                    "org_id": uuid.UUID(row["org_id"]),
                    "document_id": uuid.UUID(row["document_id"]),
                    "document_version_id": uuid.UUID(row["document_version_id"]),
                }
            )
            for row in json.loads(raw)
        ]
    except (ValueError, TypeError, KeyError):
        return None
