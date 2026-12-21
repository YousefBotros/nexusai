"""Multi-query retrieval (P3-03): search with the question and a few model-written rephrasings.

Off by default (MULTI_QUERY_ENABLED). When on, the model proposes alternative phrasings; each one is
searched under the same RetrievalScope and the result lists are fused with Reciprocal Rank Fusion.

The model's output is only search text. It cannot change the scope, `top_k`, or which documents
are readable. Any model failure falls back to the original question alone, so retrieval never
depends on the model being available.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
from collections.abc import Sequence
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from nexusai.llm.base import LLMClient
from nexusai.llm.prompts import PromptTemplate, load_prompt
from nexusai.rag.dense import FallbackResults, RetrievedChunk
from nexusai.rag.scope import RetrievalScope

MAX_VARIANT_CHARS = 300
_UNTRUSTED_CLOSE = "</untrusted>"
logger = logging.getLogger(__name__)


class SearchBackend(Protocol):
    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]: ...


class _VariantOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # No length limit here: extra or invalid entries are filtered, not rejected wholesale.
    queries: list[str] = Field(default_factory=list)


def _clean_variants(raw: Sequence[str], original: str, limit: int) -> list[str]:
    """Keep the first `limit` usable variants: non-empty, short, and not a repeat of the query."""
    seen = {original.strip().casefold()}
    kept: list[str] = []
    for item in raw:
        text = item.strip()
        if not text or len(text) > MAX_VARIANT_CHARS:
            continue
        key = text.casefold()
        if key in seen:
            continue  # duplicates of each other, or of the original question
        seen.add(key)
        kept.append(text)
        if len(kept) == limit:
            break
    return kept


def fuse_rrf(
    ranked_lists: Sequence[Sequence[RetrievedChunk]], *, rrf_k: int, top_k: int
) -> list[RetrievedChunk]:
    """Reciprocal Rank Fusion. Each list contributes 1 / (rrf_k + rank), with rank starting at 1.

    The first-seen chunk object is kept for each point, with its score replaced by the fused score.
    Ties keep first-appearance order, so the result is deterministic.
    """
    contributions: dict[str, list[float]] = {}
    first_seen: dict[str, RetrievedChunk] = {}
    for results in ranked_lists:
        counted: set[str] = set()
        for rank, chunk in enumerate(results, start=1):
            first_seen.setdefault(chunk.point_id, chunk)
            if chunk.point_id in counted:
                continue  # a point counts at most once per list
            counted.add(chunk.point_id)
            contributions.setdefault(chunk.point_id, []).append(1.0 / (rrf_k + rank))
    # fsum makes the score independent of list order, so equal evidence gives an exact tie.
    fused = {point: math.fsum(parts) for point, parts in contributions.items()}
    ordered = sorted(fused, key=lambda point: -fused[point])  # sort is stable: ties keep order
    return [dataclasses.replace(first_seen[p], score=fused[p]) for p in ordered[:top_k]]


class MultiQueryRetriever:
    def __init__(
        self,
        base: SearchBackend,
        llm: LLMClient,
        *,
        n_variants: int = 3,
        timeout_s: float = 10.0,
        rrf_k: int = 60,
        prompt: PromptTemplate | None = None,
    ) -> None:
        if n_variants < 1:
            raise ValueError("n_variants must be at least 1")
        if rrf_k < 1:
            raise ValueError("rrf_k must be at least 1")
        self._base = base
        self._llm = llm
        self._n = n_variants
        self._timeout = timeout_s
        self._rrf_k = rrf_k
        self._prompt = prompt or load_prompt("query_variants", "v1")

    def _variants(self, question: str) -> list[str]:
        """Alternative phrasings from the model. Any failure yields no variants."""
        if not question.strip():
            return []  # nothing to rephrase, so no model call is made
        # The question is data, so it cannot close the untrusted block early.
        safe_question = question.replace(_UNTRUSTED_CLOSE, "[removed]")
        user = self._prompt.render_user(question=safe_question, n=str(self._n))
        try:
            response = self._llm.complete(
                system=self._prompt.system, user=user, json_mode=True, timeout_s=self._timeout
            )
            parsed = _VariantOutput.model_validate(json.loads(response.text))
        except Exception as exc:
            # Any provider error or bad output (JSON or schema) means search with the original
            # question only. Only the exception type is logged, never the message or the payload.
            logger.warning(
                "query variants unavailable; searching with the original query (%s)",
                type(exc).__name__,
            )
            return []
        return _clean_variants(parsed.queries, question, self._n)

    def search(self, query: str, scope: RetrievalScope, *, top_k: int) -> list[RetrievedChunk]:
        if top_k < 1:
            raise ValueError("top_k must be at least 1")
        queries = [query, *self._variants(query)]
        # The original query always runs first. Scope and top_k are identical for every call.
        ranked = [self._base.search(q, scope, top_k=top_k) for q in queries]
        fused = fuse_rrf(ranked, rrf_k=self._rrf_k, top_k=top_k)
        # One degraded sub-search makes the fused result degraded too (P9-03: not cached).
        if any(isinstance(results, FallbackResults) for results in ranked):
            return FallbackResults(fused)
        return fused
