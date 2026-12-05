"""Tenant isolation at the retrieval layer, proved against the real Qdrant server and PostgreSQL.

The Qdrant tests create and delete their own temporary collection. They skip cleanly when no
Qdrant server is reachable, and never touch the production collection.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from qdrant_client import QdrantClient, models
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.test_access_resolution import make_doc, make_user, org_and_depts

from nexusai.core.config import Settings
from nexusai.core.constants import AccessLevel, LifecycleStatus, RoleName
from nexusai.rag.dense import DenseRetriever
from nexusai.rag.scope import RetrievalScope, RetrievalScopeError, resolve_scope

DIM = 4


class _Embedder:
    """Deterministic query vector. This is a security test, not a quality measurement."""

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]


def _qdrant_or_skip(settings: Settings) -> QdrantClient:
    try:
        httpx.get(f"{settings.qdrant_url}/readyz", timeout=2.0).raise_for_status()
    except Exception:
        pytest.skip("Qdrant server not reachable; start the Compose stack to run this test")
    return QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)


@pytest.fixture
def temp_collection(settings: Settings):  # type: ignore[no-untyped-def]
    client = _qdrant_or_skip(settings)
    name = f"rag_isolation_{uuid.uuid4().hex[:12]}"
    client.create_collection(
        collection_name=name,
        vectors_config={"dense": models.VectorParams(size=DIM, distance=models.Distance.COSINE)},
    )
    try:
        yield client, name
    finally:
        client.delete_collection(name)
        client.close()


def _point(org: uuid.UUID, doc: uuid.UUID, *, current: bool = True, vector=(1.0, 0.0, 0.0, 0.0)):  # type: ignore[no-untyped-def]
    return models.PointStruct(
        id=str(uuid.uuid4()),
        vector={"dense": list(vector)},
        payload={
            "org_id": str(org),
            "document_id": str(doc),
            "document_version_id": str(uuid.uuid4()),
            "is_current": current,
            "chunk_index": 0,
            "page": None,
            "section": None,
            "text": "text",
        },
    )


ORG_A = uuid.uuid4()
ORG_B = uuid.uuid4()
DOC_A1 = uuid.uuid4()
DOC_A2 = uuid.uuid4()
DOC_B1 = uuid.uuid4()
DOC_A_OLD = uuid.uuid4()


@pytest.fixture
def seeded(temp_collection):  # type: ignore[no-untyped-def]
    client, name = temp_collection
    client.upsert(
        collection_name=name,
        points=[
            _point(ORG_A, DOC_A1, vector=(1.0, 0.0, 0.0, 0.0)),
            _point(ORG_A, DOC_A2, vector=(0.9, 0.1, 0.0, 0.0)),
            _point(ORG_A, DOC_A_OLD, current=False, vector=(1.0, 0.0, 0.0, 0.0)),
            _point(ORG_B, DOC_B1, vector=(1.0, 0.0, 0.0, 0.0)),
        ],
        wait=True,
    )
    return client, name


def _retriever(client: QdrantClient, name: str) -> DenseRetriever:
    return DenseRetriever(client, _Embedder(), collection_name=name)


def test_org_a_scope_never_returns_org_b_chunks(seeded) -> None:  # type: ignore[no-untyped-def]
    client, name = seeded
    scope = RetrievalScope(
        org_id=ORG_A, user_id=uuid.uuid4(), document_ids=frozenset({DOC_A1, DOC_A2, DOC_B1})
    )
    results = _retriever(client, name).search("q", scope, top_k=10)
    assert results and all(r.org_id == ORG_A for r in results)
    assert all(r.document_id != DOC_B1 for r in results)


def test_only_documents_in_the_user_scope_are_returned(seeded) -> None:  # type: ignore[no-untyped-def]
    client, name = seeded
    scope = RetrievalScope(org_id=ORG_A, user_id=uuid.uuid4(), document_ids=frozenset({DOC_A1}))
    results = _retriever(client, name).search("q", scope, top_k=10)
    assert {r.document_id for r in results} == {DOC_A1}


def test_superseded_versions_are_never_returned(seeded) -> None:  # type: ignore[no-untyped-def]
    client, name = seeded
    scope = RetrievalScope(
        org_id=ORG_A, user_id=uuid.uuid4(), document_ids=frozenset({DOC_A_OLD, DOC_A1})
    )
    results = _retriever(client, name).search("q", scope, top_k=10)
    assert DOC_A_OLD not in {r.document_id for r in results}


def test_a_scope_claiming_another_organization_finds_nothing(seeded) -> None:  # type: ignore[no-untyped-def]
    client, name = seeded
    # Org B's user is given Org A's document IDs. The org filter must still exclude them.
    scope = RetrievalScope(org_id=ORG_B, user_id=uuid.uuid4(), document_ids=frozenset({DOC_A1}))
    assert _retriever(client, name).search("q", scope, top_k=10) == []


def test_empty_document_scope_returns_nothing_from_a_populated_collection(seeded) -> None:  # type: ignore[no-untyped-def]
    client, name = seeded
    scope = RetrievalScope(org_id=ORG_A, user_id=uuid.uuid4(), document_ids=frozenset())
    assert _retriever(client, name).search("q", scope, top_k=10) == []


async def test_resolve_scope_uses_postgres_access_rules(session: AsyncSession) -> None:
    org_a, depts_a = await org_and_depts(session, "iso-a")
    org_b, depts_b = await org_and_depts(session, "iso-b")
    employee = await make_user(
        session, org_a, depts_a["Finance"], "emp@iso-a.example.com", [RoleName.EMPLOYEE]
    )
    open_doc = await make_doc(
        session, org_a, depts_a["Finance"], "FIN-OPEN", access=AccessLevel.ALL_EMPLOYEES
    )
    restricted = await make_doc(
        session, org_a, depts_a["HR"], "HR-PRIVATE", access=AccessLevel.ROLE_RESTRICTED
    )
    other_org = await make_doc(
        session, org_b, depts_b["HR"], "B-OPEN", access=AccessLevel.ALL_EMPLOYEES
    )
    await session.commit()

    scope = await resolve_scope(
        session, org_id=org_a.id, user_id=employee.id, lifecycles=[LifecycleStatus.CURRENT]
    )
    assert open_doc.id in scope.document_ids
    assert restricted.id not in scope.document_ids
    assert other_org.id not in scope.document_ids

    cross = await resolve_scope(
        session, org_id=org_b.id, user_id=employee.id, lifecycles=[LifecycleStatus.CURRENT]
    )
    assert cross.is_empty  # a user cannot pull another organization's documents into their scope


async def test_resolve_scope_fails_closed_without_organization(session: AsyncSession) -> None:
    with pytest.raises(RetrievalScopeError):
        await resolve_scope(session, org_id=None, user_id=uuid.uuid4())
