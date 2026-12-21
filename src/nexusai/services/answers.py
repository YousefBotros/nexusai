"""Answer pipeline: scope → retrieve → abstain or generate → verify citations → render.

Every step runs inside the request. The service never trusts a model reference: it only accepts
citations to chunks that were actually placed in the prompt for this request, and it renders titles
from database records.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import ValidationError
from qdrant_client import QdrantClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexusai.cache import (
    Cache,
    CachedQueryEmbedder,
    cache_from_settings,
    decode_chunks,
    encode_chunks,
    retrieval_key,
)
from nexusai.core.config import Settings
from nexusai.db.models.document import Document, DocumentVersion
from nexusai.db.models.security import SecurityEventType, Severity
from nexusai.db.session import release_connection
from nexusai.ingestion.embeddings import EmbeddingSettings, JinaEmbeddingClient
from nexusai.llm.base import LLMClient, LLMError
from nexusai.llm.gemini import GeminiClient
from nexusai.llm.prompts import PromptTemplate, load_prompt
from nexusai.observability.metrics import ANSWERS, DEGRADED, StageClock
from nexusai.rag.abstention import AbstentionPolicy, decide
from nexusai.rag.citations import Answer, render_citation, verify_answer
from nexusai.rag.compression import compress
from nexusai.rag.dense import FallbackResults, QueryEmbedder, RetrievedChunk, enforce_scope
from nexusai.rag.hybrid import CollectionConfigError, HybridRetriever, verify_collection_v2
from nexusai.rag.multi_query import MultiQueryRetriever
from nexusai.rag.rerank import JinaReranker, RerankResult, validated_order
from nexusai.rag.rewrite import QueryRewriter, Turn
from nexusai.rag.scope import RetrievalScope, resolve_scope
from nexusai.security.guardrails.injection import find_injection
from nexusai.services.security_events import record_security_event

DEFAULT_TOP_K = 8
# Token-budget proxy: the prompt context is bounded by characters, which keeps cost and latency
# predictable. A tokenizer-accurate budget is a later refinement and is documented as such.
DEFAULT_MAX_CONTEXT_CHARS = 12_000
_UNTRUSTED_TAGS = ("<untrusted>", "</untrusted>")
DEFAULT_CANDIDATES = 30
logger = logging.getLogger(__name__)

Stage = Literal["rewrite", "retrieve", "rerank", "generate", "verify"]
# Order in which stages can run; a stage is reported only if it actually runs.
STAGES: tuple[Stage, ...] = ("rewrite", "retrieve", "rerank", "generate", "verify")
StageCallback = Callable[[Stage], None]


def _from_thread(on_stage: StageCallback | None) -> StageCallback | None:
    """A stage callback that is safe to call from a worker thread: it runs the real callback on
    the event loop, because what it feeds (the SSE queue) is not thread-safe. Callbacks keep
    their order, and all run before the awaited thread's result is delivered."""
    if on_stage is None:
        return None
    loop = asyncio.get_running_loop()

    def notify(stage: Stage) -> None:
        loop.call_soon_threadsafe(_notify, on_stage, stage)

    return notify


def _notify(on_stage: StageCallback | None, stage: Stage) -> None:
    """Report progress. A broken observer must never break the answer, so log the type only."""
    if on_stage is None:
        return
    try:
        on_stage(stage)
    except Exception as exc:
        logger.warning("stage callback failed (%s): %s", stage, type(exc).__name__)


class Retriever(Protocol):
    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]: ...


class Reranker(Protocol):
    def rerank(self, query: str, documents: Sequence[str], *, top_n: int) -> list[RerankResult]: ...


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


# What the user is told whenever an answer is withheld. It is the same for every reason: whether
# nothing on the subject exists or it exists only in documents the user may not read must not show
# (ADR-0012). It points to people who can answer, so "I don't know" is not a dead end.
ABSTAIN_MESSAGE = (
    "I couldn't find this in the documents you can access, so I won't guess. "
    "Please check with your manager, HR, or the team responsible for this policy."
)


# Shown with passages when the model could not be reached (P9-02 degradation matrix).
PASSAGES_MESSAGE = (
    "The answer service is temporarily unavailable, so I can't write an answer right now. "
    "These are the passages most relevant to your question from documents you can access."
)
MAX_PASSAGES = 3
PASSAGE_CHARS = 600


