"""Qdrant collection management and idempotent chunk upserts."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any, cast

from qdrant_client import QdrantClient, models

from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.metadata import (
    DocumentMetadata,
    build_chunk_payload,
    deterministic_point_id,
)


class QdrantVectorStore:
    def __init__(
        self,
        url: str,
        *,
        api_key: str = "",
        collection_name: str = "nexusai_documents",
        vector_size: int = 1024,
        embedding_model: str = "jina-embeddings-v3",
        client: QdrantClient | None = None,
    ) -> None:
        self.collection_name = collection_name
        self.vector_size = vector_size
        self.embedding_model = embedding_model
        self._config_point_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"nexusai-embedding-config:{collection_name}")
        )
        self.client = client or QdrantClient(url=url, api_key=api_key or None, timeout=30)
        self._owns_client = client is None

    def ensure_collection(self) -> None:
        exists = self.client.collection_exists(self.collection_name)
        if not exists:
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config={
                    "dense": models.VectorParams(
                        size=self.vector_size, distance=models.Distance.COSINE
                    )
                },
                sparse_vectors_config={"sparse": models.SparseVectorParams()},
            )
        else:
            info = self.client.get_collection(self.collection_name)
            vectors_config = info.config.params.vectors
            if not isinstance(vectors_config, dict) or "dense" not in vectors_config:
                raise RuntimeError("collection does not define the named 'dense' vector")
            dense_config = vectors_config["dense"]
            if dense_config.size != self.vector_size:
                raise RuntimeError(
                    "Qdrant collection dimension does not match configured embedding dimension; "
                    "create a new collection and re-index"
                )
            marker = self.client.retrieve(
                collection_name=self.collection_name,
                ids=[self._config_point_id],
                with_payload=True,
                with_vectors=False,
            )
            if not marker:
                if (info.points_count or 0) > 0:
                    raise RuntimeError(
                        "Qdrant collection has points but no embedding configuration marker; "
                        "create a new collection instead of mixing unknown vectors"
                    )
                self._write_config_marker()
            else:
                payload = marker[0].payload or {}
                if (
                    payload.get("embedding_model") != self.embedding_model
                    or payload.get("embedding_dimensions") != self.vector_size
                ):
                    raise RuntimeError(
                        "Qdrant collection embedding model/dimension mismatch; "
                        "create a new collection and re-index"
                    )
        if not exists:
            self._write_config_marker()
        for field, schema in (
            ("org_id", models.PayloadSchemaType.KEYWORD),
            ("department_id", models.PayloadSchemaType.KEYWORD),
            ("document_id", models.PayloadSchemaType.KEYWORD),
            ("document_version_id", models.PayloadSchemaType.KEYWORD),
            ("is_current", models.PayloadSchemaType.BOOL),
        ):
            self.client.create_payload_index(
                collection_name=self.collection_name,
                field_name=field,
                field_schema=schema,
                wait=True,
            )

    def _write_config_marker(self) -> None:
        self.client.upsert(
            collection_name=self.collection_name,
            points=[
                models.PointStruct(
                    id=self._config_point_id,
                    vector={"dense": [1.0] + [0.0] * (self.vector_size - 1)},
                    payload={
                        "embedding_model": self.embedding_model,
                        "embedding_dimensions": self.vector_size,
                        "record_type": "nexusai_collection_config",
                    },
                )
            ],
            wait=True,
        )

    @staticmethod
    def point_id(document_version_id: uuid.UUID, chunk_index: int) -> str:
        return deterministic_point_id(document_version_id, chunk_index)

    def upsert_chunks(
        self,
        metadata: DocumentMetadata,
        chunks: Sequence[DocumentChunk],
        vectors: Sequence[list[float]],
    ) -> list[str]:
        if len(chunks) != len(vectors):
            raise ValueError("each chunk must have exactly one embedding")
        point_ids = [self.point_id(metadata.document_version_id, chunk.index) for chunk in chunks]
        points = [
            models.PointStruct(
                id=point_id,
                vector={"dense": vector},
                payload=build_chunk_payload(metadata, chunk),
            )
            for point_id, chunk, vector in zip(point_ids, chunks, vectors, strict=True)
        ]
        if points:
            self.client.upsert(collection_name=self.collection_name, points=points, wait=True)
        self._remove_stale_points(metadata.document_version_id, set(point_ids))
        return point_ids

    def set_version_current(self, version_id: uuid.UUID, is_current: bool) -> None:
        point_ids = self._point_ids_for_version(version_id)
        if not point_ids:
            return
        self.client.set_payload(
            collection_name=self.collection_name,
            payload={"is_current": is_current},
            points=cast(
                list[models.ExtendedPointId], point_ids
            ),  # Qdrant point ids are UUID strings
            wait=True,
        )

    def deactivate_document_versions_except(
        self, document_id: uuid.UUID, keep_version_id: uuid.UUID
    ) -> None:
        for version_id in self._version_ids_for_document(document_id):
            if version_id != keep_version_id:
                self.set_version_current(version_id, False)

    def delete_version(self, version_id: uuid.UUID) -> None:
        self.client.delete(
            collection_name=self.collection_name,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="document_version_id",
                            match=models.MatchValue(value=str(version_id)),
                        )
                    ]
                )
            ),
            wait=True,
        )

    def delete_document(self, document_id: uuid.UUID) -> None:
        self.client.delete(
            collection_name=self.collection_name,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="document_id", match=models.MatchValue(value=str(document_id))
                        )
                    ]
                )
            ),
            wait=True,
        )

    def _point_ids_for_version(self, version_id: uuid.UUID) -> list[str]:
        ids: list[str] = []
        offset: Any = None
        while True:
            points, offset = self.client.scroll(
                collection_name=self.collection_name,
                scroll_filter=self._version_filter(version_id),
                limit=256,
                offset=offset,
                with_payload=False,
                with_vectors=False,
            )
            ids.extend(str(point.id) for point in points)
            if offset is None:
                return ids

    def _version_ids_for_document(self, document_id: uuid.UUID) -> set[uuid.UUID]:
        ids: set[uuid.UUID] = set()
        offset: Any = None
        while True:
            points, offset = self.client.scroll(
                collection_name=self.collection_name,
                scroll_filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="document_id", match=models.MatchValue(value=str(document_id))
                        )
                    ]
                ),
                limit=256,
                offset=offset,
                with_payload=["document_version_id"],
                with_vectors=False,
            )
            for point in points:
                raw = (point.payload or {}).get("document_version_id")
                if raw:
                    ids.add(uuid.UUID(str(raw)))
            if offset is None:
                return ids

    def _remove_stale_points(self, version_id: uuid.UUID, expected: set[str]) -> None:
        stale = [
            point_id
            for point_id in self._point_ids_for_version(version_id)
            if point_id not in expected
        ]
        if stale:
            self.client.delete(
                collection_name=self.collection_name,
                points_selector=models.PointIdsList(
                    points=cast(
                        list[models.ExtendedPointId], stale
                    )  # Qdrant point ids are UUID strings
                ),
                wait=True,
            )

    @staticmethod
    def _version_filter(version_id: uuid.UUID) -> models.Filter:
        return models.Filter(
            must=[
                models.FieldCondition(
                    key="document_version_id",
                    match=models.MatchValue(value=str(version_id)),
                )
            ]
        )

    def close(self) -> None:
        if self._owns_client:
            self.client.close()
