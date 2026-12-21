"""Connect the evaluator to real retrieval: identifier mapping, org scope and guards.

Measurement scope: every golden question is answered within its organization's current documents,
using the same org and current-version filters that production retrieval uses. The evaluation
principal is not a user. It is an explicit identity used only to build an org-wide scope, and it
never grants access outside the organization.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from qdrant_client import QdrantClient, models
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.constants import IngestionStatus
from nexusai.db.models.document import Document, DocumentVersion
from nexusai.db.models.organization import Organization
from nexusai.evaluation.dataset import GoldenItem
from nexusai.evaluation.metrics import RankedChunk
from nexusai.rag.dense import DenseRetriever, RetrievedChunk
from nexusai.rag.scope import RetrievalScope

EVALUATION_PRINCIPAL = uuid.UUID(int=0)  # evaluation identity only; not a user account


class EvaluationError(RuntimeError):
    """The measurement cannot be made validly. Refuse rather than report misleading numbers."""


@dataclass(frozen=True)
class EvalContext:
    org_id_by_name: dict[str, uuid.UUID]
    external_id_by_document: dict[uuid.UUID, str]
    scope_by_org_name: dict[str, RetrievalScope]


async def load_eval_context(session: AsyncSession, org_names: Iterable[str]) -> EvalContext:
    names = sorted(set(org_names))
    orgs = (await session.scalars(select(Organization).where(Organization.name.in_(names)))).all()
    org_id_by_name = {org.name: org.id for org in orgs}
    missing = [name for name in names if name not in org_id_by_name]
    if missing:
        raise EvaluationError(f"organizations not found in the database: {', '.join(missing)}")

    current_ready = exists().where(
        DocumentVersion.document_id == Document.id,
        DocumentVersion.is_current.is_(True),
        DocumentVersion.ingestion_status == IngestionStatus.READY.value,
    )
    rows = (
        await session.execute(
            select(Document.id, Document.external_id, Document.org_id).where(
                Document.org_id.in_(org_id_by_name.values()), current_ready
            )
        )
    ).all()
    external_id_by_document = {row.id: row.external_id for row in rows}
    scope_by_org_name: dict[str, RetrievalScope] = {}
    for name, org_id in org_id_by_name.items():
        doc_ids = frozenset(row.id for row in rows if row.org_id == org_id)
        scope_by_org_name[name] = RetrievalScope(
            org_id=org_id, user_id=EVALUATION_PRINCIPAL, document_ids=doc_ids
        )
    return EvalContext(org_id_by_name, external_id_by_document, scope_by_org_name)


def require_section_metadata(client: QdrantClient, collection: str) -> None:
    """Section-level relevance is meaningless when no chunk carries a section. Refuse to measure."""
    flt = models.Filter(
        must_not=[models.IsNullCondition(is_null=models.PayloadField(key="section"))]
    )
    count = client.count(collection_name=collection, count_filter=flt, exact=True).count
    if count == 0:
        raise EvaluationError(
            "no indexed chunk has section metadata; section-level relevance cannot be measured. "
            "Re-index with the structure-aware chunker before evaluating."
        )


def to_ranked_chunks(chunks: Sequence[RetrievedChunk], context: EvalContext) -> list[RankedChunk]:
    """Map retrieved chunks to manifest identifiers. An unmapped document invalidates the run."""
    ranked: list[RankedChunk] = []
    for chunk in chunks:
        external_id = context.external_id_by_document.get(chunk.document_id)
        if external_id is None:
            raise EvaluationError("a retrieved document has no manifest identifier")
        ranked.append(RankedChunk(document_id=external_id, section=chunk.section))
    return ranked


def dense_search_fn(
    retriever: DenseRetriever,
    context: EvalContext,
    *,
    pool_k: int,
) -> Callable[[GoldenItem], Sequence[RankedChunk]]:
    def search(item: GoldenItem) -> Sequence[RankedChunk]:
        scope = context.scope_by_org_name.get(item.organization)
        if scope is None or scope.is_empty:
            return []
        chunks = retriever.search(item.question, scope, top_k=pool_k)
        return to_ranked_chunks(chunks, context)

    return search
