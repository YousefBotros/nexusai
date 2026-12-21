"""Dual-write index: each indexed version goes to the legacy AND the hybrid v2 collection.

The ingestion runner talks to one object that implements the IndexClient protocol. This class is
that object. It keeps the Phase 2 runner unchanged and adds the v2 collection behind the same calls.

Why this design:
* Embeddings are computed once by the runner and reused here for both collections.
* Sparse vectors are computed once per chunk here, from the same chunk text as the dense vector.
* Point IDs come from the same deterministic function, so a chunk has the same ID in both places.
* The answer path reads only v2. The legacy collection is kept so existing data and evaluation
  remain available. Nothing is migrated or deleted automatically.

Partial failure (Qdrant has no transaction across two collections):
* Content writes are idempotent. A failure part-way through an upsert raises, the job fails,
  and a retry rewrites the same deterministic IDs. Stale points are removed after each upsert.
* set_version_current() records the actual is_current value of every v2 point of the version
  BEFORE it writes. It does not assume what the previous value was: the runner's restore path
  passes the version's real prior state (which can be True or False), and a version may have
  mixed flags. If a later step fails, the recorded values are written back point by point.
* Order: v2 is flipped first (it is the serving collection), then the legacy collection. If the
  legacy flip fails, v2 is restored to the recorded state and IndexWriteError is raised. The
  runner's _restore_flags then restores the other flags it has already switched.
* If restoring v2 also fails, IndexDivergenceError is raised. The state is then uncertain and the
  job fails; a retry sets the flags again (the operation is idempotent) and repairs it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from typing import Any, cast

from qdrant_client import QdrantClient, models

from nexusai.cache import cache_from_settings
from nexusai.core.config import Settings
from nexusai.ingestion import vector_store as _vector_store
from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.metadata import DocumentMetadata, build_chunk_payload
from nexusai.ingestion.vector_store import QdrantVectorStore
from nexusai.rag.hybrid import IndexedChunk, ensure_collection_v2, upsert_chunks_v2
from nexusai.rag.sparse import encode


class IndexWriteError(RuntimeError):
    """A write to one of the two collections failed, and the hybrid side was restored if needed."""


class IndexDivergenceError(IndexWriteError):
    """A write failed and restoring the recorded state also failed. Retrying the job repairs it."""


def _version_filter(version_id: uuid.UUID) -> models.Filter:
    return models.Filter(
        must=[
            models.FieldCondition(
                key="document_version_id", match=models.MatchValue(value=str(version_id))
            )
        ]
    )


class HybridIndex:
    def __init__(
        self,
        legacy: QdrantVectorStore,
        *,
        legacy_collection: str,
        hybrid_collection: str,
        dense_size: int,
        on_write: Callable[[], None] | None = None,
    ) -> None:
        self._legacy = legacy
        # Called after every write to the serving collection, success or not: it bumps the
        # retrieval cache's index generation (P9-03), so no cached result outlives a change.
        self._on_write = on_write or (lambda: None)
        self._legacy_name = legacy_collection
        self._client: QdrantClient = legacy.client
        self._v2 = hybrid_collection
        self._dense_size = dense_size

    @property
    def hybrid_collection(self) -> str:
        return self._v2

    # ---- IndexClient protocol ---------------------------------------------------------------
    def ensure_collection(self) -> None:
        self._legacy.ensure_collection()
        ensure_collection_v2(self._client, self._v2, self._dense_size)

    def upsert_chunks(
        self,
        metadata: DocumentMetadata,
        chunks: Sequence[DocumentChunk],
        vectors: Sequence[list[float]],
    ) -> list[str]:
        try:
            return self._upsert_chunks(metadata, chunks, vectors)
        finally:
            self._on_write()

    def _upsert_chunks(
        self,
        metadata: DocumentMetadata,
        chunks: Sequence[DocumentChunk],
        vectors: Sequence[list[float]],
    ) -> list[str]:
        if len(chunks) != len(vectors):
            raise ValueError("each chunk must have exactly one embedding")
        point_ids = [
            QdrantVectorStore.point_id(metadata.document_version_id, c.index) for c in chunks
        ]
        indexed = [
            IndexedChunk(
                point_id=point_id,
                dense_vector=vector,
                sparse=encode(chunk.text),  # computed once, from the same text as the dense vector
                payload=build_chunk_payload(metadata, chunk),
            )
            for point_id, chunk, vector in zip(point_ids, chunks, vectors, strict=True)
        ]
        # v2 first: it is the serving collection. Both writes are idempotent, so a retry is safe.
        try:
            upsert_chunks_v2(self._client, self._v2, indexed)
            self._remove_stale_v2(metadata.document_version_id, set(point_ids))
        except Exception as exc:
            raise IndexWriteError("hybrid collection write failed") from exc
        try:
            self._legacy.upsert_chunks(metadata, chunks, vectors)
        except Exception as exc:
            raise IndexWriteError("legacy collection write failed") from exc
        return point_ids

    def set_version_current(self, version_id: uuid.UUID, is_current: bool) -> None:
        try:
            self._set_version_current(version_id, is_current)
        finally:
            self._on_write()

    def _set_version_current(self, version_id: uuid.UUID, is_current: bool) -> None:
        """Set a version's flag in both collections, restoring the recorded v2 state on failure."""
        prior = self._v2_flags(version_id)  # recorded before anything is written
        try:
            self._write_v2_flags(prior, is_current)
        except Exception as exc:
            self._restore_v2(
                prior, cause=exc
            )  # best effort; raises IndexDivergenceError if it fails
            raise IndexWriteError(
                "hybrid collection flag update failed; hybrid flags restored"
            ) from exc
        try:
            self._legacy.set_version_current(version_id, is_current)
        except Exception as exc:
            self._restore_v2(prior, cause=exc)
            raise IndexWriteError(
                "legacy collection flag update failed; hybrid flags restored"
            ) from exc

    def delete_document(self, document_id: uuid.UUID) -> None:
        try:
            self._delete_document(document_id)
        finally:
            self._on_write()

    def _delete_document(self, document_id: uuid.UUID) -> None:
        """Remove a document's points from both collections. A missing collection is skipped."""
        selector = models.FilterSelector(
            filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="document_id", match=models.MatchValue(value=str(document_id))
                    )
                ]
            )
        )
        if self._client.collection_exists(self._v2):
            self._client.delete(collection_name=self._v2, points_selector=selector, wait=True)
        if self._client.collection_exists(self._legacy_name):
            self._legacy.delete_document(document_id)

    def close(self) -> None:
        self._legacy.close()

    # ---- internals ----------------------------------------------------------------------------
    def _v2_scroll(self, version_id: uuid.UUID, *, with_payload: bool) -> list[Any]:
        points: list[Any] = []
        offset: Any = None
        while True:
            batch, offset = self._client.scroll(
                collection_name=self._v2,
                scroll_filter=_version_filter(version_id),
                limit=256,
                offset=offset,
                with_payload=["is_current"] if with_payload else False,
                with_vectors=False,
            )
            points.extend(batch)
            if offset is None:
                return points

    def _v2_flags(self, version_id: uuid.UUID) -> dict[str, bool]:
        """The actual is_current value of every v2 point of this version, point by point."""
        return {
            str(p.id): bool((p.payload or {}).get("is_current", False))
            for p in self._v2_scroll(version_id, with_payload=True)
        }

    def _write_v2_flags(self, prior: dict[str, bool], is_current: bool) -> None:
        if prior:
            self._client.set_payload(
                collection_name=self._v2,
                payload={"is_current": is_current},
                points=cast(list[models.ExtendedPointId], list(prior)),
                wait=True,
            )

    def _restore_v2(self, prior: dict[str, bool], *, cause: BaseException) -> None:
        """Write the recorded per-point values back. Raises IndexDivergenceError if that fails."""
        try:
            for value in (True, False):
                ids = [pid for pid, was in prior.items() if was is value]
                if ids:
                    self._client.set_payload(
                        collection_name=self._v2,
                        payload={"is_current": value},
                        points=cast(list[models.ExtendedPointId], ids),
                        wait=True,
                    )
        except Exception as revert_exc:
            raise IndexDivergenceError(
                "flag update failed and restoring the hybrid flags also failed; "
                "the state is uncertain until the job is retried"
            ) from revert_exc

    def _remove_stale_v2(self, version_id: uuid.UUID, expected: set[str]) -> None:
        stale = [
            str(p.id)
            for p in self._v2_scroll(version_id, with_payload=False)
            if str(p.id) not in expected
        ]
        if stale:
            self._client.delete(
                collection_name=self._v2,
                points_selector=models.PointIdsList(
                    points=cast(list[models.ExtendedPointId], stale)
                ),
                wait=True,
            )


def build_hybrid_index(settings: Settings) -> HybridIndex:
    # Looked up at call time so the module-level class can be substituted (see tests).
    legacy = _vector_store.QdrantVectorStore(
        settings.qdrant_url,
        api_key=settings.qdrant_api_key,
        collection_name=settings.qdrant_collection,
        vector_size=settings.jina_embed_dimensions,
        embedding_model=settings.jina_embed_model,
    )
    return HybridIndex(
        legacy,
        legacy_collection=settings.qdrant_collection,
        hybrid_collection=settings.qdrant_hybrid_collection,
        dense_size=settings.jina_embed_dimensions,
        on_write=_cache.bump_generation if (_cache := cache_from_settings(settings)) else None,
    )
