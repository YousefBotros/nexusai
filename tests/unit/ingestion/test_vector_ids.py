from uuid import uuid4

from nexusai.ingestion.vector_store import QdrantVectorStore


def test_point_ids_are_deterministic_and_version_scoped() -> None:
    version_id = uuid4()
    first = QdrantVectorStore.point_id(version_id, 4)
    assert first == QdrantVectorStore.point_id(version_id, 4)
    assert first != QdrantVectorStore.point_id(version_id, 5)
    assert first != QdrantVectorStore.point_id(uuid4(), 4)