@dataclass(frozen=True)
class Passage:
    """A retrieved excerpt returned verbatim when generation is down. It comes from the same
    scope-checked retrieval as an answer, so it is text the user may read."""

    chunk_id: str
    document_id: uuid.UUID
    title: str
    page: int | None
    excerpt: str


def _excerpt(text: str, limit: int = PASSAGE_CHARS) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return f"{cut} …"


def _passages(
    included: Sequence[RetrievedChunk],
    titles: dict[uuid.UUID, str],
    flags: dict[str, list[str]],
) -> tuple[Passage, ...]:
    """The top excerpts in rank order. Chunks flagged as possible prompt injection are left out:
    with no model to treat them as quotation, they would be shown as plain text."""
    return tuple(
        Passage(
            chunk_id=c.point_id,
            document_id=c.document_id,
            title=titles[c.document_id],
            page=c.page,
            excerpt=_excerpt(c.text),
        )
        for c in included
        if c.point_id not in flags
    )[:MAX_PASSAGES]


@dataclass(frozen=True)
class AnswerResult:
    # "passages": the model was unreachable; `passages` holds the evidence instead (P9-02).
    status: Literal["answered", "abstained", "passages"]
    reason: str | None
    answer: str | None
    claims: tuple[AnswerClaim, ...] = ()
    citations: tuple[Citation, ...] = field(default=())
    rewritten_query: str | None = None
    passages: tuple[Passage, ...] = ()
    # The ranked evidence the answer was built from (after rerank, before compression). Internal:
    # the API never returns it; the evaluation scores retrieval from it.
    retrieved: tuple[RetrievedChunk, ...] = field(default=(), repr=False)


def _abstain(
    reason: str,
    rewritten_query: str | None = None,
    retrieved: Sequence[RetrievedChunk] = (),
) -> AnswerResult:
    return AnswerResult(
        status="abstained",
        reason=reason,
        answer=None,
        rewritten_query=rewritten_query,
        retrieved=tuple(retrieved),
    )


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


