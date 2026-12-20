"""The live evaluation adapter: identifier mapping, org scope, and the section-metadata guard.

Uses the real database session and a temporary Qdrant collection. Embeddings are a deterministic
test double, so these tests check wiring and isolation only. They report no retrieval quality.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from qdrant_client import QdrantClient, models
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.test_access_resolution import make_doc, org_and_depts

from nexusai.core.config import Settings
from nexusai.core.constants import AccessLevel
from nexusai.evaluation.dataset import GoldenItem
from nexusai.evaluation.live import (
    EvaluationError,
    dense_search_fn,
    load_eval_context,
    require_section_metadata,
)
from nexusai.rag.dense import DenseRetriever

DIM = 4


class _Embedder:
    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]


@pytest.fixture
def qdrant(settings: Settings):  # type: ignore[no-untyped-def]
    try:
        httpx.get(f"{settings.qdrant_url}/readyz", timeout=2.0).raise_for_status()
    except Exception:
        pytest.skip("Qdrant server not reachable")
    client = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    name = f"eval_live_{uuid.uuid4().hex[:12]}"
    client.create_collection(
        collection_name=name,
        vectors_config={"dense": models.VectorParams(size=DIM, distance=models.Distance.COSINE)},
    )
    try:
        yield client, name
    finally:
        client.delete_collection(name)
        client.close()


def point(org: uuid.UUID, doc: uuid.UUID, section: str | None) -> models.PointStruct:
    return models.PointStruct(
        id=str(uuid.uuid4()),
        vector={"dense": [1.0, 0.0, 0.0, 0.0]},
        payload={
            "org_id": str(org),
            "document_id": str(doc),
            "document_version_id": str(uuid.uuid4()),
            "is_current": True,
            "chunk_index": 0,
            "page": None,
            "section": section,
            "text": "t",
        },
    )


def golden(org: str, doc_external: str, section: str | None) -> GoldenItem:
    return GoldenItem.model_validate(
        {
            "id": "T",
            "question": "leave?",
            "expected_answer": "a",
            "answerable": True,
            "expected_behavior": "answer",
            "organization": org,
            "department": "HR",
            "expected_sources": [{"document_id": doc_external, "page": None, "section": section}],
            "tags": [],
        }
    )


def test_the_section_guard_refuses_when_no_chunk_has_a_section(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    client.upsert(collection_name=name, points=[point(uuid.uuid4(), uuid.uuid4(), None)], wait=True)
    with pytest.raises(EvaluationError, match="section metadata"):
        require_section_metadata(client, name)


def test_the_section_guard_passes_once_a_chunk_has_a_section(qdrant) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    client.upsert(
        collection_name=name,
        points=[point(uuid.uuid4(), uuid.uuid4(), "2. General Rules")],
        wait=True,
    )
    require_section_metadata(client, name)  # must not raise


async def test_retrieved_documents_map_back_to_manifest_identifiers(
    session: AsyncSession, qdrant
) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    org, depts = await org_and_depts(session, "AcmeBank")
    doc = await make_doc(
        session, org, depts["Finance"], "ACB-FIN-007", access=AccessLevel.ALL_EMPLOYEES
    )
    await session.commit()
    client.upsert(
        collection_name=name, points=[point(org.id, doc.id, "2. General Rules")], wait=True
    )

    context = await load_eval_context(session, ["AcmeBank"])
    search = dense_search_fn(
        DenseRetriever(client, _Embedder(), collection_name=name), context, pool_k=5
    )
    ranked = search(golden("AcmeBank", "ACB-FIN-007", "2. General Rules"))
    assert [(c.document_id, c.section) for c in ranked] == [("ACB-FIN-007", "2. General Rules")]


async def test_a_question_for_another_organization_finds_nothing(
    session: AsyncSession, qdrant
) -> None:  # type: ignore[no-untyped-def]
    client, name = qdrant
    acme, acme_depts = await org_and_depts(session, "AcmeBank")
    telco, _ = await org_and_depts(session, "TelcoCo")
    doc = await make_doc(
        session, acme, acme_depts["Finance"], "ACB-FIN-007", access=AccessLevel.ALL_EMPLOYEES
    )
    await session.commit()
    client.upsert(
        collection_name=name, points=[point(acme.id, doc.id, "2. General Rules")], wait=True
    )

    context = await load_eval_context(session, ["AcmeBank", "TelcoCo"])
    search = dense_search_fn(
        DenseRetriever(client, _Embedder(), collection_name=name), context, pool_k=5
    )
    assert search(golden("TelcoCo", "ACB-FIN-007", "2. General Rules")) == []


async def test_an_unknown_organization_name_is_refused(session: AsyncSession) -> None:
    with pytest.raises(EvaluationError, match="not found"):
        await load_eval_context(session, ["NoSuchBank"])
