"""Jina reranker behind a narrow interface (ADR-0008).

Endpoint verified against Jina's documentation: POST https://api.jina.ai/v1/rerank.
The model name is deliberately required from configuration. It could not be confirmed from the
public page, and a guessed name would fail at run time.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from nexusai.db.models.usage import UsageOperation
from nexusai.llm.base import (
    LLMConfigurationError,
    LLMMalformedOutput,
    LLMRateLimited,
    LLMRejected,
    LLMTimeout,
    LLMUnavailable,
)
from nexusai.observability.budget import check_provider_budget
from nexusai.observability.usage import jina_tokens, record_usage
from nexusai.resilience import CircuitOpenError, RetryPolicy, breaker, call, default_policy

DEFAULT_BASE_URL = "https://api.jina.ai"


@dataclass(frozen=True)
class RerankResult:
    index: int
    score: float


class JinaReranker:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 10.0,
        retry: RetryPolicy | None = None,
    ) -> None:
        if not api_key:
            raise LLMConfigurationError("JINA_API_KEY is not configured")
        if not model:
            raise LLMConfigurationError(
                "JINA_RERANK_MODEL is not set; confirm the model name in Jina's documentation first"
            )
        self._api_key = api_key
        self.model = model
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        self._timeout = timeout_s
        self._retry = retry

    def rerank(self, query: str, documents: Sequence[str], *, top_n: int) -> list[RerankResult]:
        if top_n < 1:
            raise ValueError("top_n must be at least 1")
        if not documents:
            return []
        check_provider_budget("jina")
        body: dict[str, Any] = {
            "model": self.model,
            "query": query,
            "documents": list(documents),
            "top_n": min(top_n, len(documents)),
        }

        def attempt() -> list[RerankResult]:
            try:
                with httpx.Client(transport=self._transport, timeout=self._timeout) as client:
                    response = client.post(
                        f"{self._base_url}/v1/rerank",
                        json=body,
                        headers={"Authorization": f"Bearer {self._api_key}"},
                    )
            except httpx.TimeoutException as exc:
                raise LLMTimeout("reranker request timed out") from exc
            except httpx.HTTPError as exc:
                raise LLMUnavailable("reranker request failed at the transport level") from exc
            return self._parse(response, len(documents))

        try:
            return call(
                attempt, breaker=breaker("jina_rerank"), policy=self._retry or default_policy()
            )
        except CircuitOpenError as exc:
            raise LLMUnavailable("reranker circuit is open") from exc

    def _parse(self, response: httpx.Response, document_count: int) -> list[RerankResult]:
        if response.status_code == 429:
            raise LLMRateLimited("reranker rate limit reached")
        if response.status_code >= 500:
            raise LLMUnavailable(f"reranker server error {response.status_code}")
        if response.status_code in (400, 401, 403, 404):
            raise LLMRejected(f"reranker rejected the request ({response.status_code})")
        if response.status_code != 200:
            raise LLMUnavailable(f"unexpected reranker status {response.status_code}")
        try:
            body = response.json()
            # Billed even if the rows below fail validation.
            record_usage("jina", self.model, UsageOperation.RERANK, input_tokens=jina_tokens(body))
            rows = body["results"]
            results = [
                RerankResult(index=int(r["index"]), score=float(r["relevance_score"])) for r in rows
            ]
        except (ValueError, KeyError, TypeError) as exc:
            raise LLMMalformedOutput("reranker response had an unexpected shape") from exc
        seen: set[int] = set()
        for result in results:
            if not 0 <= result.index < document_count:
                raise LLMMalformedOutput("reranker returned an index outside the candidate list")
            if result.index in seen:
                raise LLMMalformedOutput("reranker returned a duplicate index")
            if not math.isfinite(result.score):
                raise LLMMalformedOutput("reranker returned a non-finite score")
            seen.add(result.index)
        return sorted(results, key=lambda r: (-r.score, r.index))


def validated_order(results: Sequence[RerankResult], *, count: int, expected: int) -> list[int]:
    """Accept a reranker answer only if it is complete and valid.

    Complete: exactly `expected` results. Valid: each index is an int (not a bool) in range,
    no index appears twice, and each score is a finite number. Anything else raises ValueError,
    and the caller falls back to the hybrid order.
    """
    if len(results) != expected:
        raise ValueError(f"reranker returned {len(results)} results, expected {expected}")
    order: list[int] = []
    for result in results:
        index = result.index
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < count:
            raise ValueError("reranker returned an index outside the candidate list")
        if not math.isfinite(result.score):
            raise ValueError("reranker returned a non-finite score")
        order.append(index)
    if len(set(order)) != len(order):
        raise ValueError("reranker returned a duplicate index")
    return order