async def _flagged_versions(
    session: AsyncSession, org_id: uuid.UUID, version_ids: set[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """Injection patterns recorded on document versions at ingestion (AMD-006)."""
    if not version_ids:
        return {}
    rows = await session.execute(
        select(DocumentVersion.id, DocumentVersion.injection_patterns_matched).where(
            DocumentVersion.org_id == org_id, DocumentVersion.id.in_(version_ids)
        )
    )
    return {row.id: [str(p) for p in row.injection_patterns_matched] for row in rows if row[1]}


def injection_flags(
    chunks: Sequence[RetrievedChunk], version_flags: dict[uuid.UUID, list[str]]
) -> dict[str, list[str]]:
    """Patterns per flagged chunk (P5-07): the version's ingestion flags plus what the
    heuristics find in the chunk's own text. Unflagged chunks are absent."""
    flags: dict[str, list[str]] = {}
    for chunk in chunks:
        found = sorted(set(version_flags.get(chunk.document_version_id, [])))
        found += [p for p in find_injection(chunk.text) if p not in found]
        if found:
            flags[chunk.point_id] = found
    return flags


def render_context(
    chunks: Sequence[RetrievedChunk],
    titles: dict[uuid.UUID, str],
    max_chars: int,
    flags: dict[str, list[str]] | None = None,
) -> tuple[str, list[RetrievedChunk]]:
    """Build the excerpt block, keeping only chunks that fit the character budget, in rank order.
    A flagged chunk is kept (its other text may be the answer) but labelled, so the prompt's
    rules can tell the model to treat it as quotation (P5-07)."""
    flags = flags or {}
    blocks: list[str] = []
    included: list[RetrievedChunk] = []
    used = 0
    for chunk in chunks:
        title = titles.get(chunk.document_id)
        if title is None:
            continue  # no database record for this document: never cite what cannot be rendered
        page = "" if chunk.page is None else str(chunk.page)
        patterns = flags.get(chunk.point_id)
        label = f' flagged="true" patterns="{",".join(patterns)}"' if patterns else ""
        block = (
            f'<excerpt chunk_id="{_quote_attribute(chunk.point_id)}" '
            f'document="{_quote_attribute(title)}" page="{page}"{label}>\n'
            f"{_sanitize(chunk.text)}\n</excerpt>"
        )
        if used + len(block) > max_chars:
            break
        blocks.append(block)
        included.append(chunk)
        used += len(block)
    return "\n".join(blocks), included


async def _report_flagged(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    included: Sequence[RetrievedChunk],
    flags: dict[str, list[str]],
) -> None:
    """One security event per answer whose prompt holds flagged excerpts: ids and pattern names
    only, never the text."""
    flagged = [c for c in included if c.point_id in flags]
    if not flagged:
        return
    await record_security_event(
        async_sessionmaker(session.bind, expire_on_commit=False),
        event_type=SecurityEventType.RETRIEVAL_INJECTION,
        severity=Severity.MEDIUM,
        source="answers.retrieval",
        org_id=org_id,
        user_id=user_id,
        detail={
            "chunks": len(flagged),
            "document_ids": sorted({str(c.document_id) for c in flagged}),
            "patterns": sorted({p for c in flagged for p in flags[c.point_id]}),
        },
    )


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
        candidates: int = DEFAULT_CANDIDATES,
        reranker: Reranker | None = None,
        collection_check: Callable[[], None] | None = None,
        rewriter: QueryRewriter | None = None,
        compress_context: bool = False,
        context_token_budget: int = 2000,
        cache: Cache | None = None,
        retrieval_cache_ttl_seconds: int = 300,
    ) -> None:
        if top_k < 1:
            raise ValueError("top_k must be at least 1")
        if context_token_budget < 1:
            raise ValueError("context_token_budget must be at least 1")
        self._retriever = retriever
        self._llm = llm
        self._prompt = prompt or load_prompt("answer_generate", "v2")
        self._top_k = top_k
        self._policy = policy or AbstentionPolicy(min_evidence_chunks=1)
        self._timeout = timeout_s
        self._max_context_chars = max_context_chars
        if candidates < top_k:
            raise ValueError("candidates must be at least top_k")
        self._candidates = candidates
        self._reranker = reranker
        self._collection_check = collection_check
        self._rewriter = rewriter
        self._compress_context = compress_context
        self._context_token_budget = context_token_budget
        self._collection_ready = False
        self._cache = cache
        self._cache_ttl = retrieval_cache_ttl_seconds

    def prompt_hashes(self) -> dict[str, str]:
        """`name/version` -> sha256 of every prompt this service can send, for run records."""
        prompts = [self._prompt]
        rewriter_prompt = getattr(self._rewriter, "_prompt", None)
        variants_prompt = getattr(self._retriever, "_prompt", None)
        for extra in (rewriter_prompt, variants_prompt):
            if isinstance(extra, PromptTemplate):
                prompts.append(extra)
        return {f"{p.name}/{p.version}": p.sha256 for p in prompts}

    def _retrieve(
        self,
        question: str,
        scope: RetrievalScope,
        on_stage: StageCallback | None = None,
    ) -> list[RetrievedChunk]:
        """Hybrid candidates, optionally reranked. Never falls back to another collection.

        Fallback policy: if reranking fails, the hybrid order is kept and a warning is logged. The
        answer is then based on hybrid order, and nothing in the result claims reranking happened.
        """
        if self._collection_check is not None and not self._collection_ready:
            try:
                self._collection_check()
            except CollectionConfigError as exc:
                # Configuration problem: the message names the collection and contains no secrets.
                logger.error("hybrid collection is not usable (configuration): %s", exc)
                raise AnswerUnavailableError("search index is not ready") from exc
            except Exception as exc:
                # Connectivity or an unexpected failure: log the exception type only.
                logger.warning(
                    "hybrid collection check failed (connectivity or unexpected): %s",
                    type(exc).__name__,
                )
                raise AnswerUnavailableError("search index is temporarily unavailable") from exc
            self._collection_ready = True
        _notify(on_stage, "retrieve")
        key = self._cache_key(question, scope)
        if key is not None and self._cache is not None:
            raw = self._cache.get("retrieval", key)
            cached = decode_chunks(raw) if raw is not None else None
            if cached is not None:
                return enforce_scope(cached, scope)  # defence in depth, as for a live search
        chunks, complete = self._search_and_rank(question, scope, on_stage)
        if key is not None and self._cache is not None and complete:
            self._cache.set("retrieval", key, encode_chunks(chunks), self._cache_ttl)
        return chunks

    def _cache_key(self, question: str, scope: RetrievalScope) -> str | None:
        """None when there is no cache or its generation cannot be read: then nothing is cached,
        since a result stored without a generation could not be invalidated."""
        if self._cache is None:
            return None
        generation = self._cache.generation()
        if generation is None:
            return None
        pipeline = [
            self._top_k,
            self._candidates,
            type(self._retriever).__name__,
            getattr(self._retriever, "_collection", None),
            getattr(self._reranker, "model", None),
        ]
        return retrieval_key(generation, scope, question, pipeline)

    def _search_and_rank(
        self, question: str, scope: RetrievalScope, on_stage: StageCallback | None
    ) -> tuple[list[RetrievedChunk], bool]:
        """The chunks, and whether they are the full pipeline's result. False after a rerank
        fallback or a dense-only search fallback: such a result is not cached, so the recovered
        component is used again at once instead of after the cache TTL."""
        fetch_k = max(self._candidates, self._top_k) if self._reranker is not None else self._top_k
        try:
            candidates = self._retriever.search(question, scope, top_k=fetch_k)
        except Exception as exc:  # the vector store is outside the service's control
            raise AnswerUnavailableError("retrieval is temporarily unavailable") from exc
        complete = not isinstance(candidates, FallbackResults)
        if self._reranker is None or len(candidates) <= 1:
            return candidates[: self._top_k], complete
        _notify(on_stage, "rerank")
        try:
            expected = min(self._top_k, len(candidates))
            ranked = self._reranker.rerank(
                question,
                [c.text for c in candidates],
                top_n=expected,
            )
            order = validated_order(ranked, count=len(candidates), expected=expected)
        except Exception as exc:  # documented fallback, see docstring
            logger.warning(
                "reranker unavailable; answering with hybrid order (%s)", type(exc).__name__
            )
            DEGRADED.labels("rerank").inc()
            return candidates[: self._top_k], False
        return [candidates[i] for i in order][: self._top_k], complete

    async def answer(
        self,
        session: AsyncSession,
        *,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        question: str,
        history: Sequence[Turn] = (),
        on_stage: StageCallback | None = None,
    ) -> AnswerResult:
        """Answer from the documents the user may read, or abstain (see the class docstring).
        Stage durations and the outcome go to the metrics (P8-03)."""
        clock = StageClock(on_stage)
        try:
            result = await self._answer(
                session,
                org_id=org_id,
                user_id=user_id,
                question=question,
                history=history,
                on_stage=clock,
            )
        except AnswerUnavailableError:
            ANSWERS.labels("unavailable").inc()
            raise
        finally:
            clock.stop()
        ANSWERS.labels(result.reason if result.status == "abstained" else result.status).inc()
        return result

    async def _answer(
        self,
        session: AsyncSession,
        *,
        org_id: uuid.UUID,
        user_id: uuid.UUID,
        question: str,
        history: Sequence[Turn],
        on_stage: StageCallback,
    ) -> AnswerResult:
        scope = await resolve_scope(session, org_id=org_id, user_id=user_id)
        if scope.is_empty:
            # Checked before rewriting, so a caller who can read nothing never costs a model call.
            return _abstain("no_evidence")
        query = question
        rewritten_query: str | None = None
        await release_connection(session)
        if self._rewriter is not None and history:
            # The rewrite only yields search/prompt text; the scope above came from the token.
            _notify(on_stage, "rewrite")
            rewrite = await asyncio.to_thread(self._rewriter.rewrite, question, history)
            query = rewrite.query
            if rewrite.rewritten:
                rewritten_query = rewrite.query
        # Provider calls (embedding, search, rerank, generation) are synchronous HTTP: they run in
        # a worker thread so one slow call never stalls every other request on this process.
        chunks = await asyncio.to_thread(self._retrieve, query, scope, _from_thread(on_stage))
        ranked = tuple(chunks)
        if decide(self._policy, chunks).abstain:
            return _abstain("no_evidence", rewritten_query, ranked)
        if self._compress_context:
            # Abstention judged the full retrieval above; compression only trims the prompt text.
            chunks = compress(chunks, query, token_budget=self._context_token_budget)

        titles = await _titles(session, org_id, {c.document_id for c in chunks})
        version_flags = await _flagged_versions(
            session, org_id, {c.document_version_id for c in chunks}
        )
        flags = injection_flags(chunks, version_flags)
        context, included = render_context(chunks, titles, self._max_context_chars, flags)
        if not included:
            return _abstain("no_evidence", rewritten_query, ranked)
        await _report_flagged(session, org_id, user_id, included, flags)
        user_text = self._prompt.render_user(context=context, question=_sanitize(query))
        await release_connection(session)
        _notify(on_stage, "generate")
        try:
            response = await asyncio.to_thread(
                self._llm.complete,
                system=self._prompt.system,
                user=user_text,
                json_mode=True,
                timeout_s=self._timeout,
            )
        except LLMError as exc:
            # Degradation matrix (P9-02): show the evidence instead of an error.
            passages = _passages(included, titles, flags)
            if not passages:
                raise AnswerUnavailableError(
                    "answer generation is temporarily unavailable"
                ) from exc
            logger.warning("generation unavailable; returning passages (%s)", type(exc).__name__)
            DEGRADED.labels("generation").inc()
            return AnswerResult(
                status="passages",
                reason="generation_unavailable",
                answer=None,
                passages=passages,
                rewritten_query=rewritten_query,
                retrieved=ranked,
            )

        try:
            parsed = Answer.model_validate_json(response.text)
        except (ValidationError, ValueError):
            return _abstain("malformed_model_output", rewritten_query, ranked)
        if parsed.insufficient:
            return _abstain("insufficient_evidence", rewritten_query, ranked)

        _notify(on_stage, "verify")
        by_point = {c.point_id: c for c in included}
        verified = verify_answer(parsed, by_point, titles)
        if not verified.answerable:
            return _abstain("no_verified_citations", rewritten_query, ranked)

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
            rewritten_query=rewritten_query,
            retrieved=ranked,
        )


