"""Answer pipeline: scope → retrieve → abstain or generate → verify citations → render.

Every step runs inside the request. The service never trusts a model reference: it only accepts
citations to chunks that were actually placed in the prompt for this request, and it renders titles
from database records.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import ValidationError
from qdrant_client import QdrantClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nexusai.core.config import Settings
from nexusai.db.models.document import Document
from nexusai.ingestion.embeddings import EmbeddingSettings, JinaEmbeddingClient
from nexusai.llm.base import LLMClient, LLMError
from nexusai.llm.gemini import GeminiClient
from nexusai.llm.prompts import PromptTemplate, load_prompt
from nexusai.rag.abstention import AbstentionPolicy, decide
from nexusai.rag.citations import Answer, render_citation, verify_answer
from nexusai.rag.dense import DenseRetriever, RetrievedChunk
from nexusai.rag.scope import RetrievalScope, resolve_scope

DEFAULT_TOP_K = 8
# Token-budget proxy: the prompt context is bounded by characters, which keeps cost and latency
# predictable. A tokenizer-accurate budget is a later refinement and is documented as such.
DEFAULT_MAX_CONTEXT_CHARS = 12_000
_UNTRUSTED_TAGS = ("<untrusted>", "</untrusted>")


class Retriever(Protocol):
    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]: ...


class AnswerUnavailableError(RuntimeError):
    """Retrieval or generation could not be reached. The message is safe to show to callers."""


@dataclass(frozen=True)
class Citation:
    chunk_id: str
    document_id: uuid.UUID
    title: str
    page: int | None
    rendered: str


@dataclass(frozen=True)
class AnswerClaim:
    text: str
    chunk_ids: tuple[str, ...]


@dataclass(frozen=True)
class AnswerResult:
    status: Literal["answered", "abstained"]
    reason: str | None
    answer: str | None
    claims: tuple[AnswerClaim, ...] = ()
    citations: tuple[Citation, ...] = field(default=())


def _abstain(reason: str) -> AnswerResult:
    return AnswerResult(status="abstained", reason=reason, answer=None)


def _sanitize(text: str) -> str:
    """Stop retrieved text from closing the untrusted block early."""
    cleaned = text
    for tag in _UNTRUSTED_TAGS:
        cleaned = cleaned.replace(tag, "[removed]")
    return cleaned


def _quote_attribute(value: str) -> str:
    return value.replace('"', "'").replace("\n", " ")[:300]


async def _titles(
    session: AsyncSession, org_id: uuid.UUID, document_ids: set[uuid.UUID]
) -> dict[uuid.UUID, str]:
    if not document_ids:
        return {}
    rows = await session.execute(
        select(Document.id, Document.title).where(
            Document.org_id == org_id, Document.id.in_(document_ids)
        )
    )
    return {row.id: row.title for row in rows}


def render_context(
    chunks: Sequence[RetrievedChunk], titles: dict[uuid.UUID, str], max_chars: int
) -> tuple[str, list[RetrievedChunk]]:
    """Build the excerpt block, keeping only chunks that fit the character budget, in rank order."""
    blocks: list[str] = []
    included: list[RetrievedChunk] = []
    used = 0
    for chunk in chunks:
        title = titles.get(chunk.document_id)
        if title is None:
            continue  # no database record for this document: never cite what cannot be rendered
        page = "" if chunk.page is None else str(chunk.page)
        block = (
            f'<excerpt chunk_id="{_quote_attribute(chunk.point_id)}" '
            f'document="{_quote_attribute(title)}" page="{page}">\n'
            f"{_sanitize(chunk.text)}\n</excerpt>"
        )
        if used + len(block) > max_chars:
            break
        blocks.append(block)
        included.append(chunk)
        used += len(block)
    return "\n".join(blocks), included


class AnswerService:
    def __init__(
        self,
        *,
        retriever: Retriever,
        llm: LLMClient,
        prompt: PromptTemplate | None = None,
        top_k: int = DEFAULT_TOP_K,
        policy: AbstentionPolicy | None = None,
        timeout_s: float = 30.0,
        max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    ) -> None:
        if top_k < 1:
            raise ValueError("top_k must be at least 1")
        self._retriever = retriever
        self._llm = llm
        self._prompt = prompt or load_prompt("answer_generate", "v1")
        self._top_k = top_k
        self._policy = policy or AbstentionPolicy(min_evidence_chunks=1)
        self._timeout = timeout_s
        self._max_context_chars = max_context_chars

    async def answer(
        self, session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID, question: str
    ) -> AnswerResult:
        scope = await resolve_scope(session, org_id=org_id, user_id=user_id)
        if scope.is_empty:
            return _abstain("no_evidence")
        try:
            chunks = self._retriever.search(question, scope, top_k=self._top_k)
        except Exception as exc:  # the vector store is outside the service's control
            raise AnswerUnavailableError("retrieval is temporarily unavailable") from exc
        if decide(self._policy, chunks).abstain:
            return _abstain("no_evidence")

        titles = await _titles(session, org_id, {c.document_id for c in chunks})
        context, included = render_context(chunks, titles, self._max_context_chars)
        if not included:
            return _abstain("no_evidence")
        user_text = self._prompt.render_user(context=context, question=_sanitize(question))
        try:
            response = self._llm.complete(
                system=self._prompt.system, user=user_text, json_mode=True, timeout_s=self._timeout
            )
        except LLMError as exc:
            raise AnswerUnavailableError("answer generation is temporarily unavailable") from exc

        try:
            parsed = Answer.model_validate_json(response.text)
        except (ValidationError, ValueError):
            return _abstain("malformed_model_output")
        if parsed.insufficient:
            return _abstain("insufficient_evidence")

        by_point = {c.point_id: c for c in included}
        verified = verify_answer(parsed, by_point, titles)
        if not verified.answerable:
            return _abstain("no_verified_citations")

        citations: dict[str, Citation] = {}
        claims: list[AnswerClaim] = []
        for claim in verified.claims:
            chunk_ids: list[str] = []
            for cite in claim.citations:
                chunk = by_point[cite.chunk_id]
                title = titles[chunk.document_id]
                citations.setdefault(
                    cite.chunk_id,
                    Citation(
                        chunk_id=cite.chunk_id,
                        document_id=chunk.document_id,
                        title=title,
                        page=chunk.page,
                        rendered=render_citation(title, chunk.page),
                    ),
                )
                chunk_ids.append(cite.chunk_id)
            claims.append(AnswerClaim(text=claim.text, chunk_ids=tuple(chunk_ids)))
        return AnswerResult(
            status="answered",
            reason=None,
            answer=" ".join(c.text for c in claims),
            claims=tuple(claims),
            citations=tuple(citations.values()),
        )


def build_answer_service(settings: Settings) -> AnswerService | None:
    """Build the production service from configuration. Returns None when a provider is not set."""
    if not settings.jina_api_key or not settings.gemini_api_key:
        return None
    embedder = JinaEmbeddingClient(
        EmbeddingSettings(
            api_key=settings.jina_api_key,
            model=settings.jina_embed_model,
            dimensions=settings.jina_embed_dimensions,
            batch_size=settings.jina_embed_batch_size,
            base_url=settings.jina_base_url,
        )
    )
    qdrant = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key or None)
    retriever = DenseRetriever(qdrant, embedder, collection_name=settings.qdrant_collection)
    llm = GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model)
    return AnswerService(retriever=retriever, llm=llm, timeout_s=settings.llm_timeout_seconds)
