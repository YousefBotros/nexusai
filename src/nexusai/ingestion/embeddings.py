"""Jina embeddings client with bounded batches and retryable provider failures."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

import httpx

from nexusai.db.models.usage import UsageOperation
from nexusai.observability.budget import ProviderBudgetExceeded, check_provider_budget
from nexusai.observability.usage import jina_tokens, record_usage
from nexusai.resilience import CircuitOpenError, RetryPolicy, breaker, call

# Retried: transport errors, 429/5xx (raise_for_status), and a malformed body.
_TRANSIENT = (httpx.HTTPError, KeyError, TypeError, ValueError)


class EmbeddingError(RuntimeError):
    """Embedding provider failed or returned an invalid response."""


class PermanentEmbeddingError(EmbeddingError):
    """The provider rejected the request for a non-retryable reason."""


def _transient(exc: BaseException) -> bool:
    """Network and parse errors, and a malformed response (wrong shape, non-finite values):
    a one-off bad reply is retried. Authentication and configuration errors are not."""
    if isinstance(exc, PermanentEmbeddingError):
        return False
    return isinstance(exc, (*_TRANSIENT, EmbeddingError))


@dataclass(frozen=True, slots=True)
class EmbeddingSettings:
    api_key: str
    model: str = "jina-embeddings-v3"
    dimensions: int = 1024
    batch_size: int = 64
    timeout_seconds: float = 45.0
    max_retries: int = 4
    base_url: str = "https://api.jina.ai"  # override only for a local stand-in or a proxy


class JinaEmbeddingClient:
    def __init__(self, settings: EmbeddingSettings, client: httpx.Client | None = None) -> None:
        if not settings.api_key:
            raise ValueError("JINA_API_KEY is required for document ingestion")
        if settings.dimensions < 1 or settings.batch_size < 1:
            raise ValueError("embedding dimensions and batch size must be positive")
        self.settings = settings
        self.endpoint = f"{settings.base_url.rstrip('/')}/v1/embeddings"
        self.client = client or httpx.Client(timeout=settings.timeout_seconds)
        self._owns_client = client is None

    def embed_query(self, text: str) -> list[float]:
        """Embed a search query. Queries use the retrieval.query task, not retrieval.passage."""
        return self._embed_batch([text], task="retrieval.query")[0]

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.settings.batch_size):
            batch = texts[start : start + self.settings.batch_size]
            vectors.extend(self._embed_batch(batch))
        return vectors

    def _embed_batch(self, texts: list[str], task: str = "retrieval.passage") -> list[list[float]]:
        payload = {
            "model": self.settings.model,
            "task": task,
            "dimensions": self.settings.dimensions,
            "normalized": True,
            "input": texts,
        }
        try:
            check_provider_budget("jina")
        except ProviderBudgetExceeded as exc:  # not retried: the cap resets at 00:00 UTC
            raise PermanentEmbeddingError(str(exc)) from exc

        def attempt() -> list[list[float]]:
            response = self.client.post(
                self.endpoint,
                headers={"Authorization": f"Bearer {self.settings.api_key}"},
                json=payload,
            )
            if (
                response.status_code >= 400
                and response.status_code != 429
                and response.status_code < 500
            ):
                raise PermanentEmbeddingError(
                    f"Jina rejected the embedding request ({response.status_code})"
                )
            response.raise_for_status()
            body = response.json()
            # Billed even if the shape checks below fail and the batch is retried.
            record_usage(
                "jina",
                self.settings.model,
                UsageOperation.EMBED,
                input_tokens=jina_tokens(body),
            )
            data = body.get("data", [])
            ordered = _embedding_response_for_test(data)
            vectors = [item["embedding"] for item in ordered]
            if len(vectors) != len(texts) or any(
                len(vector) != self.settings.dimensions for vector in vectors
            ):
                raise EmbeddingError("Jina returned an unexpected embedding shape")
            if any(not math.isfinite(value) for vector in vectors for value in vector):
                # A malformed provider response is treated as transient and retried.
                raise EmbeddingError("Jina returned non-finite embedding values")
            return vectors

        try:  # P9-01: jittered backoff behind the jina_embed circuit breaker
            return call(
                attempt,
                breaker=breaker("jina_embed"),
                policy=RetryPolicy(
                    attempts=self.settings.max_retries + 1, base_delay=1.0, max_delay=20.0
                ),
                is_transient=_transient,
                sleep=lambda seconds: time.sleep(seconds),  # looked up per call: tests patch it
            )
        except CircuitOpenError as exc:
            raise EmbeddingError("Jina embedding circuit is open") from exc
        except _TRANSIENT as exc:
            raise EmbeddingError("Jina embedding request failed") from exc

    def close(self) -> None:
        if self._owns_client:
            self.client.close()


def _embedding_response_for_test(data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Small response normalizer kept separate to make ordering testable."""
    return sorted(data, key=lambda item: item.get("index", 0))
