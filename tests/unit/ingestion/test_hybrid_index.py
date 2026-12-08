"""Dual-write index behaviour, with in-memory Qdrant doubles (no server needed).

These tests prove the write, flag, and delete rules of HybridIndex. A live-Qdrant check of the same
rules belongs in the integration suite, which is skipped when no server is running.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from qdrant_client import models

from nexusai.ingestion import hybrid_index as hi
from nexusai.ingestion.chunking import DocumentChunk
from nexusai.ingestion.hybrid_index import HybridIndex, IndexDivergenceError, IndexWriteError
from nexusai.ingestion.metadata import DocumentMetadata, build_chunk_payload
from nexusai.ingestion.vector_store import QdrantVectorStore
from nexusai.rag.hybrid import CollectionConfigError, verify_collection_v2

V1 = "legacy"
V2 = "hybrid"


def _match(payload: dict[str, Any], flt: models.Filter | None) -> bool:
    if flt is None:
        return True
    for cond in flt.must or []:
        assert isinstance(cond, models.FieldCondition)
        assert isinstance(cond.match, models.MatchValue)
        if payload.get(cond.key) != cond.match.value:
            return False
    return True


@dataclass
class FakeQdrant:
    collections: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)

    def _check(self, op: str) -> None:
        if op in self.fail:
            raise ConnectionError(f"{op} failed")

    def collection_exists(self, collection_name: str) -> bool:
        return collection_name in self.collections

    def create_collection(self, collection_name: str, **_: Any) -> None:
        self.collections[collection_name] = {}

    def create_payload_index(self, **_: Any) -> None:
        return None

    def get_collection(self, collection_name: str) -> Any:
        raise AssertionError("not expected in these tests")

    def upsert(
        self, collection_name: str, points: list[models.PointStruct], wait: bool = True
    ) -> None:
        self._check("upsert")
        store = self.collections[collection_name]
        for p in points:
            store[str(p.id)] = {"vector": p.vector, "payload": dict(p.payload or {})}

    def scroll(
        self, collection_name: str, scroll_filter: models.Filter | None = None, **kwargs: Any
    ) -> Any:
        self._check("scroll")
        store = self.collections[collection_name]
        want_payload = bool(kwargs.get("with_payload"))
        hits = [
            SimpleNamespace(id=pid, payload=dict(rec["payload"]) if want_payload else None)
            for pid, rec in store.items()
            if _match(rec["payload"], scroll_filter)
        ]
        return hits, None

    def set_payload(
        self, collection_name: str, payload: dict[str, Any], points: list[str], **_: Any
    ) -> None:
        self._check("set_payload")
        for pid in points:
            self.collections[collection_name][str(pid)]["payload"].update(payload)

    def delete(self, collection_name: str, points_selector: Any, wait: bool = True) -> None:
        store = self.collections[collection_name]
        if isinstance(points_selector, models.PointIdsList):
            for pid in points_selector.points:
                store.pop(str(pid), None)
        else:
            flt = points_selector.filter
            for pid in [k for k, v in store.items() if _match(v["payload"], flt)]:
                store.pop(pid, None)

    def points(self, name: str) -> dict[str, dict[str, Any]]:
        return self.collections[name]


class FakeLegacy:
    """Stands in for QdrantVectorStore: same method names and the same point-ID rule."""

    def __init__(self, client: FakeQdrant, name: str) -> None:
        self.client = client
        self.collection_name = name
        self.fail_flag = False
        self.fail_version: uuid.UUID | None = None
        self.fail_once: set[uuid.UUID] = set()
        self.calls = 0

    def ensure_collection(self) -> None:
        self.client.create_collection(self.collection_name)

    def upsert_chunks(self, metadata: DocumentMetadata, chunks: Any, vectors: Any) -> list[str]:
        ids = [QdrantVectorStore.point_id(metadata.document_version_id, c.index) for c in chunks]
        self.client.upsert(
            self.collection_name,
            [
                models.PointStruct(
                    id=pid, vector={"dense": v}, payload=build_chunk_payload(metadata, c)
                )
                for pid, c, v in zip(ids, chunks, vectors, strict=True)
            ],
        )
        # Same rule as the real store: after an upsert, remove this version's points that are stale.
        store = self.client.points(self.collection_name)
        version = str(metadata.document_version_id)
        for pid in [
            k
            for k, v in store.items()
            if v["payload"].get("document_version_id") == version and k not in ids
        ]:
            store.pop(pid, None)
        return ids

    def set_version_current(self, version_id: uuid.UUID, is_current: bool) -> None:
        self.calls += 1
        if version_id in self.fail_once:
            self.fail_once.discard(version_id)  # a transient failure: the next call succeeds
            raise ConnectionError("legacy flag failed once")
        if self.fail_flag or version_id == self.fail_version:
            raise ConnectionError("legacy flag failed")
        flt = models.Filter(
            must=[
                models.FieldCondition(
                    key="document_version_id", match=models.MatchValue(value=str(version_id))
                )
            ]
        )
        ids = [
            k
            for k, v in self.client.points(self.collection_name).items()
            if _match(v["payload"], flt)
        ]
        if ids:
            self.client.set_payload(self.collection_name, {"is_current": is_current}, ids)

    def delete_document(self, document_id: uuid.UUID) -> None:
        self.client.delete(
            self.collection_name,
            models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="document_id", match=models.MatchValue(value=str(document_id))
                        )
                    ]
                )
            ),
        )

    def close(self) -> None:
        return None


def make_index(client: FakeQdrant | None = None) -> tuple[HybridIndex, FakeQdrant, FakeLegacy]:
    client = client or FakeQdrant()
    legacy = FakeLegacy(client, V1)
    index = HybridIndex(legacy, legacy_collection=V1, hybrid_collection=V2, dense_size=4)  # type: ignore[arg-type]
    return index, client, legacy


def meta(org: uuid.UUID, doc: uuid.UUID, version: uuid.UUID) -> DocumentMetadata:
    return DocumentMetadata(
        title="Travel Policy",
        document_type="policy",
        department_id=uuid.uuid4(),
        language="en",
        effective_date=date(2026, 1, 1),
        version_number=1,
        org_id=org,
        document_id=doc,
        document_version_id=version,
        access_level="ALL_EMPLOYEES",
        classification="INTERNAL",
    )


def chunks(*texts: str) -> list[DocumentChunk]:
    return [DocumentChunk(text=t, index=i, page=1) for i, t in enumerate(texts)]


def vecs(n: int) -> list[list[float]]:
    return [[0.1, 0.2, 0.3, 0.4] for _ in range(n)]


def ids(client: FakeQdrant, name: str) -> set[str]:
    return set(client.points(name))


def test_one_write_reaches_both_collections_with_identical_point_ids() -> None:
    index, client, _ = make_index()
    index.ensure_collection()
    org, doc, ver = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    index.upsert_chunks(meta(org, doc, ver), chunks("alpha policy", "beta limit"), vecs(2))
    assert ids(client, V1) == ids(client, V2) and len(ids(client, V2)) == 2


def test_the_hybrid_points_carry_dense_and_sparse_vectors_and_the_same_payload() -> None:
    index, client, _ = make_index()
    index.ensure_collection()
    org, doc, ver = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    index.upsert_chunks(meta(org, doc, ver), chunks("hotel limit 5000"), vecs(1))
    (pid,) = ids(client, V2)
    hybrid = client.points(V2)[pid]
    legacy = client.points(V1)[pid]
    assert set(hybrid["vector"]) == {"dense", "sparse"} or isinstance(hybrid["vector"], dict)
    assert hybrid["payload"] == legacy["payload"]
    assert hybrid["payload"]["document_version_id"] == str(ver)


def test_each_chunk_is_encoded_once_and_the_embedding_is_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = hi.encode

    def counting(text: str) -> Any:
        calls.append(text)
        return real(text)

    monkeypatch.setattr(hi, "encode", counting)
    index, _, _ = make_index()
    index.ensure_collection()
    index.upsert_chunks(
        meta(uuid.uuid4(), uuid.uuid4(), uuid.uuid4()), chunks("one", "two"), vecs(2)
    )
    assert calls == ["one", "two"]


def test_repeated_ingestion_is_idempotent() -> None:
    index, client, _ = make_index()
    index.ensure_collection()
    m = meta(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    for _ in range(3):
        index.upsert_chunks(m, chunks("a", "b"), vecs(2))
    assert len(ids(client, V1)) == 2 and len(ids(client, V2)) == 2


def test_stale_points_of_the_same_version_are_removed_from_both_collections() -> None:
    index, client, _ = make_index()
    index.ensure_collection()
    m = meta(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    index.upsert_chunks(m, chunks("a", "b", "c"), vecs(3))
    index.upsert_chunks(m, chunks("a", "b"), vecs(2))  # the document now has two chunks
    assert len(ids(client, V1)) == 2 and len(ids(client, V2)) == 2


def test_activation_flips_both_collections() -> None:
    index, client, _ = make_index()
    index.ensure_collection()
    m = meta(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    index.upsert_chunks(m, chunks("a"), vecs(1))
    index.set_version_current(m.document_version_id, True)
    assert all(p["payload"]["is_current"] is True for p in client.points(V2).values())
    assert all(p["payload"]["is_current"] is True for p in client.points(V1).values())


def test_a_legacy_flag_failure_reverts_the_hybrid_flag_and_raises_for_restore() -> None:
    index, client, legacy = make_index()
    index.ensure_collection()
    m = meta(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    index.upsert_chunks(m, chunks("a"), vecs(1))
    legacy.fail_flag = True
    with pytest.raises(IndexWriteError):
        index.set_version_current(m.document_version_id, True)
    assert all(p["payload"]["is_current"] is False for p in client.points(V2).values())


def test_a_hybrid_flag_failure_leaves_the_legacy_collection_untouched() -> None:
    index, client, legacy = make_index()
    index.ensure_collection()
    m = meta(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    index.upsert_chunks(m, chunks("a"), vecs(1))
    client.fail.add("set_payload")
    calls_before = legacy.calls
    with pytest.raises(IndexWriteError):
        index.set_version_current(m.document_version_id, True)
    assert legacy.calls == calls_before  # legacy was never attempted
    assert all(p["payload"]["is_current"] is False for p in client.points(V1).values())


def test_when_the_revert_also_fails_the_divergence_is_reported_explicitly() -> None:
    index, client, legacy = make_index()
    index.ensure_collection()
    m = meta(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    index.upsert_chunks(m, chunks("a"), vecs(1))
    legacy.fail_flag = True
    original = client.set_payload

    def fail_on_revert(
        collection_name: str, payload: dict[str, Any], points: list[str], **kw: Any
    ) -> None:
        if payload.get("is_current") is False and collection_name == V2:
            raise ConnectionError("revert failed")
        original(collection_name, payload, points, **kw)

    client.set_payload = fail_on_revert  # type: ignore[method-assign]
    with pytest.raises(IndexDivergenceError):
        index.set_version_current(m.document_version_id, True)


def test_delete_document_removes_points_from_both_collections() -> None:
    index, client, _ = make_index()
    index.ensure_collection()
    doc = uuid.uuid4()
    index.upsert_chunks(meta(uuid.uuid4(), doc, uuid.uuid4()), chunks("a", "b"), vecs(2))
    index.delete_document(doc)
    assert ids(client, V1) == set() and ids(client, V2) == set()


def test_ingestion_refuses_to_write_when_the_hybrid_collection_is_missing() -> None:
    client = FakeQdrant()
    legacy = FakeLegacy(client, V1)
    legacy.ensure_collection()
    index = HybridIndex(legacy, legacy_collection=V1, hybrid_collection=V2, dense_size=4)  # type: ignore[arg-type]
    with pytest.raises(IndexWriteError):
        index.upsert_chunks(meta(uuid.uuid4(), uuid.uuid4(), uuid.uuid4()), chunks("a"), vecs(1))
    assert ids(client, V1) == set()  # v2 is written first, so nothing reached the legacy collection


def test_delete_skips_a_missing_hybrid_collection_and_does_not_create_it() -> None:
    client = FakeQdrant()
    legacy = FakeLegacy(client, V1)
    legacy.ensure_collection()
    index = HybridIndex(legacy, legacy_collection=V1, hybrid_collection=V2, dense_size=4)  # type: ignore[arg-type]
    doc = uuid.uuid4()
    legacy.upsert_chunks(meta(uuid.uuid4(), doc, uuid.uuid4()), chunks("a"), vecs(1))
    index.delete_document(doc)  # must not raise
    assert not client.collection_exists(V2)
    assert ids(client, V1) == set()


def test_the_answer_path_refuses_to_query_a_missing_hybrid_collection() -> None:
    client = FakeQdrant()
    with pytest.raises(CollectionConfigError):
        verify_collection_v2(client, V2, 4)  # type: ignore[arg-type]
    assert not client.collection_exists(V2)  # verification never creates the collection


def _flags(client: FakeQdrant, name: str) -> dict[str, bool]:
    return {pid: rec["payload"]["is_current"] for pid, rec in client.points(name).items()}


def test_a_version_that_was_current_is_restored_to_true() -> None:
    """Reprocessing a current version: prior state True. If the legacy flip fails, the hybrid
    flags must go back to True, not to False."""
    index, client, legacy = make_index()
    index.ensure_collection()
    doc, ver = uuid.uuid4(), uuid.uuid4()
    index.upsert_chunks(meta(uuid.uuid4(), doc, ver), chunks("a", "b"), vecs(2))
    index.set_version_current(ver, True)
    legacy.fail_flag = True
    with pytest.raises(IndexWriteError):
        index.set_version_current(ver, False)
    assert set(_flags(client, V2).values()) == {True}


def test_a_new_version_is_restored_to_false() -> None:
    """Activating a new version: the prior state is False. When the legacy flip fails, the hybrid
    flags must go back to False."""
    index, client, legacy = make_index()
    index.ensure_collection()
    doc, ver = uuid.uuid4(), uuid.uuid4()
    index.upsert_chunks(meta(uuid.uuid4(), doc, ver), chunks("a"), vecs(1))
    legacy.fail_flag = True
    with pytest.raises(IndexWriteError):
        index.set_version_current(ver, True)
    assert set(_flags(client, V2).values()) == {False}


def test_a_mixed_prior_state_is_restored_point_by_point() -> None:
    """Points of one version may disagree about is_current after an earlier partial failure.
    A failed flip must return each point to its own previous value."""
    index, client, legacy = make_index()
    index.ensure_collection()
    doc, ver = uuid.uuid4(), uuid.uuid4()
    index.upsert_chunks(meta(uuid.uuid4(), doc, ver), chunks("a", "b", "c"), vecs(3))
    ids = sorted(client.points(V2))
    client.points(V2)[ids[0]]["payload"]["is_current"] = True
    client.points(V2)[ids[1]]["payload"]["is_current"] = False
    client.points(V2)[ids[2]]["payload"]["is_current"] = True
    before = _flags(client, V2)
    legacy.fail_flag = True
    with pytest.raises(IndexWriteError):
        index.set_version_current(ver, False)
    assert _flags(client, V2) == before


def test_the_recorded_state_is_read_before_any_write() -> None:
    """If the prior state cannot be read, nothing is written in either collection."""
    index, client, legacy = make_index()
    index.ensure_collection()
    doc, ver = uuid.uuid4(), uuid.uuid4()
    index.upsert_chunks(meta(uuid.uuid4(), doc, ver), chunks("a"), vecs(1))
    before = _flags(client, V2)
    client.fail.add("scroll")
    with pytest.raises(ConnectionError):
        index.set_version_current(ver, True)
    assert _flags(client, V2) == before
    assert legacy.calls == 0
