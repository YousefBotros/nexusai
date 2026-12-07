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
* Version flags are flipped in v2 first, because v2 is the serving collection. If the legacy
  flip then fails, v2 is set back to its previous value and IndexWriteError is raised. The runner's
  existing _restore_flags then restores both collections, and the job is retried.
* If that revert also fails, IndexDivergenceError is raised. The job fails with the flags possibly
  differing between collections. A retry sets them again (the operation is idempotent), so the
  divergence is repaired by the retry. Until then, answers are served from v2 and stay correct.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, cast

from qdrant_client import QdrantClient, models

from nexusai.core.config import Settings
from nexusai.ingestion import vector_store as _vector_store
from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.metadata import DocumentMetadata, build_chunk_payload
from nexusai.ingestion.vector_store import QdrantVectorStore
from nexusai.rag.hybrid import IndexedChunk, ensure_collection_v2, upsert_chunks_v2
from nexusai.rag.sparse import encode


class IndexWriteError(RuntimeError):
    """A write to one of the two collections failed."""


class IndexDivergenceError(IndexWriteError):
    """A write failed and its revert also failed. Retrying the job repairs the flags."""


class HybridIndex:
    def __init__(
        self,
        legacy: QdrantVectorStore,
        *,
        legacy_collection: str,
        hybrid_collection: str,
        dense_size: int,
    ) -> None:
        self._legacy = legacy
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
        """Flip a version's flag: v2 first, then legacy, reverting v2 if legacy fails.

        The revert uses `not is_current`. That is the correct prior state for the runner's
        transitions: a version being activated was not current, and a version being deactivated
        was current.
        """
        try:
            self._set_v2_flag(version_id, is_current)
        except Exception as exc:
            raise IndexWriteError("hybrid collection flag update failed") from exc
        try:
            self._legacy.set_version_current(version_id, is_current)
        except Exception as exc:
            try:
                self._set_v2_flag(version_id, not is_current)
            except Exception as revert_exc:
                raise IndexDivergenceError(
                    "flag update failed and its revert failed; retry the job to repair"
                ) from revert_exc
            raise IndexWriteError(
                "legacy collection flag update failed; hybrid flag reverted"
            ) from exc

    def delete_document(self, document_id: uuid.UUID) -> None:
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
    def _v2_point_ids(self, version_id: uuid.UUID) -> list[str]:
        ids: list[str] = []
        offset: Any = None
        flt = models.Filter(
            must=[
                models.FieldCondition(
                    key="document_version_id", match=models.MatchValue(value=str(version_id))
                )
            ]
        )
        while True:
            points, offset = self._client.scroll(
                collection_name=self._v2,
                scroll_filter=flt,
                limit=256,
                offset=offset,
                with_payload=False,
                with_vectors=False,
            )
            ids.extend(str(p.id) for p in points)
            if offset is None:
                return ids

    def _remove_stale_v2(self, version_id: uuid.UUID, expected: set[str]) -> None:
        stale = [pid for pid in self._v2_point_ids(version_id) if pid not in expected]
        if stale:
            self._client.delete(
                collection_name=self._v2,
                points_selector=models.PointIdsList(
                    points=cast(list[models.ExtendedPointId], stale)
                ),
                wait=True,
            )

    def _set_v2_flag(self, version_id: uuid.UUID, is_current: bool) -> None:
        ids = self._v2_point_ids(version_id)
        if ids:
            self._client.set_payload(
                collection_name=self._v2,
                payload={"is_current": is_current},
                points=cast(list[models.ExtendedPointId], ids),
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
    )