def build_answer_service(
    settings: Settings, *, llm: LLMClient | None = None
) -> AnswerService | None:
    """Build the production service from configuration. Returns None when a provider is not set.

    `llm` replaces the Gemini client (the evaluation wraps it with free-tier pacing).

    Reranking is enabled only when JINA_RERANK_MODEL is explicitly configured.
    """
    if not settings.jina_api_key or not settings.gemini_api_key:
        return None
    cache = cache_from_settings(settings)
    embedder: QueryEmbedder = JinaEmbeddingClient(
        EmbeddingSettings(
            api_key=settings.jina_api_key,
            model=settings.jina_embed_model,
            dimensions=settings.jina_embed_dimensions,
            batch_size=settings.jina_embed_batch_size,
            base_url=settings.jina_base_url,
            # A user is waiting: the request timeout and retry count of the answer path, not
            # ingestion's 45 s and four retries (P9-01).
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.dependency_retry_attempts - 1,
        )
    )
    if cache is not None:
        embedder = CachedQueryEmbedder(
            embedder,
            cache,
            model=settings.jina_embed_model,
            dimensions=settings.jina_embed_dimensions,
            ttl_seconds=settings.embedding_cache_ttl_seconds,
        )
    qdrant = QdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key or None,
        timeout=settings.qdrant_timeout_seconds,
    )
    hybrid = settings.qdrant_hybrid_collection
    dense_size = settings.jina_embed_dimensions
    retriever = HybridRetriever(
        qdrant,
        embedder,
        collection_name=hybrid,
        candidate_limit=max(settings.rerank_candidates, settings.rerank_top_k),
    )
    reranker: Reranker | None = None
    if settings.jina_rerank_model:
        reranker = JinaReranker(
            api_key=settings.jina_api_key,
            model=settings.jina_rerank_model,
            base_url=settings.jina_base_url,
            timeout_s=settings.llm_timeout_seconds,
        )
    llm = llm or GeminiClient(api_key=settings.gemini_api_key, model=settings.gemini_model)
    search: Retriever = retriever
    if settings.multi_query_enabled:
        # Same model client as generation; the scope and top_k pass through unchanged.
        search = MultiQueryRetriever(
            retriever,
            llm,
            n_variants=settings.multi_query_variants,
            timeout_s=settings.llm_timeout_seconds,
        )
    return AnswerService(
        retriever=search,
        llm=llm,
        rewriter=QueryRewriter(llm, timeout_s=settings.llm_timeout_seconds),
        timeout_s=settings.llm_timeout_seconds,
        top_k=settings.rerank_top_k,
        candidates=settings.rerank_candidates,
        reranker=reranker,
        collection_check=lambda: verify_collection_v2(qdrant, hybrid, dense_size),
        compress_context=settings.context_compression_enabled,
        context_token_budget=settings.context_token_budget,
        cache=cache,
        retrieval_cache_ttl_seconds=settings.retrieval_cache_ttl_seconds,
    )
