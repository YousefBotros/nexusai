"""RetrievalScope: validation, fail-closed behaviour and the mandatory Qdrant filter."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from qdrant_client import models

from nexusai.rag.dense import DenseRetriever, RetrievedChunk, enforce_scope
from nexusai.rag.scope import RetrievalScope, RetrievalScopeError, resolve_scope

ORG_A = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
ORG_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
USER_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
DOC_1 = uuid.UUID("00000000-0000-0000-0000-000000000001")
DOC_2 = uuid.UUID("00000000-0000-0000-0000-000000000002")


class RecordingClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def query_points(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return type("R", (), {"points": []})()


class FixedEmbedder:
    def embed_query(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]


def test_scope_requires_a_real_organization_identifier() -> None:
    with pytest.raises(RetrievalScopeError, match="organization"):
        RetrievalScope(org_id="aaaa", user_id=USER_A, document_ids=frozenset({DOC_1}))  # type: ignore[arg-type]


def test_scope_requires_a_real_user_identifier() -> None:
    with pytest.raises(RetrievalScopeError, match="user"):
        RetrievalScope(org_id=ORG_A, user_id=None, document_ids=frozenset({DOC_1}))  # type: ignore[arg-type]


def test_scope_rejects_non_identifier_document_entries() -> None:
    with pytest.raises(RetrievalScopeError):
        RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset({"DOC-1"}))  # type: ignore[arg-type]


async def test_resolve_scope_refuses_missing_organization_before_touching_the_database() -> None:
    with pytest.raises(RetrievalScopeError, match="organization"):
        await resolve_scope(None, org_id=None, user_id=USER_A)  # type: ignore[arg-type]


async def test_resolve_scope_refuses_missing_user() -> None:
    with pytest.raises(RetrievalScopeError, match="user"):
        await resolve_scope(None, org_id=ORG_A, user_id=None)  # type: ignore[arg-type]


def test_qdrant_filter_always_contains_org_current_and_document_conditions() -> None:
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset({DOC_2, DOC_1}))
    flt = scope.qdrant_filter()
    assert isinstance(flt, models.Filter)
    keys = {c.key: c for c in flt.must}  # type: ignore[union-attr]
    assert keys["org_id"].match.value == str(ORG_A)
    assert keys["is_current"].match.value is True
    assert keys["document_id"].match.any == sorted([str(DOC_1), str(DOC_2)])


def test_an_empty_scope_cannot_produce_a_filter() -> None:
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset())
    assert scope.is_empty
    with pytest.raises(RetrievalScopeError):
        scope.qdrant_filter()


def test_empty_scope_returns_nothing_and_never_reaches_the_vector_store() -> None:
    client = RecordingClient()
    retriever = DenseRetriever(client, FixedEmbedder(), collection_name="c")
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset())
    assert retriever.search("annual leave", scope, top_k=5) == []
    assert client.calls == []


def test_blank_query_returns_nothing_without_querying() -> None:
    client = RecordingClient()
    retriever = DenseRetriever(client, FixedEmbedder(), collection_name="c")
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset({DOC_1}))
    assert retriever.search("   ", scope, top_k=5) == []
    assert client.calls == []


def test_top_k_must_be_positive() -> None:
    retriever = DenseRetriever(RecordingClient(), FixedEmbedder(), collection_name="c")
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset({DOC_1}))
    with pytest.raises(ValueError):
        retriever.search("q", scope, top_k=0)


def test_dense_search_passes_the_scope_filter_to_every_query() -> None:
    client = RecordingClient()
    retriever = DenseRetriever(client, FixedEmbedder(), collection_name="c")
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset({DOC_1}))
    retriever.search("leave", scope, top_k=3)
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["query_filter"] == scope.qdrant_filter()
    assert call["using"] == "dense" and call["limit"] == 3 and call["with_vectors"] is False


def _chunk(org: uuid.UUID, doc: uuid.UUID) -> RetrievedChunk:
    return RetrievedChunk(
        point_id="p",
        org_id=org,
        document_id=doc,
        document_version_id=uuid.uuid4(),
        chunk_index=0,
        page=None,
        section=None,
        text="t",
        score=0.5,
    )


def test_enforce_scope_rejects_a_point_from_another_organization() -> None:
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset({DOC_1}))
    with pytest.raises(RetrievalScopeError, match="another organization"):
        enforce_scope([_chunk(ORG_B, DOC_1)], scope)


def test_enforce_scope_rejects_a_document_outside_the_user_scope() -> None:
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset({DOC_1}))
    with pytest.raises(RetrievalScopeError, match="outside the user"):
        enforce_scope([_chunk(ORG_A, DOC_2)], scope)


def test_enforce_scope_passes_in_scope_chunks_through() -> None:
    scope = RetrievalScope(org_id=ORG_A, user_id=USER_A, document_ids=frozenset({DOC_1}))
    assert len(enforce_scope([_chunk(ORG_A, DOC_1)], scope)) == 1
